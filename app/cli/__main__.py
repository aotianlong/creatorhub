"""支持 `python -m app.cli` 直接运行。"""
from __future__ import annotations

from .main import main

if __name__ == "__main__":
    raise SystemExit(main())
