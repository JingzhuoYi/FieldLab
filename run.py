#!/usr/bin/env python3
"""FieldLab one-click launcher.

- If gphoto2 is installed: defaults to `run --source gphoto2` (USB camera + web UI + local batch import).
- Otherwise: falls back to `run --source watch` (folder watcher + web UI + local batch import).
"""
import shutil
import sys

from fieldlab.cli import main

if __name__ == "__main__":
    if not any(a in ("run", "process", "simulate") for a in sys.argv[1:]):
        # `python run.py` or `python run.py --lan` → start the web console
        default_source = "gphoto2" if shutil.which("gphoto2") else "watch"
        sys.argv.extend(["run", "--source", default_source])
    raise SystemExit(main())
