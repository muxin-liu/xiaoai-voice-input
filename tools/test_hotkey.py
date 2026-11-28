"""探测豆包输入法的语音快捷键组合。

依次模拟几种候选组合，每种间隔 4 秒，请观察豆包是否弹出语音输入条。

注意：这是模拟真实按键，会在当前焦点窗口生效。
建议先把光标放在记事本里再运行。

用法：python tools/test_hotkey.py
"""
import ctypes
import time

user32 = ctypes.windll.user32
KEYEVENTF_KEYUP = 0x0002

VK = {"ctrl": 0x11, "alt": 0x12, "shift": 0x10, "win": 0x5B, "space": 0x20}


def key(vk, up=False):
    user32.keybd_event(vk, 0, KEYEVENTF_KEYUP if up else 0, 0)


def tap(mods, keyname, hold=0.12):
    for m in mods:
        key(VK[m])
        time.sleep(0.03)
    key(VK[keyname])
    time.sleep(hold)
    key(VK[keyname], True)
    for m in reversed(mods):
        time.sleep(0.03)
        key(VK[m], True)


CANDIDATES = [
    ("Alt + Space", ["alt"], "space"),
    ("Ctrl + Space", ["ctrl"], "space"),
    ("Shift + Space", ["shift"], "space"),
    ("Ctrl + Alt + Space", ["ctrl", "alt"], "space"),
    ("Win + Space", ["win"], "space"),
    ("单独 Space", [], "space"),
]


def main():
    print("=" * 66)
    print("请把光标放进记事本，然后盯住屏幕看豆包是否有反应。")
    print("每个组合试一次，间隔 4 秒。")
    print("=" * 66, flush=True)
    for i, (name, mods, k) in enumerate(CANDIDATES, 1):
        time.sleep(4)
        print(f"[{i}/{len(CANDIDATES)}] 发送 {name} …", flush=True)
        tap(mods, k)
    print("\n完成。请在下面告诉我：哪一个组合让豆包弹出了语音输入？")


if __name__ == "__main__":
    main()
