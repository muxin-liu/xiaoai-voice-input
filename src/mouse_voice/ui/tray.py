"""系统托盘控制器（pystray + Pillow）。

负责根据事件总线推送的 BLE 连接、电量、应用状态与配置变化，
实时更新系统托盘图标、悬停提示与右键菜单。
"""

from __future__ import annotations

import copy
import logging
import threading
from pathlib import Path
from typing import Any, Callable

import pystray
from PIL import Image, ImageDraw

from mouse_voice.core.config import get_project_root, save_config
from mouse_voice.core.events import EventBus
from mouse_voice.core.state import AppState

logger = logging.getLogger(__name__)

_APP_DISPLAY_NAME = "声鼠 VoxMouse"

_STATE_ICON_MAP: dict[AppState, str] = {
    AppState.DISCONNECTED: "offline",
    AppState.IDLE: "idle",
    AppState.VOICE_ACTIVE: "voice",
    AppState.GESTURE_ARMED: "gesture",
    AppState.GESTURE_DIR: "gesture",
    AppState.ERROR: "offline",
}

_STATE_LABEL_MAP: dict[AppState, str] = {
    AppState.DISCONNECTED: "未连接",
    AppState.IDLE: "待机中",
    AppState.VOICE_ACTIVE: "正在语音输入",
    AppState.GESTURE_ARMED: "手势准备中",
    AppState.GESTURE_DIR: "手势识别中",
    AppState.ERROR: "连接异常",
}


def _coerce_state(raw: Any) -> AppState:
    if isinstance(raw, AppState):
        return raw
    if isinstance(raw, str):
        try:
            return AppState(raw)
        except ValueError:
            pass
    return AppState.DISCONNECTED


def _draw_fallback_icon(kind: str, size: int = 64) -> Image.Image:
    """当 assets/icons/tray_*.png 缺失时，动态绘制 4x 超采样矢量风兜底图标。"""
    scale = 4
    canvas = size * scale
    img = Image.new("RGBA", (canvas, canvas), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    palette = {
        "idle": ((29, 78, 216, 255), (37, 99, 235, 255)),
        "voice": ((225, 29, 72, 255), (255, 105, 0, 255)),
        "gesture": ((13, 148, 136, 255), (20, 184, 166, 255)),
        "offline": ((96, 108, 126, 255), (123, 134, 152, 255)),
    }
    bg_dark, bg_light = palette.get(kind, palette["offline"])

    pad = 4 * scale
    radius = 16 * scale
    # 圆角底板
    draw.rounded_rectangle(
        (pad, pad, canvas - pad, canvas - pad),
        radius=radius,
        fill=bg_light,
        outline=(255, 255, 255, 58),
        width=max(2, int(1.5 * scale)),
    )
    # 底部轻阴影带增强层次感
    draw.rounded_rectangle(
        (pad + 2 * scale, canvas // 2, canvas - pad - 2 * scale, canvas - pad - 2 * scale),
        radius=radius // 2,
        fill=(*bg_dark[:3], 85),
    )

    white = (255, 255, 255, 255)
    cx = canvas // 2
    cy = canvas // 2

    if kind == "idle":
        # 简洁鼠标胶囊 + 小米橙语音键
        mw = 28 * scale
        mh = 40 * scale
        draw.rounded_rectangle(
            (cx - mw // 2, cy - mh // 2, cx + mw // 2, cy + mh // 2),
            radius=mw // 2,
            fill=white,
        )
        kw = 8 * scale
        kh = 16 * scale
        draw.rounded_rectangle(
            (cx - kw // 2, cy - mh // 2 + 7 * scale, cx + kw // 2, cy - mh // 2 + 7 * scale + kh),
            radius=kw // 2,
            fill=(255, 105, 0, 255),
        )
    elif kind == "voice":
        # 三根动态声波胶囊
        bar_w = 8 * scale
        bars = [
            (cx - 14 * scale, 18 * scale),
            (cx, 36 * scale),
            (cx + 14 * scale, 18 * scale),
        ]
        for bx, bh in bars:
            draw.rounded_rectangle(
                (bx - bar_w // 2, cy - bh // 2, bx + bar_w // 2, cy + bh // 2),
                radius=bar_w // 2,
                fill=white,
            )
    elif kind == "gesture":
        # 四向箭头 + 中心圆点
        lw = 5 * scale
        arm = 19 * scale
        wing = 7 * scale
        # 上
        draw.line([(cx - wing, cy - arm + wing), (cx, cy - arm), (cx + wing, cy - arm + wing)], fill=white, width=lw, joint="curve")
        # 下
        draw.line([(cx - wing, cy + arm - wing), (cx, cy + arm), (cx + wing, cy + arm - wing)], fill=white, width=lw, joint="curve")
        # 左
        draw.line([(cx - arm + wing, cy - wing), (cx - arm, cy), (cx - arm + wing, cy + wing)], fill=white, width=lw, joint="curve")
        # 右
        draw.line([(cx + arm - wing, cy - wing), (cx + arm, cy), (cx + arm - wing, cy + wing)], fill=white, width=lw, joint="curve")
        r = 5 * scale
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=white)
    else:
        # 断线状态：灰白鼠标 + 红色斜杠
        mw = 26 * scale
        mh = 38 * scale
        draw.rounded_rectangle(
            (cx - mw // 2, cy - mh // 2, cx + mw // 2, cy + mh // 2),
            radius=mw // 2,
            fill=(226, 232, 240, 175),
        )
        draw.line(
            [(pad + 10 * scale, pad + 10 * scale), (canvas - pad - 10 * scale, canvas - pad - 10 * scale)],
            fill=(248, 113, 113, 255),
            width=6 * scale,
        )

    return img.resize((size, size), Image.Resampling.LANCZOS)


def load_tray_icons(icons_dir: Path | None = None) -> dict[str, Image.Image]:
    """加载 4 个状态图标；兼容源码与 PyInstaller 打包目录，缺失时自动绘制兜底图标。"""
    import sys as _sys

    if icons_dir is not None:
        base_dir = icons_dir
    else:
        meipass = getattr(_sys, "_MEIPASS", None)
        cand = (Path(meipass) / "assets" / "icons") if meipass else None
        base_dir = cand if (cand and cand.is_dir()) else (get_project_root() / "assets" / "icons")
    result: dict[str, Image.Image] = {}
    for key in ("idle", "voice", "gesture", "offline"):
        path = base_dir / f"tray_{key}.png"
        loaded: Image.Image | None = None
        if path.exists():
            try:
                with Image.open(path) as img:
                    loaded = img.convert("RGBA").copy()
            except Exception as exc:
                logger.warning("加载托盘图标失败，将启用兜底图标 path=%s err=%s", path, exc)
        if loaded is None:
            loaded = _draw_fallback_icon(key)
        result[key] = loaded
    return result


class TrayController:
    """Windows 系统托盘控制器。"""

    def __init__(
        self,
        event_bus: EventBus,
        config: dict[str, Any],
        on_open_settings: Callable[[], None] | None = None,
        on_quit: Callable[[], None] | None = None,
        on_toggle_gesture: Callable[[bool], None] | None = None,
        *,
        on_open_wizard: Callable[[], None] | None = None,
        icons_dir: Path | None = None,
        config_path: Path | str | None = None,
    ) -> None:
        self._bus = event_bus
        self._config: dict[str, Any] = copy.deepcopy(config)
        self._on_open_settings = on_open_settings
        self._on_open_wizard = on_open_wizard
        self._on_quit = on_quit
        self._on_toggle_gesture = on_toggle_gesture
        self._config_path = config_path

        self._lock = threading.RLock()
        self._state: AppState = AppState.DISCONNECTED
        self._connected: bool = False
        self._device_name: str = "小米小爱鼠标"
        self._battery: int | None = None
        self._error_message: str = ""

        self._icons: dict[str, Image.Image] = load_tray_icons(icons_dir)
        self._icon: pystray.Icon | None = None
        self._thread: threading.Thread | None = None
        self._started = False
        self._stopped = False

        self._unsubscribers: list[Callable[[], None]] = []
        self._subscribe_events()
        self._icon = self._create_pystray_icon()

    # ------------------------------------------------------------------
    # 只读状态属性（方便外部与测试脚本查询）
    # ------------------------------------------------------------------

    @property
    def icons(self) -> dict[str, Image.Image]:
        return self._icons

    @property
    def state(self) -> AppState:
        with self._lock:
            return self._state

    @property
    def current_icon_key(self) -> str:
        with self._lock:
            if not self._connected and self._state == AppState.DISCONNECTED:
                return "offline"
            return _STATE_ICON_MAP.get(self._state, "offline")

    @property
    def gesture_enabled(self) -> bool:
        with self._lock:
            return bool(self._config.get("gesture", {}).get("enabled", True))

    @property
    def status_text(self) -> str:
        with self._lock:
            if self._state == AppState.ERROR:
                msg = self._error_message or "通道被占用"
                return f"状态：异常 · {msg[:24]}"
            if not self._connected and self._state == AppState.DISCONNECTED:
                return "状态：未连接 · 等待重连"
            parts = ["已连接"]
            if self._battery is not None:
                parts.append(f"电量 {self._battery}%")
            state_label = _STATE_LABEL_MAP.get(self._state, "")
            if state_label and self._state != AppState.IDLE:
                parts.append(state_label)
            return " · ".join(parts)

    @property
    def tooltip_text(self) -> str:
        with self._lock:
            state_label = _STATE_LABEL_MAP.get(self._state, "未知状态")
            if self._state == AppState.ERROR:
                detail = self._error_message or "通道被占用"
                tip = f"{_APP_DISPLAY_NAME}\n异常：{detail}"
            elif not self._connected and self._state == AppState.DISCONNECTED:
                tip = f"{_APP_DISPLAY_NAME}\n未连接（等待鼠标唤醒）"
            else:
                bat = f" · 电量 {self._battery}%" if self._battery is not None else ""
                tip = f"{_APP_DISPLAY_NAME}\n已连接{bat} · {state_label}"
            # Windows NOTIFYICONDATA.szTip 最大 127 字符
            return tip[:120]

    # ------------------------------------------------------------------
    # 生命周期控制
    # ------------------------------------------------------------------

    def _create_pystray_icon(self) -> pystray.Icon:
        menu = pystray.Menu(
            pystray.MenuItem(lambda _item: self.status_text, None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "启用翻译键手势",
                self._handle_toggle_gesture,
                checked=lambda _item: self.gesture_enabled,
            ),
            pystray.MenuItem(
                "打开设置面板",
                self._handle_open_settings,
                default=True,
            ),
            pystray.MenuItem(
                "首次设置向导",
                self._handle_open_wizard,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出程序", self._handle_quit),
        )
        return pystray.Icon(
            name="mouse_voice",
            icon=self._icons[self.current_icon_key],
            title=self.tooltip_text,
            menu=menu,
        )

    def run(self) -> None:
        """阻塞运行托盘消息循环（推荐在主线程调用）。"""
        with self._lock:
            if self._started:
                return
            self._started = True
            self._stopped = False
            icon = self._icon
        if icon is not None:
            icon.run(setup=self._on_tray_setup)

    def start(self, blocking: bool = False) -> None:
        """启动托盘；blocking=True 阻塞当前线程，否则启动独立后台线程。"""
        if blocking:
            self.run()
            return
        with self._lock:
            if self._started:
                return
            self._started = True
            self._stopped = False
            self._thread = threading.Thread(
                target=self._run_worker,
                name="TrayControllerThread",
                daemon=True,
            )
            self._thread.start()

    def _run_worker(self) -> None:
        try:
            if self._icon is not None:
                self._icon.run(setup=self._on_tray_setup)
        except Exception:
            logger.exception("系统托盘线程运行异常")

    def _on_tray_setup(self, icon: pystray.Icon) -> None:
        icon.visible = True
        self.refresh()

    def stop(self) -> None:
        """停止系统托盘并取消所有事件订阅。"""
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            unsubs = list(self._unsubscribers)
            self._unsubscribers.clear()
            icon = self._icon

        for unsub in unsubs:
            try:
                unsub()
            except Exception:
                pass

        if icon is not None and self._started:
            try:
                icon.stop()
            except Exception:
                logger.debug("停止 pystray 图标时出现非致命异常", exc_info=True)

    def refresh(self) -> None:
        """根据最新状态刷新托盘图标、悬停文本与菜单。"""
        with self._lock:
            icon = self._icon
            if icon is None or self._stopped:
                return
            img = self._icons.get(self.current_icon_key, self._icons["offline"])
            title = self.tooltip_text
            started = self._started

        try:
            icon.icon = img
            icon.title = title
            if started:
                icon.update_menu()
        except Exception:
            # 托盘句柄尚未创建或已退出时忽略刷新异常
            logger.debug("刷新托盘显示跳过（图标未处于活动状态）", exc_info=True)

    # ------------------------------------------------------------------
    # 事件总线回调
    # ------------------------------------------------------------------

    def _subscribe_events(self) -> None:
        self._unsubscribers.extend(
            [
                self._bus.subscribe("state.changed", self._on_state_changed),
                self._bus.subscribe("ble.connected", self._on_ble_connected),
                self._bus.subscribe("ble.disconnected", self._on_ble_disconnected),
                self._bus.subscribe("ble.battery", self._on_ble_battery),
                self._bus.subscribe("config.updated", self._on_config_updated),
            ]
        )

    def _on_state_changed(self, _topic: str, payload: dict[str, Any]) -> None:
        new_state = _coerce_state(payload.get("state"))
        detail = payload.get("detail") or {}
        with self._lock:
            self._state = new_state
            if new_state in (
                AppState.IDLE,
                AppState.VOICE_ACTIVE,
                AppState.GESTURE_ARMED,
                AppState.GESTURE_DIR,
            ):
                self._connected = True
                self._error_message = ""
            elif new_state == AppState.DISCONNECTED:
                self._connected = False
            elif new_state == AppState.ERROR:
                self._error_message = str(
                    detail.get("message") or detail.get("reason") or "通道被占用"
                )
        self.refresh()

    def _on_ble_connected(self, _topic: str, payload: dict[str, Any]) -> None:
        with self._lock:
            self._connected = True
            self._error_message = ""
            if payload.get("name"):
                self._device_name = str(payload["name"])
            if self._state in (AppState.DISCONNECTED, AppState.ERROR):
                self._state = AppState.IDLE
        self.refresh()

    def _on_ble_disconnected(self, _topic: str, payload: dict[str, Any]) -> None:
        with self._lock:
            self._connected = False
            self._battery = None
            if self._state != AppState.ERROR:
                self._state = AppState.DISCONNECTED
            if payload.get("reason"):
                logger.info("BLE 已断开：%s", payload["reason"])
        self.refresh()

    def _on_ble_battery(self, _topic: str, payload: dict[str, Any]) -> None:
        percent = payload.get("percent")
        if percent is None:
            return
        try:
            val = max(0, min(100, int(percent)))
        except (TypeError, ValueError):
            return
        with self._lock:
            self._battery = val
        self.refresh()

    def _on_config_updated(self, _topic: str, payload: dict[str, Any]) -> None:
        new_cfg = payload.get("config")
        if not isinstance(new_cfg, dict):
            return
        with self._lock:
            self._config = copy.deepcopy(new_cfg)
        self.refresh()

    # ------------------------------------------------------------------
    # 右键菜单交互回调
    # ------------------------------------------------------------------

    def toggle_gesture(self) -> bool:
        """切换翻译键手势开关，持久化配置并广播 config.updated。"""
        with self._lock:
            gesture_cfg = self._config.setdefault("gesture", {})
            new_val = not bool(gesture_cfg.get("enabled", True))
            gesture_cfg["enabled"] = new_val
            snapshot = copy.deepcopy(self._config)

        try:
            save_config(snapshot, path=self._config_path)
        except Exception:
            logger.exception("保存翻译键手势开关配置失败")

        self._bus.publish("config.updated", {"config": snapshot})

        if self._on_toggle_gesture is not None:
            try:
                self._on_toggle_gesture(new_val)
            except Exception:
                logger.exception("on_toggle_gesture 回调执行异常")

        self.refresh()
        return new_val

    def _handle_toggle_gesture(self, _icon: pystray.Icon, _item: pystray.MenuItem) -> None:
        self.toggle_gesture()

    def _handle_open_settings(self, _icon: pystray.Icon, _item: pystray.MenuItem) -> None:
        if self._on_open_settings is not None:
            try:
                self._on_open_settings()
            except Exception:
                logger.exception("on_open_settings 回调执行异常")
            return

        # 未提供外部回调时，默认以独立子进程方式拉起现代设置面板并热重载配置
        try:
            from mouse_voice.ui.settings_app import open_settings_window

            open_settings_window(
                config_path=self._config_path,
                on_config_changed=lambda cfg: self._bus.publish("config.updated", {"config": cfg}),
            )
        except Exception:
            logger.exception("启动设置窗口失败")

    def _handle_open_wizard(self, _icon: pystray.Icon, _item: pystray.MenuItem) -> None:
        if self._on_open_wizard is not None:
            try:
                self._on_open_wizard()
            except Exception:
                logger.exception("on_open_wizard 回调执行异常")
            return

        try:
            from mouse_voice.ui.settings_app import open_settings_window

            open_settings_window(
                config_path=self._config_path,
                on_config_changed=lambda cfg: self._bus.publish("config.updated", {"config": cfg}),
                start_wizard=True,
            )
        except Exception:
            logger.exception("启动首次设置向导失败")

    def _handle_quit(self, _icon: pystray.Icon, _item: pystray.MenuItem) -> None:
        if self._on_quit is not None:
            try:
                self._on_quit()
            except Exception:
                logger.exception("on_quit 回调执行异常")
        self.stop()
