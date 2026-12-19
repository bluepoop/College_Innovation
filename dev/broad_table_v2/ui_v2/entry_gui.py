"""PyInstaller 打包入口：双击（无参数）时直接打开工作台窗口。

带参数调用时（如 ``--port 8765``）等价于直接运行 ``server.py``。
windowed 模式没有控制台，启动异常会写入数据目录下的 ``startup_error.log``。
"""

from __future__ import annotations

import os
import sys
import tempfile
import traceback
from pathlib import Path


def _startup_log_path() -> Path:
    explicit = os.environ.get("BROADTABLE_UI_DATA_DIR")
    if explicit:
        base = Path(explicit).expanduser()
    else:
        base = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "BroadTableV2"
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError:
        base = Path(tempfile.gettempdir())
    return base / "startup_error.log"


if __name__ == "__main__":
    try:
        if __package__ in (None, ""):
            sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from ui_v2.server import main

        if len(sys.argv) == 1:
            sys.argv[1:] = ["--port", "0", "--open-app", "--quiet", "--auto-exit-sec", "45"]
        raise SystemExit(main())
    except SystemExit:
        raise
    except BaseException:
        try:
            log_path = _startup_log_path()
            log_path.write_text(traceback.format_exc(), encoding="utf-8")
        except Exception:
            pass
        raise SystemExit(1)
