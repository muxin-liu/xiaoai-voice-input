"""声鼠 VoxMouse 桌面 UI、零焦点 HUD 与设置界面独立验证脚本。

运行方式：
    py -3.13 tests/demo_ui.py                  # 执行全套自动化实测并输出预览图到 _workflow/ui_preview/
    py -3.13 tests/demo_ui.py --interactive    # 延长展示时间，人工肉眼观摩桌面浮窗动效
    py -3.13 tests/demo_ui.py --open-settings  # 拉起独立子进程 pywebview 设置窗口实机体验
"""

from __future__ import annotations

import argparse
import copy
import ctypes
from ctypes import wintypes
from html.parser import HTMLParser
import math
from pathlib import Path
import sys
import time
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mouse_voice.core.config import DEFAULT_CONFIG, load_config  # noqa: E402
from mouse_voice.core.events import EventBus  # noqa: E402
from mouse_voice.core.state import AppState, GestureDir  # noqa: E402
from mouse_voice.ui.hud_overlay import (  # noqa: E402
    HUD_EX_STYLE,
    HudOverlay,
    WS_EX_LAYERED,
    WS_EX_NOACTIVATE,
    WS_EX_TOOLWINDOW,
    WS_EX_TOPMOST,
    WS_EX_TRANSPARENT,
    format_hotkey_caps,
)
from mouse_voice.ui.settings_app import (  # noqa: E402
    SettingsBridge,
    build_settings_html,
    open_settings_window,
)
from mouse_voice.ui.tray import TrayController, load_tray_icons  # noqa: E402

GWL_EXSTYLE = -20
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.GetForegroundWindow.argtypes = []
_user32.GetForegroundWindow.restype = wintypes.HWND
_user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.GetWindowLongW.restype = ctypes.c_long


class _StrictHtmlValidator(HTMLParser):
    """检查 HTML 标签闭合与基本语法完整性（忽略 HTML5 自闭合标签与 SVG 内嵌元素）。"""

    VOID_TAGS = {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
        "path",
        "rect",
        "circle",
        "line",
        "stop",
        "polygon",
        "polyline",
        "ellipse",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.errors: list[str] = []
        self.tag_count = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tag_count += 1
        t = tag.lower()
        if t not in self.VOID_TAGS:
            self.stack.append(t)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tag_count += 1

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self.VOID_TAGS:
            return
        if not self.stack:
            self.errors.append(f"多余的闭合标签 </{t}>")
            return
        if self.stack[-1] == t:
            self.stack.pop()
        else:
            self.errors.append(f"标签嵌套不匹配：期望 </{self.stack[-1]}> 实际 </{t}>")


def verify_hud_overlay(preview_dir: Path, interactive: bool = False) -> None:
    print("\n[1/3] 验证 HudOverlay（纯 Win32 分层窗口 + 零焦点抢占 + 动效渲染）...")
    bus = EventBus()
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    hud = HudOverlay(bus, cfg)

    assert hud.start(timeout=3.0), "HudOverlay 启动失败"
    assert hud.hwnd != 0, "HudOverlay hwnd 为 0"

    # 验证扩展窗口样式
    ex_style = _user32.GetWindowLongW(hud.hwnd, GWL_EXSTYLE)
    for flag_name, flag_val in (
        ("WS_EX_LAYERED", WS_EX_LAYERED),
        ("WS_EX_TOPMOST", WS_EX_TOPMOST),
        ("WS_EX_TOOLWINDOW", WS_EX_TOOLWINDOW),
        ("WS_EX_NOACTIVATE", WS_EX_NOACTIVATE),
        ("WS_EX_TRANSPARENT", WS_EX_TRANSPARENT),
    ):
        assert (ex_style & flag_val) == flag_val, f"缺少关键窗口样式 {flag_name} (ex_style=0x{ex_style:08x})"
    assert (ex_style & HUD_EX_STYLE) == HUD_EX_STYLE

    # 验证键帽映射
    assert format_hotkey_caps("lctrl+lwin") == ["Ctrl", "Win"]
    assert format_hotkey_caps("ctrl+c") == ["Ctrl", "C"]
    assert format_hotkey_caps("alt+tab") == ["Alt", "Tab"]

    fg_before = int(_user32.GetForegroundWindow() or 0)
    print(f"  - HUD 窗口创建成功 hwnd=0x{hud.hwnd:X}，ex_style=0x{ex_style:08X}，当前前台窗口=0x{fg_before:X}")

    try:
        # 1) 语音输入胶囊 + 模拟实时电平
        bus.publish("state.changed", {"state": AppState.VOICE_ACTIVE, "detail": {}})
        step_sleep = 0.14 if interactive else 0.05
        for i in range(12):
            rms = 0.25 + 0.65 * abs(math.sin(i * 0.55))
            bus.publish("audio.level", {"rms": rms})
            time.sleep(step_sleep)
            if i == 6:
                frame = hud.render_frame()
                assert frame is not None
                frame[0].save(preview_dir / "hud_voice.png")
            fg_now = int(_user32.GetForegroundWindow() or 0)
            assert fg_now == fg_before, f"语音 HUD 抢占了前台焦点！before=0x{fg_before:X}, now=0x{fg_now:X}"
            assert fg_now != hud.hwnd, "HUD 窗口自身获得了前台焦点！"
        print("  - 语音输入胶囊 + 9 柱电平动画验证通过，前台焦点 100% 保持不变")

        # 2) 手势罗盘（ARMED -> 四向 preview -> 350ms 触发确认闪光 -> 自动淡出）
        bus.publish("state.changed", {"state": AppState.GESTURE_ARMED, "detail": {}})
        time.sleep(0.18 if interactive else 0.08)
        frame_armed = hud.render_frame()
        assert frame_armed is not None
        frame_armed[0].save(preview_dir / "hud_gesture_armed.png")
        assert int(_user32.GetForegroundWindow() or 0) == fg_before

        for gdir, dx, dy in (
            (GestureDir.UP, 4, -72),
            (GestureDir.RIGHT, 76, 6),
            (GestureDir.DOWN, -2, 74),
            (GestureDir.LEFT, -78, -5),
        ):
            bus.publish("state.changed", {"state": AppState.GESTURE_DIR, "detail": {"dir": gdir}})
            bus.publish(
                "gesture.preview",
                {
                    "dir": gdir,
                    "label": cfg["gesture"]["actions"][gdir.value]["label"],
                    "hotkey": cfg["gesture"]["actions"][gdir.value]["hotkey"],
                    "dx": dx,
                    "dy": dy,
                },
            )
            time.sleep(0.28 if interactive else 0.07)
            if gdir == GestureDir.UP:
                frame_dir = hud.render_frame()
                assert frame_dir is not None
                frame_dir[0].save(preview_dir / "hud_gesture_dir.png")
            fg_now = int(_user32.GetForegroundWindow() or 0)
            assert fg_now == fg_before, f"手势 HUD({gdir}) 抢占了前台焦点！"

        bus.publish(
            "gesture.triggered",
            {"dir": GestureDir.UP, "label": "复制", "hotkey": "ctrl+c"},
        )
        bus.publish("state.changed", {"state": AppState.IDLE, "detail": {}})
        time.sleep(0.08)
        frame_confirm = hud.render_frame()
        assert frame_confirm is not None, "触发确认闪光期间 HUD 提前消失"
        frame_confirm[0].save(preview_dir / "hud_gesture_confirm.png")
        time.sleep(0.55)
        assert hud.render_frame() is None, "确认闪光 + 淡出结束后 HUD 未自动隐藏"
        assert int(_user32.GetForegroundWindow() or 0) == fg_before
        print("  - 四向手势罗盘 + 350ms 确认闪光 + 自动淡出验证通过，前台焦点 100% 保持不变")

        # 3) 错误提示胶囊
        bus.publish(
            "state.changed",
            {
                "state": AppState.ERROR,
                "detail": {"message": "鼠标通道被占用，请检查 SayAll 设备绑定"},
            },
        )
        time.sleep(0.35 if interactive else 0.12)
        frame_err = hud.render_frame()
        assert frame_err is not None
        frame_err[0].save(preview_dir / "hud_error.png")
        assert int(_user32.GetForegroundWindow() or 0) == fg_before
        print("  - 错误提示胶囊渲染验证通过，前台焦点 100% 保持不变")
    finally:
        hud.stop()
        assert not hud.is_running, "HudOverlay 停止后仍处于运行态"


def verify_tray_controller(preview_dir: Path) -> None:
    print("\n[2/3] 验证 TrayController（图标加载 + 兜底绘制 + 事件订阅 + 手势开关持久化）...")
    # 1) 真实 assets/icons 图标加载
    real_icons = load_tray_icons()
    assert set(real_icons.keys()) == {"idle", "voice", "gesture", "offline"}
    for k, img in real_icons.items():
        assert img.mode == "RGBA" and img.size == (64, 64), f"真实图标规格异常 {k}: {img.size} {img.mode}"

    # 2) 目录不存在时自动兜底绘制（不崩溃）
    fallback_icons = load_tray_icons(icons_dir=preview_dir / "__nonexistent_icons_dir__")
    assert set(fallback_icons.keys()) == {"idle", "voice", "gesture", "offline"}
    for k, img in fallback_icons.items():
        assert img.mode == "RGBA" and img.size == (64, 64), f"兜底图标规格异常 {k}"
    print("  - 4 态真实图标与 Pillow 动态兜底图标均验证通过")

    # 3) 控制器事件联动与右键菜单手势切换
    bus = EventBus()
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    test_cfg_path = preview_dir / "tray_test_config.json"
    if test_cfg_path.exists():
        test_cfg_path.unlink()

    config_events: list[dict[str, Any]] = []
    bus.subscribe("config.updated", lambda _t, p: config_events.append(p))

    toggled_values: list[bool] = []
    tray = TrayController(
        bus,
        cfg,
        on_toggle_gesture=lambda enabled: toggled_values.append(enabled),
        config_path=test_cfg_path,
    )
    try:
        assert tray.current_icon_key == "offline"
        assert "未连接" in tray.status_text

        bus.publish("ble.connected", {"mac": "fc:14:99:e5:40:3c", "name": "Mi Voice Mouse"})
        bus.publish("ble.battery", {"percent": 90})
        assert tray.current_icon_key == "idle"
        assert "已连接" in tray.status_text and "90%" in tray.status_text
        assert "声鼠 VoxMouse" in tray.tooltip_text and "90%" in tray.tooltip_text

        bus.publish("state.changed", {"state": AppState.VOICE_ACTIVE, "detail": {}})
        assert tray.current_icon_key == "voice"
        assert "语音输入" in tray.tooltip_text

        bus.publish("state.changed", {"state": AppState.GESTURE_DIR, "detail": {"dir": GestureDir.RIGHT}})
        assert tray.current_icon_key == "gesture"

        # 切换手势开关并验证保存与 config.updated 广播
        new_enabled = tray.toggle_gesture()
        assert new_enabled is False
        assert tray.gesture_enabled is False
        assert toggled_values == [False]
        assert len(config_events) == 1
        assert config_events[0]["config"]["gesture"]["enabled"] is False
        reloaded = load_config(test_cfg_path)
        assert reloaded["gesture"]["enabled"] is False

        bus.publish("ble.disconnected", {"reason": "sleep"})
        assert tray.current_icon_key == "offline"
        print("  - TrayController 状态机、电量提示与配置广播全部验证通过")
    finally:
        tray.stop()


def verify_settings_app(preview_dir: Path) -> None:
    print("\n[3/3] 验证 settings_app（HTML 语法校验 + VoxMouse 品牌规范 + SettingsBridge 持久化）...")
    html = build_settings_html(DEFAULT_CONFIG)
    validator = _StrictHtmlValidator()
    validator.feed(html)
    validator.close()

    assert not validator.errors, f"settings_app HTML 存在标签错误: {validator.errors}"
    assert not validator.stack, f"settings_app HTML 存在未闭合标签: {validator.stack}"
    assert validator.tag_count >= 80, f"HTML 标签数量异常偏少: {validator.tag_count}"

    for must_have in (
        "声鼠 VoxMouse",
        "与 SayAll 共存说明",
        "仅绑定遥控器",
        "voice_ime_trigger_hotkey",
        "audio_gain",
        "voice_start_delay_ms",
        "voice_stop_tail_ms",
        "gesture_deadzone_px",
        "ui_show_voice_hud",
        "ui_beep_feedback",
        'data-theme="dark"',
        "<svg",
        "lctrl+lwin",
    ):
        assert must_have in html, f"设置页 HTML 缺少关键内容：{must_have}"

    (preview_dir / "settings_preview.html").write_text(html, encoding="utf-8")

    # 测试 SettingsBridge 清洗、原子写入与恢复默认
    test_cfg_path = preview_dir / "settings_test_config.json"
    if test_cfg_path.exists():
        test_cfg_path.unlink()

    bridge = SettingsBridge(test_cfg_path)
    initial = bridge.get_config()
    assert initial["voice"]["ime_trigger_hotkey"] == "lctrl+lwin"

    modified = copy.deepcopy(initial)
    modified["audio"]["gain"] = 99.0  # 测试越界钳制 -> 5.0
    modified["gesture"]["deadzone_px"] = 68
    modified["gesture"]["actions"]["up"] = {"label": "区域截屏", "hotkey": "LWIN+SHIFT+S"}
    res = bridge.save_config(modified)
    assert res["ok"] is True
    assert res["config"]["audio"]["gain"] == 5.0
    assert res["config"]["gesture"]["deadzone_px"] == 68
    assert res["config"]["gesture"]["actions"]["up"]["hotkey"] == "lwin+shift+s"

    disk_cfg = load_config(test_cfg_path)
    assert disk_cfg["gesture"]["deadzone_px"] == 68

    reset_res = bridge.reset_defaults()
    assert reset_res["ok"] is True
    assert reset_res["config"]["audio"]["gain"] == DEFAULT_CONFIG["audio"]["gain"]
    print(f"  - settings_app HTML 语法校验通过（共解析 {validator.tag_count} 个标签），SettingsBridge 读写校验通过")


def main() -> int:
    parser = argparse.ArgumentParser(description="声鼠 VoxMouse UI 独立验证脚本")
    parser.add_argument("--interactive", action="store_true", help="延长浮窗演示时间以便人工观看")
    parser.add_argument("--open-settings", action="store_true", help="通过独立子进程打开 pywebview 设置窗口")
    args = parser.parse_args()

    preview_dir = PROJECT_ROOT / "_workflow" / "ui_preview"
    preview_dir.mkdir(parents=True, exist_ok=True)

    verify_hud_overlay(preview_dir, interactive=args.interactive)
    verify_tray_controller(preview_dir)
    verify_settings_app(preview_dir)

    if args.open_settings:
        print("\n[附加] 正在通过独立子进程启动 pywebview 设置窗口...")
        proc = open_settings_window(
            config_path=preview_dir / "settings_interactive_config.json",
            on_config_changed=lambda cfg: print("  [热重载回调] 检测到配置已保存:", cfg["voice"]["ime_trigger_hotkey"]),
        )
        proc.wait()

    print(f"\nALL UI CHECKS PASSED! 预览文件已输出至：{preview_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
