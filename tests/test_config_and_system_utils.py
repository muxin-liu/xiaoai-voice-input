"""单元测试：配置契约、三输入法热键解析、快捷键友好格式化、脱敏诊断与导入校验。"""

from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _PROJECT_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from mouse_voice.core import (
    DEFAULT_CONFIG,
    apply_voice_engine,
    build_sanitized_diagnostics,
    check_chatterfly_uipi_status,
    format_hotkey_display,
    get_autostart,
    is_current_process_elevated,
    load_config,
    mask_mac,
    relaunch_as_admin,
    resolve_voice_binding,
    sanitize_log_text,
    set_autostart,
    split_hotkey_chips,
    validate_and_normalize_import_config,
)


class TestConfigContract(unittest.TestCase):
    """验证新版 DEFAULT_CONFIG、config.default.json 与 config.json 契约完整性。"""

    def test_default_config_schema_and_disk_configs(self) -> None:
        self.assertEqual(DEFAULT_CONFIG["app"]["version"], "1.0.0")
        self.assertFalse(DEFAULT_CONFIG["app"]["onboarding_completed"])
        self.assertFalse(DEFAULT_CONFIG["app"]["autostart"])
        self.assertTrue(DEFAULT_CONFIG["audio"]["highpass_enabled"])
        self.assertTrue(DEFAULT_CONFIG["audio"]["agc_enabled"])
        self.assertEqual(DEFAULT_CONFIG["voice"]["engine"], "wetype")
        self.assertEqual(
            DEFAULT_CONFIG["translate_click"],
            {"enabled": True, "label": "回车", "hotkey": "enter"},
        )
        self.assertEqual(DEFAULT_CONFIG["gesture"]["trigger_keys"], ["trans_long"])
        self.assertEqual(DEFAULT_CONFIG["gesture"]["confirm_dwell_ms"], 420)
        self.assertEqual(DEFAULT_CONFIG["gesture"]["timeout_sec"], 4.0)
        self.assertEqual(
            DEFAULT_CONFIG["gesture"]["actions"],
            {
                "left": {"label": "复制", "hotkey": "ctrl+c"},
                "right": {"label": "粘贴", "hotkey": "ctrl+v"},
                "up": {"label": "撤销", "hotkey": "ctrl+z"},
                "down": {"label": "换行", "hotkey": "shift+enter"},
            },
        )
        self.assertNotIn("show_voice_hud", DEFAULT_CONFIG["ui"])
        self.assertEqual(DEFAULT_CONFIG["ui"]["theme"], "system")

        for fname in ("config.default.json", "config.json"):
            path = _PROJECT_ROOT / fname
            self.assertTrue(path.is_file(), f"缺少配置文件: {fname}")
            raw = json.loads(path.read_text(encoding="utf-8"))
            if fname == "config.default.json":
                self.assertFalse(raw["app"]["onboarding_completed"])
            else:
                self.assertIsInstance(raw["app"]["onboarding_completed"], bool)
            self.assertEqual(raw["device"]["mac"], "fc:14:99:e5:40:3c")
            self.assertEqual(raw["voice"]["engine"], "wetype")
            self.assertEqual(raw["voice"]["ime_trigger_hotkey"], "lctrl+lwin")
            self.assertEqual(raw["gesture"]["trigger_keys"], ["trans_long"])
            self.assertEqual(raw["gesture"]["confirm_dwell_ms"], 420)
            self.assertEqual(raw["gesture"]["timeout_sec"], 4.0)
            self.assertNotIn("show_voice_hud", raw["ui"])

    def test_resolve_and_apply_voice_engine(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.assertEqual(resolve_voice_binding(cfg), ("wetype", "lctrl+lwin", "hold"))
        self.assertEqual(list(DEFAULT_CONFIG["voice"]["engine_profiles"].keys()), ["wetype"])

        # apply_voice_engine 更新微信输入法自定义快捷键与模式
        cfg2 = apply_voice_engine(copy.deepcopy(DEFAULT_CONFIG), "wetype", custom_hotkey="lctrl+lalt")
        self.assertEqual(cfg2["voice"]["engine"], "wetype")
        self.assertEqual(cfg2["voice"]["ime_trigger_hotkey"], "lctrl+lalt")
        self.assertEqual(cfg2["voice"]["ime_stop_hotkey"], "lctrl+lalt")
        self.assertEqual(cfg2["voice"]["ime_hotkey_style"], "hold")

        # 旧版废弃引擎名自动安全回退至 wetype
        stale = copy.deepcopy(DEFAULT_CONFIG)
        stale["voice"]["engine"] = "doubao"
        self.assertEqual(resolve_voice_binding(stale), ("wetype", "lctrl+lwin", "hold"))

        # 向后兼容：外部显式覆写自定义热键与模式
        legacy = copy.deepcopy(DEFAULT_CONFIG)
        legacy["voice"]["ime_trigger_hotkey"] = "f8"
        legacy["voice"]["ime_hotkey_style"] = "tap"
        self.assertEqual(resolve_voice_binding(legacy), ("wetype", "f8", "tap"))

        with self.assertRaises(ValueError):
            apply_voice_engine(copy.deepcopy(DEFAULT_CONFIG), "nonexistent_ime")


class TestSystemUtils(unittest.TestCase):
    """验证快捷键格式化、脱敏诊断、配置导入校验与自启异常安全。"""

    def test_format_hotkey_display_and_chips(self) -> None:
        self.assertEqual(format_hotkey_display("lctrl+lwin"), "左 Ctrl + 左 Win")
        self.assertEqual(split_hotkey_chips("lctrl+lwin"), ["左 Ctrl", "左 Win"])
        self.assertEqual(format_hotkey_display("shift+enter"), "Shift + Enter")
        self.assertEqual(split_hotkey_chips("shift+enter"), ["Shift", "Enter"])
        self.assertEqual(format_hotkey_display("ralt"), "右 Alt")
        self.assertEqual(format_hotkey_display("rctrl+rwin+lalt"), "右 Ctrl + 右 Win + 左 Alt")
        self.assertEqual(format_hotkey_display("ctrl+c"), "Ctrl + C")
        self.assertEqual(format_hotkey_display("lwin+h"), "左 Win + H")
        self.assertEqual(
            split_hotkey_chips("ctrl+alt+backspace+space+tab"),
            ["Ctrl", "Alt", "Backspace", "Space", "Tab"],
        )
        self.assertEqual(format_hotkey_display(""), "")
        self.assertEqual(split_hotkey_chips("   "), [])

    def test_mask_mac_and_sanitized_diagnostics(self) -> None:
        self.assertEqual(mask_mac("fc:14:99:e5:40:3c"), "**:**:**:**:40:3c")
        self.assertEqual(mask_mac("FC-14-99-E5-40-3C"), "**-**-**-**-40-3c")

        raw_log = (
            r"12:00:01 [INFO] root: 启动路径 C:\Users\张三\AppData\Local\VoxMouse" + "\n"
            r"12:00:02 [INFO] ble: 连接设备 fc:14:99:e5:40:3c 成功" + "\n"
            r"12:00:03 [DEBUG] audio: raw=180102030405060708090a0b0c0d0e0f10111213141516171819"
        )
        cleaned = sanitize_log_text(raw_log)
        self.assertNotIn("张三", cleaned)
        self.assertNotIn("fc:14:99:e5", cleaned.lower())
        self.assertIn("40:3c", cleaned.lower())
        self.assertIn("<REDACTED_HEX>", cleaned)

        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "voxmouse.log"
            # 写 55 行日志，验证仅保留最近 40 行且脱敏
            lines = [
                f"12:00:{i:02d} [INFO] ble: user=C:\\Users\\SecretUser\\log mac=fc:14:99:e5:40:3c line={i}"
                for i in range(55)
            ]
            log_file.write_text("\n".join(lines), encoding="utf-8")

            diag = build_sanitized_diagnostics(
                DEFAULT_CONFIG,
                runtime={
                    "ble_connected": True,
                    "battery_percent": 85,
                    "vbcable": {
                        "installed": True,
                        "active_endpoint_name": "CABLE Input (VB-Audio Virtual Cable)",
                        "default_input_name": "CABLE Output (VB-Audio Virtual Cable)",
                        "is_fallback_16ch": False,
                    },
                },
                log_path=log_file,
            )
            self.assertIn("v1.0.0", diag)
            self.assertIn("85%", diag)
            self.assertIn("微信输入法", diag)
            self.assertIn("左 Ctrl + 左 Win", diag)
            self.assertIn("**:**:**:**:40:3c", diag)
            self.assertNotIn("fc:14:99:e5", diag.lower())
            self.assertNotIn("SecretUser", diag)
            self.assertIn("line=54", diag)
            self.assertIn("line=15", diag)
            self.assertNotIn("line=10", diag)

    def test_validate_and_normalize_import_config(self) -> None:
        with self.assertRaises(ValueError):
            validate_and_normalize_import_config(["not", "a", "dict"])  # type: ignore[arg-type]

        raw = {
            "unknown_section": {"evil": True},
            "audio": {
                "gain": 99.0,
                "sample_rate": 12345,
                "highpass_enabled": False,
                "agc_enabled": True,
            },
            "voice": {"engine": "doubao"},
            "translate_click": {"enabled": True, "label": "发送", "hotkey": "Ctrl+Enter"},
            "gesture": {
                "deadzone_px": 5,
                "confirm_dwell_ms": 9999,
                "trigger_keys": ["trans_long", "bad_key"],
            },
            "ui": {"theme": "dark", "show_voice_hud": True, "beep_feedback": False},
        }
        normalized = validate_and_normalize_import_config(raw)
        self.assertNotIn("unknown_section", normalized)
        self.assertEqual(normalized["audio"]["gain"], 5.0)
        self.assertEqual(normalized["audio"]["sample_rate"], 16000)
        self.assertFalse(normalized["audio"]["highpass_enabled"])
        self.assertEqual(normalized["voice"]["engine"], "wetype")
        self.assertEqual(normalized["voice"]["ime_trigger_hotkey"], "lctrl+lwin")
        self.assertEqual(list(normalized["voice"]["engine_profiles"].keys()), ["wetype"])
        self.assertEqual(normalized["translate_click"]["hotkey"], "ctrl+enter")
        self.assertEqual(normalized["gesture"]["deadzone_px"], 10)
        self.assertEqual(normalized["gesture"]["confirm_dwell_ms"], 1200)
        self.assertEqual(normalized["gesture"]["trigger_keys"], ["trans_long"])
        self.assertNotIn("show_voice_hud", normalized["ui"])
        self.assertEqual(normalized["ui"]["theme"], "dark")
        self.assertFalse(normalized["ui"]["beep_feedback"])

    def test_autostart_exception_safe(self) -> None:
        # 模拟 winreg 异常时返回 False 而不崩溃
        with mock.patch("winreg.OpenKey", side_effect=PermissionError("denied")):
            self.assertFalse(get_autostart())
        with mock.patch("winreg.CreateKeyEx", side_effect=PermissionError("denied")):
            self.assertFalse(set_autostart(True))

    def test_uipi_elevation_and_relaunch_exception_safe(self) -> None:
        # 1. 正常调用返回布尔值与规范字典，绝不抛异常
        self_elev = is_current_process_elevated()
        self.assertIsInstance(self_elev, bool)

        status = check_chatterfly_uipi_status()
        self.assertEqual(set(status.keys()), {"running", "elevated", "self_elevated", "uipi_blocked"})
        for val in status.values():
            self.assertIsInstance(val, bool)

        # 2. 底层 ctypes.WinDLL 异常时优雅回退为 False
        with mock.patch("mouse_voice.core.system_utils.ctypes.WinDLL", side_effect=OSError("blocked")):
            self.assertFalse(is_current_process_elevated())
            fallback = check_chatterfly_uipi_status()
            self.assertEqual(
                fallback,
                {"running": False, "elevated": False, "self_elevated": False, "uipi_blocked": False},
            )
            self.assertFalse(relaunch_as_admin())

        # 3. 模拟 ShellExecuteW 成功 (>32) 与被用户取消 (<=32)
        fake_shell32 = mock.MagicMock()
        fake_shell32.ShellExecuteW.return_value = 42
        with mock.patch("mouse_voice.core.system_utils.ctypes.WinDLL", return_value=fake_shell32):
            self.assertTrue(relaunch_as_admin(["--minimized"]))
            fake_shell32.ShellExecuteW.assert_called_once()
            call_args = fake_shell32.ShellExecuteW.call_args[0]
            self.assertEqual(call_args[1], "runas")
            self.assertIn("--minimized", call_args[3])

        fake_shell32.ShellExecuteW.reset_mock()
        fake_shell32.ShellExecuteW.return_value = 5  # SE_ERR_ACCESSDENIED / UAC 取消
        with mock.patch("mouse_voice.core.system_utils.ctypes.WinDLL", return_value=fake_shell32):
            self.assertFalse(relaunch_as_admin())


if __name__ == "__main__":
    unittest.main(verbosity=2)
