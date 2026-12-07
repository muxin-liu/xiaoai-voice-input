"""基于 Win32 SendInput 的组合键发送器（PS/2 Set-1 物理扫描码注入）。

特性：
- 零第三方依赖，仅使用标准库 ctypes 调用 user32.SendInput 与 MapVirtualKeyW。
- 采用与 SayAll 相同的硬件扫描码注入（`KEYEVENTF_SCANCODE`，`wVk=0, wScan=<Set-1>`），
  由 Windows 内核自动翻译为带真实 `vkCode + scanCode + LLKHF_EXTENDED` 的底层键盘事件，
  避免 `WH_KEYBOARD_LL` 输入法钩子（如豆包输入法 `右 Alt`、Chatterfly `左 Win + 左 Alt`）
  因 `scanCode == 0` 而丢弃事件。
- 精确区分左右修饰键（lctrl/rctrl、lwin/rwin、lalt/ralt、lshift/rshift），
  自动保证 Ctrl/Alt/Shift 先于 Win 按下、Win 先于其他修饰键释放，防止误触发开始菜单。
- `press_hotkey` / `release_hotkey` 默认使用 `hold_step_delay_ms=80ms` 和弦间隔，
  确保冷热态多键组合 100% 稳定触发；`send_hotkey` 默认 `step_delay_ms=10ms` 保持快速响应。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import logging
import sys
import threading
import time
from typing import Callable, Sequence

logger = logging.getLogger(__name__)

# Win32 SendInput 常量
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
INPUT_HARDWARE = 2

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_SCANCODE = 0x0008
MAPVK_VK_TO_VSC = 0

# 修饰键虚拟键码（明确区分左右键）
VK_LSHIFT = 0xA0
VK_RSHIFT = 0xA1
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_LMENU = 0xA4
VK_RMENU = 0xA5
VK_LWIN = 0x5B
VK_RWIN = 0x5C

# 需要设置 KEYEVENTF_EXTENDEDKEY 标志的虚拟键码集合
EXTENDED_VKS: frozenset[int] = frozenset(
    {
        VK_LWIN,
        VK_RWIN,
        0x5D,  # VK_APPS
        VK_RCONTROL,
        VK_RMENU,
        0x21,  # VK_PRIOR (Page Up)
        0x22,  # VK_NEXT (Page Down)
        0x23,  # VK_END
        0x24,  # VK_HOME
        0x25,  # VK_LEFT
        0x26,  # VK_UP
        0x27,  # VK_RIGHT
        0x28,  # VK_DOWN
        0x2C,  # VK_SNAPSHOT (Print Screen)
        0x2D,  # VK_INSERT
        0x2E,  # VK_DELETE
        0x6F,  # VK_DIVIDE
        0x90,  # VK_NUMLOCK
    }
)

# 标准 AT / PS/2 Set-1 物理扫描码表：VK -> (scan_code, is_extended)
# 媒体键（0xAD-0xB3）及无标准单字节 Set-1 扫描码的键不在此表中，将自动回退使用 wVk 注入。
_VK_TO_PHYSICAL_SCAN: dict[int, tuple[int, bool]] = {
    # 左右修饰键
    VK_LCONTROL: (0x1D, False),
    VK_RCONTROL: (0x1D, True),
    VK_LSHIFT: (0x2A, False),
    VK_RSHIFT: (0x36, False),
    VK_LMENU: (0x38, False),
    VK_RMENU: (0x38, True),
    VK_LWIN: (0x5B, True),
    VK_RWIN: (0x5C, True),
    # 常用控制与编辑键
    0x08: (0x0E, False),  # Backspace
    0x09: (0x0F, False),  # Tab
    0x0D: (0x1C, False),  # Enter
    0x14: (0x3A, False),  # CapsLock
    0x1B: (0x01, False),  # Esc
    0x20: (0x39, False),  # Space
    0x2C: (0x37, True),   # PrintScreen
    0x90: (0x45, True),   # NumLock
    0x91: (0x46, False),  # ScrollLock
    # 导航键（扩展 E0）
    0x24: (0x47, True),   # Home
    0x26: (0x48, True),   # Up
    0x21: (0x49, True),   # PageUp
    0x25: (0x4B, True),   # Left
    0x27: (0x4D, True),   # Right
    0x23: (0x4F, True),   # End
    0x28: (0x50, True),   # Down
    0x22: (0x51, True),   # PageDown
    0x2D: (0x52, True),   # Insert
    0x2E: (0x53, True),   # Delete
    0x5D: (0x5D, True),   # Apps (ContextMenu)
    # 主键盘数字键 0-9
    0x31: (0x02, False),  # 1
    0x32: (0x03, False),  # 2
    0x33: (0x04, False),  # 3
    0x34: (0x05, False),  # 4
    0x35: (0x06, False),  # 5
    0x36: (0x07, False),  # 6
    0x37: (0x08, False),  # 7
    0x38: (0x09, False),  # 8
    0x39: (0x0A, False),  # 9
    0x30: (0x0B, False),  # 0
    # 字母键 A-Z（US QWERTY Set-1）
    0x51: (0x10, False),  # Q
    0x57: (0x11, False),  # W
    0x45: (0x12, False),  # E
    0x52: (0x13, False),  # R
    0x54: (0x14, False),  # T
    0x59: (0x15, False),  # Y
    0x55: (0x16, False),  # U
    0x49: (0x17, False),  # I
    0x4F: (0x18, False),  # O
    0x50: (0x19, False),  # P
    0x41: (0x1E, False),  # A
    0x53: (0x1F, False),  # S
    0x44: (0x20, False),  # D
    0x46: (0x21, False),  # F
    0x47: (0x22, False),  # G
    0x48: (0x23, False),  # H
    0x4A: (0x24, False),  # J
    0x4B: (0x25, False),  # K
    0x4C: (0x26, False),  # L
    0x5A: (0x2C, False),  # Z
    0x58: (0x2D, False),  # X
    0x43: (0x2E, False),  # C
    0x56: (0x2F, False),  # V
    0x42: (0x30, False),  # B
    0x4E: (0x31, False),  # N
    0x4D: (0x32, False),  # M
    # 功能键 F1-F12
    0x70: (0x3B, False),  # F1
    0x71: (0x3C, False),  # F2
    0x72: (0x3D, False),  # F3
    0x73: (0x3E, False),  # F4
    0x74: (0x3F, False),  # F5
    0x75: (0x40, False),  # F6
    0x76: (0x41, False),  # F7
    0x77: (0x42, False),  # F8
    0x78: (0x43, False),  # F9
    0x79: (0x44, False),  # F10
    0x7A: (0x57, False),  # F11
    0x7B: (0x58, False),  # F12
    # 常见标点/符号键（US 标准布局）
    0xBD: (0x0C, False),  # - (minus)
    0xBB: (0x0D, False),  # = (equal)
    0xDB: (0x1A, False),  # [ (lbracket)
    0xDD: (0x1B, False),  # ] (rbracket)
    0xBA: (0x27, False),  # ; (semicolon)
    0xDE: (0x28, False),  # ' (quote)
    0xC0: (0x29, False),  # ` (grave)
    0xDC: (0x2B, False),  # \ (backslash)
    0xBC: (0x33, False),  # , (comma)
    0xBE: (0x34, False),  # . (period)
    0xBF: (0x35, False),  # / (slash)
}

# 修饰键优先级：确保 ctrl 永远先于 win 按下，从而逆序释放时 win 一定先于 ctrl 释放
_MODIFIER_PRIORITY: dict[int, int] = {
    VK_LCONTROL: 0,
    VK_RCONTROL: 0,
    VK_LMENU: 1,
    VK_RMENU: 1,
    VK_LSHIFT: 2,
    VK_RSHIFT: 2,
    VK_LWIN: 3,
    VK_RWIN: 3,
}

# 键名（小写）到虚拟键码的映射表
_KEY_NAME_TO_VK: dict[str, int] = {
    # 修饰键
    "lctrl": VK_LCONTROL,
    "ctrl": VK_LCONTROL,
    "control": VK_LCONTROL,
    "lcontrol": VK_LCONTROL,
    "rctrl": VK_RCONTROL,
    "rcontrol": VK_RCONTROL,
    "lwin": VK_LWIN,
    "win": VK_LWIN,
    "windows": VK_LWIN,
    "lmeta": VK_LWIN,
    "meta": VK_LWIN,
    "super": VK_LWIN,
    "rwin": VK_RWIN,
    "rmeta": VK_RWIN,
    "lalt": VK_LMENU,
    "alt": VK_LMENU,
    "lmenu": VK_LMENU,
    "menu": VK_LMENU,
    "ralt": VK_RMENU,
    "rmenu": VK_RMENU,
    "altgr": VK_RMENU,
    "lshift": VK_LSHIFT,
    "shift": VK_LSHIFT,
    "rshift": VK_RSHIFT,
    # 常用控制与编辑键
    "backspace": 0x08,
    "bs": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "pause": 0x13,
    "capslock": 0x14,
    "caps": 0x14,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "spacebar": 0x20,
    "pgup": 0x21,
    "pageup": 0x21,
    "page_up": 0x21,
    "pgdn": 0x22,
    "pagedown": 0x22,
    "page_down": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "prtsc": 0x2C,
    "printscreen": 0x2C,
    "print_screen": 0x2C,
    "snapshot": 0x2C,
    "ins": 0x2D,
    "insert": 0x2D,
    "del": 0x2E,
    "delete": 0x2E,
    "apps": 0x5D,
    "contextmenu": 0x5D,
    "numlock": 0x90,
    "scrolllock": 0x91,
    # 媒体键
    "mute": 0xAD,
    "volume_mute": 0xAD,
    "voldown": 0xAE,
    "volume_down": 0xAE,
    "volup": 0xAF,
    "volume_up": 0xAF,
    "next_track": 0xB0,
    "prev_track": 0xB1,
    "media_stop": 0xB2,
    "play_pause": 0xB3,
    # 常见标点/符号键（US 标准键盘布局）
    ";": 0xBA,
    "semicolon": 0xBA,
    "=": 0xBB,
    "equal": 0xBB,
    "plus": 0xBB,
    ",": 0xBC,
    "comma": 0xBC,
    "-": 0xBD,
    "minus": 0xBD,
    ".": 0xBE,
    "period": 0xBE,
    "/": 0xBF,
    "slash": 0xBF,
    "`": 0xC0,
    "grave": 0xC0,
    "backquote": 0xC0,
    "[": 0xDB,
    "lbracket": 0xDB,
    "\\": 0xDC,
    "backslash": 0xDC,
    "]": 0xDD,
    "rbracket": 0xDD,
    "'": 0xDE,
    "quote": 0xDE,
}

# 字母键 a-z -> 0x41-0x5A
for _code in range(ord("a"), ord("z") + 1):
    _KEY_NAME_TO_VK[chr(_code)] = _code - ord("a") + 0x41

# 数字键 0-9 -> 0x30-0x39
for _digit in range(10):
    _KEY_NAME_TO_VK[str(_digit)] = 0x30 + _digit

# 功能键 f1-f24 -> 0x70-0x87
for _fn in range(1, 25):
    _KEY_NAME_TO_VK[f"f{_fn}"] = 0x6F + _fn


# Win32 SendInput 结构体定义（包含完整 union 以保证 64 位下 sizeof(INPUT) == 40）
_ULONG_PTR = ctypes.c_ulonglong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_ulong


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
        ("hi", _HARDWAREINPUT),
    ]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("_union",)
    _fields_ = [
        ("type", wintypes.DWORD),
        ("_union", _INPUT_UNION),
    ]


@dataclass(frozen=True)
class KeySpec:
    """解析后的单个按键规格。"""

    name: str
    vk: int
    extended: bool = False


@dataclass(frozen=True)
class KeyEvent:
    """一次底层按键按下或释放事件。"""

    name: str
    vk: int
    scan: int
    is_up: bool
    extended: bool
    use_scancode: bool = True

    @property
    def flags(self) -> int:
        val = 0
        if self.use_scancode:
            val |= KEYEVENTF_SCANCODE
        if self.extended:
            val |= KEYEVENTF_EXTENDEDKEY
        if self.is_up:
            val |= KEYEVENTF_KEYUP
        return val


def parse_hotkey(hotkey: str) -> list[KeySpec]:
    """解析组合键字符串为规范顺序的按键列表。

    规则：
    - 大小写不敏感，使用 `+` 分隔并自动忽略多余空白。
    - 修饰键优先于普通主键，且按 Ctrl -> Alt -> Shift -> Win 排序，
      确保 `lctrl+lwin`（即使写成 `lwin+lctrl`）始终先按 Ctrl 再按 Win，
      逆序释放时先放 Win 再放 Ctrl，防止误弹开始菜单。
    - 去重同 VK 重复声明。
    """
    if not isinstance(hotkey, str) or not hotkey.strip():
        raise ValueError("快捷键字符串不能为空")

    raw_tokens = [tok.strip().lower() for tok in hotkey.split("+")]
    if any(not tok for tok in raw_tokens):
        raise ValueError(f"无效快捷键格式: {hotkey!r}")

    parsed: list[tuple[int, int, KeySpec]] = []
    seen_vks: set[int] = set()
    for idx, token in enumerate(raw_tokens):
        vk = _KEY_NAME_TO_VK.get(token)
        if vk is None:
            raise ValueError(f"不支持的键名 {token!r}（来自快捷键 {hotkey!r}）")
        if vk in seen_vks:
            continue
        seen_vks.add(vk)
        priority = _MODIFIER_PRIORITY.get(vk, 10)
        spec = KeySpec(name=token, vk=vk, extended=vk in EXTENDED_VKS)
        parsed.append((priority, idx, spec))

    parsed.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in parsed]


_USER32: ctypes.WinDLL | None = None
if sys.platform == "win32":
    _USER32 = ctypes.WinDLL("user32", use_last_error=True)
    _USER32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
    _USER32.MapVirtualKeyW.restype = wintypes.UINT
    _USER32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    _USER32.SendInput.restype = wintypes.UINT


def _default_map_vk(vk: int) -> int:
    """调用 Win32 MapVirtualKeyW 获取扫描码。"""
    if _USER32 is None:
        return 0
    return int(_USER32.MapVirtualKeyW(vk, MAPVK_VK_TO_VSC)) & 0xFFFF


def _build_keybd_input(ev: KeyEvent) -> _KEYBDINPUT:
    """将 KeyEvent 构造为 Win32 _KEYBDINPUT 结构体。

    当 `ev.use_scancode` 为 True 时，按 Windows 与 SayAll 实证规范写入
    `wVk=0, wScan=ev.scan, dwFlags=ev.flags`（含 `KEYEVENTF_SCANCODE`），
    由内核自动翻译为带真实 `vkCode + scanCode + LLKHF_EXTENDED` 的硬件同形键盘事件；
    否则回退写入 `wVk=ev.vk, wScan=ev.scan, dwFlags=ev.flags`。
    """
    if ev.use_scancode:
        return _KEYBDINPUT(
            wVk=0,
            wScan=ev.scan,
            dwFlags=ev.flags,
            time=0,
            dwExtraInfo=0,
        )
    return _KEYBDINPUT(
        wVk=ev.vk,
        wScan=ev.scan,
        dwFlags=ev.flags,
        time=0,
        dwExtraInfo=0,
    )


def _default_send_input(events: Sequence[KeyEvent]) -> int:
    """调用 Win32 user32.SendInput 发送键盘事件序列。"""
    if _USER32 is None or not events:
        return 0

    arr_type = _INPUT * len(events)
    inputs = arr_type()
    for i, ev in enumerate(events):
        inputs[i].type = INPUT_KEYBOARD
        inputs[i].ki = _build_keybd_input(ev)

    sent = int(_USER32.SendInput(len(events), inputs, ctypes.sizeof(_INPUT)))
    if sent != len(events):
        err = ctypes.get_last_error()
        logger.warning("SendInput 发送数量不匹配 expected=%d sent=%d last_error=%d", len(events), sent, err)
    return sent


class HotkeySender:
    """线程安全的 Win32 组合键发送器。"""

    def __init__(
        self,
        hold_ms: int = 40,
        step_delay_ms: int = 10,
        hold_step_delay_ms: int = 80,
        *,
        send_input_fn: Callable[[Sequence[KeyEvent]], int] | None = None,
        map_vk_fn: Callable[[int], int] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self._hold_ms = max(0, int(hold_ms))
        self._step_delay_ms = max(0, int(step_delay_ms))
        self._hold_step_delay_ms = max(0, int(hold_step_delay_ms))
        self._send_input = send_input_fn or _default_send_input
        self._map_vk = map_vk_fn or _default_map_vk
        self._sleep = sleep_fn or time.sleep
        self._lock = threading.Lock()
        self._held_release_events: list[KeyEvent] = []

    def build_sequence(self, hotkey: str) -> tuple[list[KeyEvent], list[KeyEvent]]:
        """根据快捷键字符串生成按下序列与严格逆序的释放序列。"""
        specs = parse_hotkey(hotkey)
        press_events: list[KeyEvent] = []
        for spec in specs:
            phys = _VK_TO_PHYSICAL_SCAN.get(spec.vk)
            if phys is not None:
                scan, extended = phys
                use_scancode = True
            else:
                scan = int(self._map_vk(spec.vk)) & 0xFFFF
                extended = spec.extended
                use_scancode = False
            press_events.append(
                KeyEvent(
                    name=spec.name,
                    vk=spec.vk,
                    scan=scan,
                    is_up=False,
                    extended=extended,
                    use_scancode=use_scancode,
                )
            )
        release_events = [
            KeyEvent(
                name=ev.name,
                vk=ev.vk,
                scan=ev.scan,
                is_up=True,
                extended=ev.extended,
                use_scancode=ev.use_scancode,
            )
            for ev in reversed(press_events)
        ]
        return press_events, release_events

    def press_hotkey(self, hotkey: str) -> bool:
        """按下并保持组合键不松开（适用于微信/豆包/Chatterfly 按住说话模式）。"""
        if not hotkey or not hotkey.strip():
            return False
        try:
            press_events, release_events = self.build_sequence(hotkey)
        except ValueError as exc:
            logger.warning("忽略无效快捷键 %r: %s", hotkey, exc)
            return False

        step_sec = self._hold_step_delay_ms / 1000.0
        with self._lock:
            # 先释放之前可能残留的按住键，防止修饰键重叠
            if self._held_release_events:
                self._release_events_locked(self._held_release_events, step_sec)
                self._held_release_events = []

            pressed_count = 0
            try:
                for idx, ev in enumerate(press_events):
                    sent = self._send_input([ev])
                    logger.debug(
                        "SendInput DOWN key=%s vk=0x%02X scan=0x%02X ext=%s sc=%s sent=%s",
                        ev.name,
                        ev.vk,
                        ev.scan,
                        ev.extended,
                        ev.use_scancode,
                        sent,
                    )
                    pressed_count += 1
                    if step_sec > 0 and idx < len(press_events) - 1:
                        self._sleep(step_sec)
                self._held_release_events = list(release_events)
                return True
            except Exception:
                to_release = release_events[len(release_events) - pressed_count :]
                self._release_events_locked(to_release, step_sec)
                self._held_release_events = []
                raise

    def release_hotkey(self, hotkey: str | None = None) -> bool:
        """按严格逆序释放之前通过 press_hotkey 按住的组合键（例如先松 lwin 再松 lctrl）。"""
        step_sec = self._hold_step_delay_ms / 1000.0
        with self._lock:
            if self._held_release_events:
                to_release = self._held_release_events
                self._held_release_events = []
                self._release_events_locked(to_release, step_sec)
                return True
            if not hotkey or not hotkey.strip():
                return False
            try:
                _, release_events = self.build_sequence(hotkey)
            except ValueError as exc:
                logger.warning("忽略无效释放快捷键 %r: %s", hotkey, exc)
                return False
            self._release_events_locked(release_events, step_sec)
            return True

    def _release_events_locked(self, events: Sequence[KeyEvent], step_sec: float) -> None:
        for idx, ev in enumerate(events):
            try:
                sent = self._send_input([ev])
                logger.debug(
                    "SendInput UP key=%s vk=0x%02X scan=0x%02X ext=%s sc=%s sent=%s",
                    ev.name,
                    ev.vk,
                    ev.scan,
                    ev.extended,
                    ev.use_scancode,
                    sent,
                )
            except Exception:
                logger.exception("释放按键失败 key=%s vk=0x%02X", ev.name, ev.vk)
            if step_sec > 0 and idx < len(events) - 1:
                self._sleep(step_sec)

    def send_hotkey(self, hotkey: str, hold_ms: int | None = None) -> bool:
        """发送组合键：依次按下 -> 保持 hold_ms -> 逆序释放。"""
        if not hotkey or not hotkey.strip():
            return False

        try:
            press_events, release_events = self.build_sequence(hotkey)
        except ValueError as exc:
            logger.warning("忽略无效快捷键 %r: %s", hotkey, exc)
            return False

        effective_hold_ms = self._hold_ms if hold_ms is None else max(0, int(hold_ms))
        step_sec = self._step_delay_ms / 1000.0
        hold_sec = effective_hold_ms / 1000.0

        with self._lock:
            pressed_count = 0
            try:
                for idx, ev in enumerate(press_events):
                    self._send_input([ev])
                    pressed_count += 1
                    if step_sec > 0 and idx < len(press_events) - 1:
                        self._sleep(step_sec)

                if hold_sec > 0:
                    self._sleep(hold_sec)
            finally:
                # 仅释放已按下的键（并严格保持逆序），防止异常导致修饰键卡死
                to_release = release_events[len(release_events) - pressed_count :]
                for idx, ev in enumerate(to_release):
                    try:
                        self._send_input([ev])
                    except Exception:
                        logger.exception("释放按键失败 key=%s vk=0x%02X", ev.name, ev.vk)
                    if step_sec > 0 and idx < len(to_release) - 1:
                        self._sleep(step_sec)

        return True


_DEFAULT_SENDER: HotkeySender | None = None
_DEFAULT_SENDER_LOCK = threading.Lock()


def send_hotkey(hotkey: str, hold_ms: int = 40) -> bool:
    """模块级快捷函数：使用默认 HotkeySender 发送组合键。"""
    global _DEFAULT_SENDER
    with _DEFAULT_SENDER_LOCK:
        if _DEFAULT_SENDER is None:
            _DEFAULT_SENDER = HotkeySender()
        sender = _DEFAULT_SENDER
    return sender.send_hotkey(hotkey, hold_ms=hold_ms)
