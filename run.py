#!/usr/bin/env python3
"""FieldLab one-click launcher (equivalent to: python -m fieldlab ...)."""
import sys
from fieldlab.cli import main

if __name__ == "__main__":
    if len(sys.argv) == 1:
        sys.argv.extend(["run", "--source", "watch"])
    raise SystemExit(main())
