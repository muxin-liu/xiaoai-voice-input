"""声鼠 VoxMouse 根目录快捷启动入口（请使用 py -3.13 run_voxmouse.py 运行）。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from mouse_voice.main import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
