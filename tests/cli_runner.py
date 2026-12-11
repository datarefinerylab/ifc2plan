"""
Run the CLI the way a user does: by path, from its own directory.

One copy for every test that shells out, so platform fixes land once. The run
log carries non-ASCII symbols (emoji, arrows); on Windows a pipe defaults to the
console code page, which can neither encode them in the child nor decode them in
the parent, so both ends are pinned to UTF-8.
"""

import os
import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "ifc2plan"


def run_cli(*args):
    return subprocess.run(
        [sys.executable, "extract_floor_plans.py", *map(str, args)],
        cwd=str(SRC), capture_output=True, text=True, encoding="utf-8",
        env=dict(os.environ, PYTHONIOENCODING="utf-8"))
