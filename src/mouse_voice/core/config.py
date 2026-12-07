"""配置加载、默认值合并、语音引擎解析与持久化。"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any

DEFAULT_CONFIG: dict[str, Any] = {
    "app": {
        "version": "1.0.0",
        "onboarding_completed": False,
        "autostart": False,
    },
    "device": {
        "mac": "fc:14:99:e5:40:3c",
        "vid": "2717",
        "pid": "501d",
        "auto_reconnect_sec": 3.0,
    },
    "audio": {
        "output_device_keyword": "CABLE Input",
        "sample_rate": 16000,
        "channels": 1,
        "gain": 1.5,
        "highpass_enabled": True,
        "agc_enabled": True,
        "release_stream_when_idle": True,
    },
    "voice": {
        "mode": "toggle",
        "trigger_keys": ["voice_click", "voice_long"],
        "engine": "wetype",
        "engine_profiles": {
            "wetype": {"label": "微信输入法", "hotkey": "lctrl+lwin", "style": "hold"},
        },
        "ime_hotkey_style": "hold",
        "ime_trigger_hotkey": "lctrl+lwin",
        "ime_stop_hotkey": "lctrl+lwin",
        "start_delay_ms": 120,
        "stop_tail_ms": 250,
        "max_duration_sec": 60,
        "auto_stop_silence_sec": 0.0,
    },
    "translate_click": {
        "enabled": True,
        "label": "回车",
        "hotkey": "enter",
    },
    "gesture": {
        "enabled": True,
        "trigger_keys": ["trans_long"],
        "deadzone_px": 50,
        "confirm_dwell_ms": 420,
        "timeout_sec": 4.0,
        "cancel_on_click": True,
        "actions": {
            "left": {"label": "复制", "hotkey": "ctrl+c"},
            "right": {"label": "粘贴", "hotkey": "ctrl+v"},
            "up": {"label": "撤销", "hotkey": "ctrl+z"},
            "down": {"label": "换行", "hotkey": "shift+enter"},
        },
    },
    "ui": {
        "theme": "system",
        "show_gesture_hud": True,
        "beep_feedback": True,
    },
}


def get_project_root() -> Path:
    """兼容源码运行与 PyInstaller 打包后的项目根目录定位。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[3]


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = copy.deepcopy(v)
    return result


def resolve_voice_binding(config: dict[str, Any]) -> tuple[str, str, str]:
    """解析当前激活的语音输入法引擎绑定，返回 `(engine, hotkey, style)`。

    规则：
    - 若 `voice.engine` 命中 `engine_profiles` 且外部未显式覆盖为自定义热键，
      优先按当前激活 engine 对应的 profile 同步返回 `(engine, hotkey, style)`。
    - 若调用方显式覆写了 `ime_trigger_hotkey`（非其他内置引擎默认键）或 `ime_hotkey_style`，
      保持向后兼容，优先尊重显式覆盖值。
    """
    default_voice = DEFAULT_CONFIG["voice"]
    voice = config.get("voice") if isinstance(config, dict) else None
    if not isinstance(voice, dict):
        voice = {}

    default_profiles = default_voice["engine_profiles"]
    raw_profiles = voice.get("engine_profiles")
    profiles = (
        _deep_merge(default_profiles, raw_profiles)
        if isinstance(raw_profiles, dict)
        else copy.deepcopy(default_profiles)
    )

    default_engine = str(default_voice["engine"]).strip().lower()
    default_hotkey = str(default_voice["ime_trigger_hotkey"]).strip()
    default_style = str(default_voice["ime_hotkey_style"]).strip().lower()

    engine = str(voice.get("engine") or default_engine).strip().lower()
    profile = profiles.get(engine) if isinstance(profiles, dict) else None

    has_raw_hotkey = "ime_trigger_hotkey" in voice and isinstance(voice.get("ime_trigger_hotkey"), str)
    raw_hotkey_str = voice["ime_trigger_hotkey"].strip() if has_raw_hotkey else ""
    raw_style_str = (
        str(voice.get("ime_hotkey_style", "")).strip().lower()
        if isinstance(voice.get("ime_hotkey_style"), str)
        else ""
    )

    if isinstance(profile, dict):
        prof_hotkey = str(profile.get("hotkey") or default_hotkey).strip()
        prof_style = str(profile.get("style") or default_style).strip().lower()
        if prof_style not in ("hold", "tap"):
            prof_style = default_style

        # 若外部显式清空了 ime_trigger_hotkey（且保持默认引擎），保留空串以允许禁用热键
        if has_raw_hotkey and raw_hotkey_str == "" and engine == default_engine:
            style = raw_style_str if raw_style_str in ("hold", "tap") else prof_style
            return engine, "", style

        known_other_hotkeys = {
            str(p.get("hotkey", "")).strip().lower()
            for k, p in profiles.items()
            if k != engine and isinstance(p, dict) and str(p.get("hotkey", "")).strip()
        }

        if (
            raw_hotkey_str
            and raw_hotkey_str.lower() != prof_hotkey.lower()
            and raw_hotkey_str.lower() not in known_other_hotkeys
        ):
            hotkey = raw_hotkey_str
            hotkey_overridden = True
        else:
            hotkey = prof_hotkey
            hotkey_overridden = False

        stale_from_other = bool(raw_hotkey_str) and (
            raw_hotkey_str.lower() in known_other_hotkeys
            and raw_hotkey_str.lower() != prof_hotkey.lower()
        )
        if raw_style_str in ("hold", "tap") and raw_style_str != prof_style:
            if not stale_from_other and (
                hotkey_overridden
                or raw_hotkey_str.lower() == prof_hotkey.lower()
                or not raw_hotkey_str
            ):
                style = raw_style_str
            else:
                style = prof_style
        else:
            style = prof_style

        return engine, hotkey, style

    # 未知或已废弃引擎：自动归一化回退至 wetype，若显式指定了 ime_trigger_hotkey 则予以保留
    wetype_prof = profiles.get("wetype") if isinstance(profiles, dict) else None
    fallback_hotkey = (
        str(wetype_prof.get("hotkey") or default_hotkey).strip()
        if isinstance(wetype_prof, dict)
        else default_hotkey
    )
    hotkey = raw_hotkey_str if has_raw_hotkey else fallback_hotkey
    style = raw_style_str if raw_style_str in ("hold", "tap") else default_style
    return "wetype", hotkey, style


def apply_voice_engine(
    config: dict[str, Any],
    engine: str,
    *,
    custom_hotkey: str | None = None,
    custom_style: str | None = None,
) -> dict[str, Any]:
    """切换当前语音输入法引擎，并同步更新 `ime_trigger_hotkey`、`ime_stop_hotkey`、`ime_hotkey_style`。"""
    if not isinstance(config, dict):
        raise TypeError("config 必须为字典")

    default_voice = copy.deepcopy(DEFAULT_CONFIG["voice"])
    voice = config.get("voice")
    if not isinstance(voice, dict):
        voice = default_voice
        config["voice"] = voice
    else:
        for key, val in default_voice.items():
            if key not in voice:
                voice[key] = copy.deepcopy(val)

    profiles = voice.get("engine_profiles")
    if not isinstance(profiles, dict):
        profiles = copy.deepcopy(default_voice["engine_profiles"])
    else:
        profiles = _deep_merge(default_voice["engine_profiles"], profiles)
    voice["engine_profiles"] = profiles

    engine_key = str(engine or "").strip().lower()
    if engine_key not in profiles or not isinstance(profiles[engine_key], dict):
        raise ValueError(f"不支持的语音输入法引擎: {engine!r}")

    profile = profiles[engine_key]
    hotkey = (
        custom_hotkey.strip()
        if isinstance(custom_hotkey, str) and custom_hotkey.strip()
        else str(profile.get("hotkey") or default_voice["ime_trigger_hotkey"]).strip()
    )
    raw_style = (
        custom_style.strip().lower()
        if isinstance(custom_style, str) and custom_style.strip()
        else str(profile.get("style") or default_voice["ime_hotkey_style"]).strip().lower()
    )
    style = raw_style if raw_style in ("hold", "tap") else "hold"

    if isinstance(custom_hotkey, str) and custom_hotkey.strip():
        profile["hotkey"] = hotkey
    if isinstance(custom_style, str) and raw_style in ("hold", "tap"):
        profile["style"] = style

    voice["engine"] = engine_key
    voice["ime_trigger_hotkey"] = hotkey
    voice["ime_stop_hotkey"] = hotkey
    voice["ime_hotkey_style"] = style
    return config


def get_config_path(path: Path | str | None = None) -> Path:
    if path is not None:
        return Path(path)
    return get_project_root() / "config.json"


def load_config(path: Path | str | None = None) -> dict[str, Any]:
    """加载 config.json，缺失字段自动用 DEFAULT_CONFIG 补全。"""
    cfg_path = get_config_path(path)
    if not cfg_path.exists():
        default_file = get_project_root() / "config.default.json"
        if default_file.exists():
            try:
                raw_default = json.loads(default_file.read_text(encoding="utf-8"))
                return _deep_merge(DEFAULT_CONFIG, raw_default)
            except Exception:
                return copy.deepcopy(DEFAULT_CONFIG)
        return copy.deepcopy(DEFAULT_CONFIG)

    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return copy.deepcopy(DEFAULT_CONFIG)
        return _deep_merge(DEFAULT_CONFIG, raw)
    except Exception:
        return copy.deepcopy(DEFAULT_CONFIG)


def save_config(config: dict[str, Any], path: Path | str | None = None) -> Path:
    """原子化写入 config.json，防止写到一半损坏配置。"""
    cfg_path = get_config_path(path)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    merged = _deep_merge(DEFAULT_CONFIG, config)
    if isinstance(merged.get("voice"), dict) and isinstance(merged["voice"].get("engine_profiles"), dict):
        orig_engine = str(merged["voice"].get("engine") or "wetype").strip().lower()
        wt_prof = merged["voice"]["engine_profiles"].get("wetype")
        clean_wt = (
            wt_prof
            if isinstance(wt_prof, dict)
            else copy.deepcopy(DEFAULT_CONFIG["voice"]["engine_profiles"]["wetype"])
        )
        merged["voice"]["engine_profiles"] = {"wetype": clean_wt}
        merged["voice"]["engine"] = "wetype"
        if orig_engine != "wetype":
            hk = str(clean_wt.get("hotkey") or "lctrl+lwin").strip()
            st = str(clean_wt.get("style") or "hold").strip().lower()
            merged["voice"]["ime_trigger_hotkey"] = hk
            merged["voice"]["ime_stop_hotkey"] = hk
            merged["voice"]["ime_hotkey_style"] = st if st in ("hold", "tap") else "hold"
    tmp_path = cfg_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(cfg_path)
    return cfg_path
