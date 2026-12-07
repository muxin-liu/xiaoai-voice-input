"""小米小爱蓝牙语音鼠标 BLE 协议帧解析与 WinRT GATT 客户端。

负责：
1. MMA / RCSP 风格二进制帧打包与流式解析（支持粘包、半包、脏字节重同步）。
2. 在独立后台 asyncio 线程通过 WinRT 连接 0xAF00 服务（SHARED_READ_AND_WRITE）、
   获取 0xAF05 写入特征与 0xAF06 通知特征。
3. 自动回复按键 ACK、发布 EventBus 事件、派发 50fps 音频流帧。
4. 断连自动重连，并将 SharingViolation 等独占占用异常转化为清晰状态提示。
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import logging
import threading
from dataclasses import dataclass
from typing import Any, Callable

from mouse_voice.core.events import EventBus
from mouse_voice.core.state import AppState

logger = logging.getLogger(__name__)

# BLE GATT UUID 常量
SERVICE_AF00_UUID = "0000af00-0000-1000-8000-00805f9b34fb"
CHAR_AF05_UUID = "0000af05-0000-1000-8000-00805f9b34fb"
CHAR_AF06_UUID = "0000af06-0000-1000-8000-00805f9b34fb"

# 二进制帧常量
FRAME_HEADER = b"\xfe\xdc\xba"
FRAME_TAIL = 0xEF
MIN_FRAME_BYTES = 8  # 3(header) + 1(flag) + 1(op) + 2(len) + 1(tail)

# 标志位
FLAG_REQUEST = 0xC0
FLAG_ONEWAY = 0x80
FLAG_RESPONSE = 0x00

# 操作码
OP_AUDIO = 0x01
OP_DEV_INFO = 0x02
OP_MTU = 0x05
OP_BATTERY = 0x0E
OP_KEY_EVENT = 0x40
OP_START_SPEECH = 0xD0
OP_STOP_SPEECH = 0xD1

# 音频帧类型标记与负载长度
AUDIO_FRAME_TYPE_OPUS = 0xD0
AUDIO_FRAME_RAW_LEN = 40

# 实测按键编码映射（见 docs/protocol.md）
KEY_CODE_MAP: dict[int, str] = {
    0xCB: "voice_click",
    0xCC: "voice_long",
    0xC9: "trans_click",
    0xCA: "trans_long",
}

AudioFrameCallback = Callable[[int, bytes], None]


@dataclass(frozen=True, slots=True)
class Frame:
    """已解析的 BLE 协议帧。"""

    flag: int
    op: int
    payload: bytes


def make_frame(flag: int, op: int, payload: bytes = b"") -> bytes:
    """按 FE DC BA | flag | op | len(BE16) | payload | EF 格式封包。"""
    if len(payload) > 0xFFFF:
        raise ValueError(f"payload 长度超出 BE16 上限: {len(payload)}")
    return (
        FRAME_HEADER
        + bytes([flag & 0xFF, op & 0xFF])
        + len(payload).to_bytes(2, "big")
        + payload
        + bytes([FRAME_TAIL])
    )


def parse_mac_to_int(mac: str) -> int:
    """将 'fc:14:99:e5:40:3c' 或 'FC-14-99-E5-40-3C' 转为 48-bit 整数。"""
    cleaned = mac.strip().replace(":", "").replace("-", "").replace(" ", "")
    if len(cleaned) != 12:
        raise ValueError(f"无效的蓝牙 MAC 地址: {mac!r}")
    return int(cleaned, 16)


def parse_key_event(frame: Frame) -> dict[str, Any] | None:
    """解析 0xC0 0x40 按键事件帧，返回包含 key/code/sn 的字典。"""
    if frame.flag != FLAG_REQUEST or frame.op != OP_KEY_EVENT or len(frame.payload) < 2:
        return None
    sn = frame.payload[0]
    code = frame.payload[1]
    key = KEY_CODE_MAP.get(code)
    return {"key": key, "code": code, "sn": sn}


def parse_battery(frame: Frame) -> int | None:
    """解析 0xC0 0x0E 电量上报帧：payload = [sn] 02 00 [Battery%]。"""
    if frame.flag != FLAG_REQUEST or frame.op != OP_BATTERY or len(frame.payload) < 4:
        return None
    if frame.payload[1] != 0x02:
        return None
    percent = frame.payload[3]
    if 1 <= percent <= 100:
        return percent
    return None


def parse_audio_frame(frame: Frame) -> tuple[int, bytes] | None:
    """解析 0x80 0x01 音频流帧：payload = [seq(1B)] [0xD0(1B)] [raw40(40B)]。"""
    if frame.flag != FLAG_ONEWAY or frame.op != OP_AUDIO:
        return None
    if len(frame.payload) < 2 + AUDIO_FRAME_RAW_LEN:
        return None
    seq = frame.payload[0]
    frame_type = frame.payload[1]
    if frame_type != AUDIO_FRAME_TYPE_OPUS:
        return None
    raw40 = frame.payload[2 : 2 + AUDIO_FRAME_RAW_LEN]
    return seq, raw40


class FrameParser:
    """流式二进制帧解析器：完整支持粘包、半包、脏字节前导与伪帧头自恢复。"""

    def __init__(self, max_payload_len: int = 512) -> None:
        self._buf = bytearray()
        self._max_payload_len = max_payload_len

    def reset(self) -> None:
        self._buf.clear()

    @property
    def buffered_bytes(self) -> int:
        return len(self._buf)

    def feed(self, data: bytes) -> list[Frame]:
        """喂入新接收到的字节片段，返回本次完整解出的所有 Frame。"""
        if data:
            self._buf.extend(data)

        frames: list[Frame] = []
        while True:
            header_idx = self._buf.find(FRAME_HEADER)
            if header_idx < 0:
                # 仅保留末尾最多 2 字节，防止跨包切分的 FE / FE DC 丢失
                if len(self._buf) > 2:
                    del self._buf[:-2]
                break

            if header_idx > 0:
                del self._buf[:header_idx]

            # 至少需要 7 字节才能读出 header(3) + flag(1) + op(1) + len(2)
            if len(self._buf) < 7:
                break

            plen = int.from_bytes(self._buf[5:7], "big")
            if plen > self._max_payload_len:
                # 长度明显非法，视为脏数据中的伪帧头，前进 1 字节重同步
                del self._buf[:1]
                continue

            total_len = 7 + plen + 1
            if len(self._buf) < total_len:
                # 半包：等待后续通知补齐
                break

            if self._buf[total_len - 1] != FRAME_TAIL:
                # 尾字节不是 0xEF，说明当前 FE DC BA 并非真实帧头，重同步
                del self._buf[:1]
                continue

            flag = self._buf[3]
            op = self._buf[4]
            payload = bytes(self._buf[7 : 7 + plen])
            del self._buf[:total_len]
            frames.append(Frame(flag=flag, op=op, payload=payload))

        return frames


def _is_sharing_violation_error(exc: BaseException) -> bool:
    """判断 WinRT 异常是否为 ERROR_SHARING_VIOLATION (0x80070020)。"""
    text = f"{type(exc).__name__}: {exc}".lower()
    if "sharingviolation" in text or "sharing_violation" in text or "sharing violation" in text:
        return True
    winerror = getattr(exc, "winerror", None)
    if winerror in (-2147024864, 0x80070020, 32):
        return True
    if "80070020" in text or "另一个程序正在使用此文件" in text:
        return True
    return False


class MiMouseBLEClient:
    """小米小爱语音鼠标 WinRT BLE GATT 客户端（后台 asyncio 线程驱动）。"""

    def __init__(
        self,
        event_bus: EventBus,
        config: dict[str, Any],
        on_audio_frame: AudioFrameCallback | None = None,
    ) -> None:
        self._event_bus = event_bus
        self._config_lock = threading.RLock()
        device_cfg = config.get("device", {})
        self._mac: str = str(device_cfg.get("mac", "fc:14:99:e5:40:3c")).strip().lower()
        self._auto_reconnect_sec: float = max(0.5, float(device_cfg.get("auto_reconnect_sec", 3.0)))

        self._on_audio_frame = on_audio_frame
        self._parser = FrameParser()

        self._thread: threading.Thread | None = None
        self._dispatch_pool: ThreadPoolExecutor | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_ready = threading.Event()
        self._stop_requested = threading.Event()
        self._stop_async_event: asyncio.Event | None = None
        self._reconnect_async_event: asyncio.Event | None = None

        self._connected = False
        self._device_name = "Mi Smart Mouse"
        self._battery_percent: int | None = None
        self._speech_active = False

        # 当前连接句柄（仅在 BLE asyncio 线程访问）
        self._af05: Any = None
        self._af06: Any = None
        self._sn_counter = 0
        self._pending_acks: dict[tuple[int, int], asyncio.Future[int]] = {}
        self._write_lock: asyncio.Lock | None = None

        self._unsub_config = self._event_bus.subscribe("config.updated", self._on_config_updated)

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def battery_percent(self) -> int | None:
        return self._battery_percent

    @property
    def device_name(self) -> str:
        return self._device_name

    @property
    def mac(self) -> str:
        with self._config_lock:
            return self._mac

    def set_audio_callback(self, callback: AudioFrameCallback | None) -> None:
        """动态更新音频帧回调函数。"""
        self._on_audio_frame = callback

    def _on_config_updated(self, _topic: str, payload: dict[str, Any]) -> None:
        cfg = payload.get("config")
        if not isinstance(cfg, dict):
            return
        dev_cfg = cfg.get("device")
        if not isinstance(dev_cfg, dict):
            return

        need_reconnect = False
        with self._config_lock:
            new_mac = str(dev_cfg.get("mac", self._mac)).strip().lower()
            if new_mac and new_mac != self._mac:
                logger.info("BLE 目标 MAC 变更: %s -> %s，触发重连", self._mac, new_mac)
                self._mac = new_mac
                need_reconnect = True
            if "auto_reconnect_sec" in dev_cfg:
                try:
                    self._auto_reconnect_sec = max(0.5, float(dev_cfg["auto_reconnect_sec"]))
                except (TypeError, ValueError):
                    pass

        if need_reconnect and self._loop is not None and self._reconnect_async_event is not None:
            self._loop.call_soon_threadsafe(self._reconnect_async_event.set)

    def start(self) -> None:
        """启动后台 BLE 事件循环线程（幂等）。"""
        if self._thread is not None and self._thread.is_alive():
            return

        self._stop_requested.clear()
        self._loop_ready.clear()
        if self._dispatch_pool is None:
            self._dispatch_pool = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="BLEEventDispatch",
            )
        self._thread = threading.Thread(
            target=self._thread_main,
            name="MiMouseBLEThread",
            daemon=True,
        )
        self._thread.start()
        self._loop_ready.wait(timeout=5.0)

    def stop(self, timeout: float = 5.0) -> None:
        """优雅停止 BLE 连接并退出后台线程。"""
        self._stop_requested.set()
        if self._unsub_config is not None:
            try:
                self._unsub_config()
            except Exception:
                pass
            self._unsub_config = None

        loop = self._loop
        if loop is not None and not loop.is_closed():
            if self._stop_async_event is not None:
                loop.call_soon_threadsafe(self._stop_async_event.set)

        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        self._thread = None

        pool = self._dispatch_pool
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)
            self._dispatch_pool = None

    def _publish_event(self, topic: str, payload: dict[str, Any]) -> None:
        """从 BLE 事件循环线程异步派发事件，避免订阅者在回调里同步调 start_speech() 导致自死锁。"""
        pool = self._dispatch_pool
        if pool is not None and self._thread is not None and threading.current_thread() is self._thread:
            try:
                pool.submit(self._event_bus.publish, topic, payload)
                return
            except RuntimeError:
                pass
        self._event_bus.publish(topic, payload)

    def start_speech(self, timeout: float = 2.0) -> bool:
        """线程安全地发送 0xD0 开启鼠标麦克风推流。"""
        return self._run_command_sync(OP_START_SPEECH, timeout=timeout)

    def stop_speech(self, timeout: float = 2.0) -> bool:
        """线程安全地发送 0xD1 关闭鼠标麦克风推流。"""
        return self._run_command_sync(OP_STOP_SPEECH, timeout=timeout)

    def _run_command_sync(self, op: int, timeout: float = 2.0) -> bool:
        if not self._connected:
            logger.warning("BLE 未连接，无法发送指令 op=0x%02X", op)
            return False
        loop = self._loop
        if loop is None or loop.is_closed():
            return False
        if self._thread is not None and threading.current_thread() is self._thread:
            logger.error("禁止在 BLE 事件循环线程同步调用 _run_command_sync(op=0x%02X)，否则会自死锁", op)
            return False

        fut = asyncio.run_coroutine_threadsafe(self._send_speech_cmd(op), loop)
        try:
            return bool(fut.result(timeout=timeout))
        except Exception as exc:
            logger.warning("发送 BLE 指令 op=0x%02X 超时或失败: %s", op, exc)
            return False

    def _next_sn(self) -> int:
        self._sn_counter = (self._sn_counter + 1) & 0xFF
        return self._sn_counter

    async def _send_speech_cmd(self, op: int) -> bool:
        if not self._connected or self._af05 is None:
            return False

        sn = self._next_sn()
        frame_bytes = make_frame(FLAG_REQUEST, op, bytes([sn]))
        loop = asyncio.get_running_loop()
        ack_fut: asyncio.Future[int] = loop.create_future()
        self._pending_acks[(op, sn)] = ack_fut

        try:
            ok = await self._write_af05(frame_bytes)
            if not ok:
                return False

            if op == OP_START_SPEECH:
                self._speech_active = True
            elif op == OP_STOP_SPEECH:
                self._speech_active = False

            try:
                status = await asyncio.wait_for(ack_fut, timeout=0.6)
                if status != 0x00:
                    logger.warning("指令 op=0x%02X sn=%d 返回非零状态: 0x%02X", op, sn, status)
                    return False
            except asyncio.TimeoutError:
                # 某些情况下 0xAF05 WriteWithoutResponse 写入成功但 ACK 略晚到达，不判失败
                logger.debug("指令 op=0x%02X sn=%d 写入成功，等待 ACK 超时（继续执行）", op, sn)
            return True
        finally:
            self._pending_acks.pop((op, sn), None)

    async def _write_af05(self, data: bytes) -> bool:
        if self._af05 is None or self._write_lock is None:
            return False

        from winrt.windows.devices.bluetooth.genericattributeprofile import (
            GattCommunicationStatus,
            GattWriteOption,
        )
        from winrt.windows.storage.streams import DataWriter

        async with self._write_lock:
            if self._af05 is None:
                return False
            try:
                writer = DataWriter()
                writer.write_bytes(data)
                buf = writer.detach_buffer()
                status = await self._af05.write_value_with_option_async(
                    buf,
                    GattWriteOption.WRITE_WITHOUT_RESPONSE,
                )
                if status != GattCommunicationStatus.SUCCESS:
                    logger.warning("写入 0xAF05 返回异常状态: %s", status)
                    return False
                return True
            except Exception as exc:
                logger.warning("写入 0xAF05 异常: %s", exc)
                return False

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._stop_async_event = asyncio.Event()
        self._reconnect_async_event = asyncio.Event()
        self._write_lock = asyncio.Lock()
        if self._stop_requested.is_set():
            self._stop_async_event.set()
        self._loop_ready.set()

        try:
            loop.run_until_complete(self._connection_loop())
        except Exception:
            logger.exception("BLE 后台事件循环意外终止")
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            loop.close()
            self._loop = None

    async def _sleep_interruptible(self, seconds: float) -> None:
        assert self._stop_async_event is not None
        assert self._reconnect_async_event is not None
        stop_task = asyncio.create_task(self._stop_async_event.wait())
        reconn_task = asyncio.create_task(self._reconnect_async_event.wait())
        try:
            await asyncio.wait(
                {stop_task, reconn_task},
                timeout=seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for t in (stop_task, reconn_task):
                if not t.done():
                    t.cancel()
            await asyncio.gather(stop_task, reconn_task, return_exceptions=True)

    async def _connection_loop(self) -> None:
        assert self._stop_async_event is not None
        assert self._reconnect_async_event is not None

        while not self._stop_async_event.is_set():
            self._reconnect_async_event.clear()
            with self._config_lock:
                target_mac = self._mac
                reconnect_sec = self._auto_reconnect_sec

            try:
                await self._connect_and_serve(target_mac)
            except Exception as exc:
                if _is_sharing_violation_error(exc):
                    self._publish_sharing_violation(target_mac, str(exc))
                else:
                    logger.warning("BLE 连接周期异常 (%s): %s", target_mac, exc)

            if self._stop_async_event.is_set():
                break

            with self._config_lock:
                reconnect_sec = self._auto_reconnect_sec
            await self._sleep_interruptible(reconnect_sec)

    def _publish_sharing_violation(self, mac: str, raw_err: str) -> None:
        msg = (
            "无法打开鼠标 BLE 0xAF00 服务（SharingViolation）："
            "通道被其他程序独占占用，请在 SayAll 中取消接管小爱鼠标后等待自动重连。"
        )
        logger.error("%s mac=%s detail=%s", msg, mac, raw_err)
        self._event_bus.publish(
            "state.changed",
            {
                "state": AppState.ERROR,
                "detail": {
                    "code": "sharing_violation",
                    "mac": mac,
                    "message": msg,
                    "raw": raw_err,
                },
            },
        )

    async def _connect_and_serve(self, target_mac: str) -> None:
        assert self._stop_async_event is not None
        assert self._reconnect_async_event is not None

        from winrt.windows.devices.bluetooth import BluetoothConnectionStatus, BluetoothLEDevice
        from winrt.windows.devices.bluetooth.genericattributeprofile import (
            GattClientCharacteristicConfigurationDescriptorValue,
            GattCommunicationStatus,
            GattOpenStatus,
            GattSharingMode,
        )
        from winrt.windows.storage.streams import DataReader

        mac_int = parse_mac_to_int(target_mac)
        dev = None
        af00 = None
        af06 = None
        val_token = None
        conn_token = None
        disconnect_reason = "disconnected"
        was_connected = False

        loop = asyncio.get_running_loop()
        disconnected_event = asyncio.Event()

        try:
            logger.info("正在连接小爱鼠标 BLE: %s ...", target_mac)
            dev = await BluetoothLEDevice.from_bluetooth_address_async(mac_int)
            if dev is None:
                logger.warning("未找到已配对的 BLE 设备: %s", target_mac)
                return

            self._device_name = getattr(dev, "name", "") or "Mi Smart Mouse"

            def on_conn_changed(sender, _args) -> None:
                try:
                    if sender.connection_status == BluetoothConnectionStatus.DISCONNECTED:
                        loop.call_soon_threadsafe(disconnected_event.set)
                except Exception:
                    loop.call_soon_threadsafe(disconnected_event.set)

            conn_token = dev.add_connection_status_changed(on_conn_changed)

            svcs_res = await dev.get_gatt_services_async()
            if svcs_res.status != GattCommunicationStatus.SUCCESS:
                logger.warning("枚举 GATT 服务失败: status=%s", svcs_res.status)
                return

            af00 = next(
                (s for s in svcs_res.services if "0000af00" in str(s.uuid).lower()),
                None,
            )
            if af00 is None:
                logger.warning("设备 %s 未暴露 0xAF00 服务", target_mac)
                return

            open_status = await af00.open_async(GattSharingMode.SHARED_READ_AND_WRITE)
            if open_status == GattOpenStatus.SHARING_VIOLATION:
                self._publish_sharing_violation(target_mac, "GattOpenStatus.SHARING_VIOLATION")
                return
            if open_status not in (GattOpenStatus.SUCCESS, GattOpenStatus.ALREADY_OPENED):
                logger.warning("打开 0xAF00 服务失败: open_status=%s", open_status)
                return

            chars_res = await af00.get_characteristics_async()
            if chars_res.status != GattCommunicationStatus.SUCCESS:
                logger.warning("枚举 0xAF00 特征失败: status=%s", chars_res.status)
                return

            af05 = next(
                (c for c in chars_res.characteristics if "0000af05" in str(c.uuid).lower()),
                None,
            )
            af06 = next(
                (c for c in chars_res.characteristics if "0000af06" in str(c.uuid).lower()),
                None,
            )
            if af05 is None or af06 is None:
                logger.warning("0xAF00 缺少必要特征（af05=%s, af06=%s）", af05, af06)
                return

            self._parser.reset()
            self._af05 = af05
            self._af06 = af06

            def on_rx(_sender, args) -> None:
                try:
                    buf = args.characteristic_value
                    length = buf.length
                    if length <= 0:
                        return
                    reader = DataReader.from_buffer(buf)
                    raw = bytearray(length)
                    reader.read_bytes(raw)
                    loop.call_soon_threadsafe(self._on_raw_rx, bytes(raw))
                except Exception:
                    logger.exception("读取 0xAF06 通知数据异常")

            val_token = af06.add_value_changed(on_rx)
            cccd_status = await af06.write_client_characteristic_configuration_descriptor_async(
                GattClientCharacteristicConfigurationDescriptorValue.NOTIFY
            )
            if cccd_status != GattCommunicationStatus.SUCCESS:
                logger.warning("启用 0xAF06 Notify 失败: status=%s", cccd_status)
                return

            self._connected = True
            was_connected = True
            logger.info("小爱鼠标 BLE 已连接: name=%s mac=%s", self._device_name, target_mac)
            self._publish_event(
                "ble.connected",
                {"mac": target_mac, "name": self._device_name},
            )

            # 等待断连、配置变更重连或退出信号；同时每 3 秒兜底检查连接状态
            while (
                not self._stop_async_event.is_set()
                and not self._reconnect_async_event.is_set()
                and not disconnected_event.is_set()
            ):
                stop_task = asyncio.create_task(self._stop_async_event.wait())
                reconn_task = asyncio.create_task(self._reconnect_async_event.wait())
                disc_task = asyncio.create_task(disconnected_event.wait())
                try:
                    await asyncio.wait(
                        {stop_task, reconn_task, disc_task},
                        timeout=3.0,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    for t in (stop_task, reconn_task, disc_task):
                        if not t.done():
                            t.cancel()
                    await asyncio.gather(stop_task, reconn_task, disc_task, return_exceptions=True)

                if dev.connection_status == BluetoothConnectionStatus.DISCONNECTED:
                    disconnect_reason = "device_disconnected"
                    break

            if self._stop_async_event.is_set():
                disconnect_reason = "stopped"
            elif self._reconnect_async_event.is_set():
                disconnect_reason = "config_reconnecting"
            elif disconnected_event.is_set():
                disconnect_reason = "device_disconnected"

        finally:
            # 若仍在推流且是主动停止，尽力通知鼠标关闭麦克风
            if was_connected and self._speech_active and self._af05 is not None:
                try:
                    sn = self._next_sn()
                    await self._write_af05(make_frame(FLAG_REQUEST, OP_STOP_SPEECH, bytes([sn])))
                except Exception:
                    pass
                self._speech_active = False

            self._connected = False
            self._af05 = None
            self._af06 = None

            # 唤醒所有挂起的 ACK 等待
            for fut in list(self._pending_acks.values()):
                if not fut.done():
                    fut.set_exception(ConnectionError("BLE 已断开"))
            self._pending_acks.clear()

            if af06 is not None:
                if was_connected and disconnect_reason in ("stopped", "config_reconnecting"):
                    try:
                        await af06.write_client_characteristic_configuration_descriptor_async(
                            GattClientCharacteristicConfigurationDescriptorValue.NONE
                        )
                    except Exception:
                        pass
                if val_token is not None:
                    try:
                        af06.remove_value_changed(val_token)
                    except Exception:
                        pass

            if dev is not None and conn_token is not None:
                try:
                    dev.remove_connection_status_changed(conn_token)
                except Exception:
                    pass

            if af00 is not None:
                try:
                    af00.close()
                except Exception:
                    pass

            if dev is not None:
                try:
                    dev.close()
                except Exception:
                    pass

            if was_connected:
                logger.info("小爱鼠标 BLE 已断开: reason=%s", disconnect_reason)
                self._publish_event("ble.disconnected", {"reason": disconnect_reason})

    def _on_raw_rx(self, raw_bytes: bytes) -> None:
        """在 BLE 事件循环线程顺序处理接收到的字节块。"""
        frames = self._parser.feed(raw_bytes)
        for frame in frames:
            self._handle_frame(frame)

    def _schedule_ack(self, ack_bytes: bytes) -> None:
        """在当前事件循环异步发送按键 ACK 帧。"""
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._write_af05(ack_bytes))
        except RuntimeError:
            if self._loop is not None and not self._loop.is_closed():
                asyncio.run_coroutine_threadsafe(self._write_af05(ack_bytes), self._loop)

    def _handle_frame(self, frame: Frame) -> None:
        """分发已解帧协议包：音频流、按键事件、电量、指令响应。"""
        # 1. 高频语音音频流（50 包/秒，优先快速路径）
        if frame.flag == FLAG_ONEWAY and frame.op == OP_AUDIO:
            parsed_audio = parse_audio_frame(frame)
            if parsed_audio is not None:
                seq, raw40 = parsed_audio
                cb = self._on_audio_frame
                if cb is not None:
                    try:
                        cb(seq, raw40)
                    except Exception:
                        logger.exception("on_audio_frame 回调执行异常 seq=%d", seq)
            return

        # 2. 按键事件（自动回复 ACK 并发布到事件总线）
        if frame.flag == FLAG_REQUEST and frame.op == OP_KEY_EVENT:
            key_info = parse_key_event(frame)
            if key_info is not None:
                sn = key_info["sn"]
                ack = make_frame(FLAG_RESPONSE, OP_KEY_EVENT, bytes([0x00, sn]))
                self._schedule_ack(ack)

                if key_info["key"] is not None:
                    logger.info(
                        "收到鼠标按键事件: key=%s code=0x%02X sn=%d",
                        key_info["key"],
                        key_info["code"],
                        sn,
                    )
                    self._publish_event("ble.key_event", key_info)
                else:
                    logger.debug(
                        "收到未映射的按键编码: code=0x%02X sn=%d payload=%s",
                        key_info["code"],
                        sn,
                        frame.payload.hex(),
                    )
            return

        # 3. 电量上报
        if frame.flag == FLAG_REQUEST and frame.op == OP_BATTERY:
            percent = parse_battery(frame)
            if percent is not None:
                self._battery_percent = percent
                logger.info("收到鼠标电量上报: %d%%", percent)
                self._publish_event("ble.battery", {"percent": percent})
            return

        # 4. 响应帧（0x00）：唤醒等待中的指令 Future（例如 0xD0 / 0xD1）
        if frame.flag == FLAG_RESPONSE and len(frame.payload) >= 2:
            status = frame.payload[0]
            sn = frame.payload[1]
            fut = self._pending_acks.get((frame.op, sn))
            if fut is not None and not fut.done():
                fut.set_result(status)
            logger.debug(
                "收到响应帧: op=0x%02X status=0x%02X sn=%d payload=%s",
                frame.op,
                status,
                sn,
                frame.payload.hex(),
            )
            return

        logger.debug(
            "收到其他 BLE 帧: flag=0x%02X op=0x%02X payload=%s",
            frame.flag,
            frame.op,
            frame.payload.hex(),
        )
