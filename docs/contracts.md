# 模块接口与共享契约（供多对话框并行开发对齐）

> 所有并行对话框均须遵守本契约：只修改自己负责的子目录，共享数据结构、配置键名和文件路径以本文档为准。
> 运行环境统一使用 **Python 3.13**（`py -3.13` / `D:\DEV\python\python.exe`）。

---

## 1. 状态枚举（`src/mouse_voice/core/state.py`）

```python
from enum import Enum

class AppState(str, Enum):
    DISCONNECTED = "disconnected"   # 鼠标未连接 / 正在重连
    IDLE = "idle"                   # 已连接待机
    VOICE_ACTIVE = "voice_active"   # 语音输入进行中（推流到 VB-Cable + 输入法收音）
    GESTURE_ARMED = "gesture_armed" # 翻译键已触发，等待鼠标移动超过死区
    GESTURE_DIR = "gesture_dir"     # 已命中方向（UP/DOWN/LEFT/RIGHT）
    ERROR = "error"                 # 异常（如 0xAF00 被其他软件占用）

class GestureDir(str, Enum):
    NONE = "none"
    UP = "up"
    DOWN = "down"
    LEFT = "left"
    RIGHT = "right"
```

---

## 2. 事件总线主题（`src/mouse_voice/core/events.py`）

各模块通过线程安全的 `EventBus` 解耦通信，禁止底层协议直接导入 UI 模块：

| 事件名 | Payload 字段 | 发布者 | 订阅者 |
| :--- | :--- | :--- | :--- |
| `ble.connected` | `{"mac": str, "name": str}` | `protocol` | `ui`, `input` |
| `ble.disconnected` | `{"reason": str}` | `protocol` | `ui`, `input` |
| `ble.battery` | `{"percent": int}` | `protocol` | `ui` |
| `ble.key_event` | `{"key": "voice_click" \| "voice_long" \| "trans_click" \| "trans_long", "code": int, "sn": int}` | `protocol` | `input` |
| `audio.level` | `{"rms": float}`（0.0~1.0，每 ~50ms 推送） | `audio` | `ui`（波形条） |
| `state.changed` | `{"state": AppState, "detail": dict}` | `input` / `core` | `ui`（托盘与浮窗） |
| `gesture.preview` | `{"dir": GestureDir, "label": str, "hotkey": str, "dx": int, "dy": int}` | `input` | `ui`（手势圆盘） |
| `gesture.triggered` | `{"dir": GestureDir, "label": str, "hotkey": str}` | `input` | `ui` |
| `config.updated` | `{"config": dict}` | `ui` / `core` | `protocol`, `audio`, `input` |

---

## 3. 配置文件契约（`config.json` / `config.default.json`）

```json
{
  "device": {
    "mac": "fc:14:99:e5:40:3c",
    "vid": "2717",
    "pid": "501d",
    "auto_reconnect_sec": 3.0
  },
  "audio": {
    "output_device_keyword": "CABLE Input",
    "sample_rate": 16000,
    "channels": 1,
    "gain": 1.5,
    "release_stream_when_idle": true
  },
  "voice": {
    "mode": "toggle",
    "trigger_keys": ["voice_click", "voice_long"],
    "ime_trigger_hotkey": "lctrl+lwin",
    "ime_stop_hotkey": "lctrl+lwin",
    "start_delay_ms": 120,
    "stop_tail_ms": 250,
    "max_duration_sec": 60,
    "auto_stop_silence_sec": 0.0
  },
  "gesture": {
    "enabled": true,
    "trigger_keys": ["trans_click", "trans_long"],
    "deadzone_px": 50,
    "timeout_sec": 2.5,
    "cancel_on_click": true,
    "actions": {
      "up":    { "label": "复制",     "hotkey": "ctrl+c" },
      "down":  { "label": "粘贴",     "hotkey": "ctrl+v" },
      "left":  { "label": "撤销",     "hotkey": "ctrl+z" },
      "right": { "label": "切换窗口", "hotkey": "alt+tab" }
    }
  },
  "ui": {
    "show_voice_hud": true,
    "show_gesture_hud": true,
    "beep_feedback": true
  }
}
```

---

## 4. 视觉资产路径契约（`assets/`，由对话 2 产出）

- `assets/logo/logo.svg`
- `assets/logo/logo_512.png`
- `assets/icons/app.ico`（含 16/24/32/48/64/128/256 多尺寸）
- `assets/icons/tray_idle.png`（64×64 透明 PNG）
- `assets/icons/tray_voice.png`（64×64 透明 PNG）
- `assets/icons/tray_gesture.png`（64×64 透明 PNG）
- `assets/icons/tray_offline.png`（64×64 透明 PNG）

---

## 5. 各并行模块最小类接口约定

### `src/mouse_voice/protocol/ble_client.py`
- `start()` / `stop()`：在独立 asyncio 线程管理 BLE `0xAF00` 连接与断线重连
- `start_speech() -> bool`：发送 `0xD0` 并开始通过回调 `on_audio_frame(seq: int, raw40: bytes)` 输出音频帧
- `stop_speech() -> bool`：发送 `0xD1` 停止音频流

### `src/mouse_voice/protocol/codec.py`
- `OpusMouseDecoder`：
  - `decode(raw40: bytes) -> bytes`：替换首字节 `0x18 -> 0xB8`，输出 16 kHz / 16-bit / mono PCM（640 bytes / 帧）
  - `decode_plc() -> bytes`：丢包隐藏（当 `seq` 跳号时调用）

### `src/mouse_voice/audio/cable_sink.py`
- `CableAudioSink(device_keyword="CABLE Input", sample_rate=16000)`：
  - `open()` / `write(pcm16: bytes)` / `close()`
  - **硬性约束**：严禁调用任何修改 Windows 默认音频输出设备的 API；支持 `release_stream_when_idle=True` 在非录音时释放音频流，确保与 SayAll 遥控器交替使用时互不抢占。
