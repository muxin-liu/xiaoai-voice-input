"""WebApi 扩展方法（页面细节增强用）。

本文件不改动 m2_app.py；这些方法由主窗口合并进 WebApi：
    from webapi_ext import WebApiExtMixin
    class WebApi(WebApiExtMixin):
        ...

混入类只依赖 WebApi 已有字段：self.app / self.cfg，
以及主模块的 save_config(cfg)（通过 _persist_config 延迟解析）。
"""


def _persist_config(cfg):
    """复用主窗口的 save_config；`python tools/m2_app.py` 直接运行时它在 __main__ 里。"""
    import sys

    main = sys.modules.get("__main__")
    fn = getattr(main, "save_config", None)
    if callable(fn):
        return bool(fn(cfg))
    try:
        from m2_app import save_config
        return bool(save_config(cfg))
    except Exception:
        return False


class WebApiExtMixin:
    """页面细节增强所需的后端方法（待主窗口集成）。"""

    # 手势参数合法区间（与前端滑条的 min/max 保持一致）
    GESTURE_PARAM_RANGES = {
        "timeout_ms": (800, 3000),
        "threshold_px": (20, 100),
    }

    def set_gesture_param(self, key, value):
        """调整手势参数（时间窗/阈值），改动即保存。

        待主窗口集成：仅支持 timeout_ms（800–3000）与 threshold_px（20–100）；
        写入 config.json 并热更新手势引擎持有的配置副本，无需重启。
        """
        rng = self.GESTURE_PARAM_RANGES.get(key)
        if rng is None:
            return {"ok": False, "error": f"未知手势参数：{key}"}
        try:
            value = int(round(float(value)))
        except (TypeError, ValueError):
            return {"ok": False, "error": "参数必须是数字"}
        if not rng[0] <= value <= rng[1]:
            return {"ok": False,
                    "error": f"{key} 需在 {rng[0]}–{rng[1]} 之间"}

        gcfg = self.cfg.setdefault("gesture", {})
        gcfg[key] = value
        engine = getattr(self.app, "gesture", None)
        if engine is not None:
            engine.cfg[key] = value      # 引擎持独立副本，需同步热更新
        if not _persist_config(self.cfg):
            return {"ok": False, "error": "保存 config.json 失败"}
        return {"ok": True, "value": value}

    def get_recording_stats(self):
        """最近一次录音统计（帧数/峰值），供连接页展示。

        待主窗口集成：优先读取 app.last_recording（建议每次停止录音时写入
        {"frames": n, "peak": p}）；未提供时回退到 Player 上一轮累计值。
        """
        stats = getattr(self.app, "last_recording", None)
        if isinstance(stats, dict):
            return {"frames": stats.get("frames"), "peak": stats.get("peak")}

        player = getattr(self.app, "player", None)
        if player is not None:
            frames = getattr(player, "frames_in", 0)
            peak = getattr(player, "peak", None)
            if frames or peak:
                return {"frames": frames, "peak": peak}

        return {"frames": None, "peak": None}
