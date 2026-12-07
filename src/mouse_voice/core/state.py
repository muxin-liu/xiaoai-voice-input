"""共享应用状态与手势方向枚举。"""

from enum import Enum


class AppState(str, Enum):
    DISCONNECTED = "disconnected"    # 鼠标未连接 / 正在重连
    IDLE = "idle"                    # 已连接待机
    VOICE_ACTIVE = "voice_active"    # 语音输入进行中（推流到 VB-Cable + 输入法收音）
    GESTURE_ARMED = "gesture_armed"  # 翻译键已触发，等待鼠标移动超过死区
    GESTURE_DIR = "gesture_dir"      # 已命中方向（UP/DOWN/LEFT/RIGHT）
    ERROR = "error"                  # 异常（如 0xAF00 被其他软件占用）


class GestureDir(str, Enum):
    NONE = "none"
    UP = "up"
    DOWN = "down"
    LEFT = "left"
    RIGHT = "right"
