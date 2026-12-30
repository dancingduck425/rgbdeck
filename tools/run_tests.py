#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Run every tests/unit*.py side by side. No hardware is touched.

    python3 tools/run_tests.py            all of them
    python3 tools/run_tests.py govee app  only the files whose name contains one of these words

Each file runs in a process and a settings folder of its own. The ones that open the program's control channel
(one per user, not per folder) take turns.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIMIT = 45  # seconds for one file (the slowest takes about 15); a hanging one says where it hangs
BOOT = (
    "import faulthandler, runpy, sys; faulthandler.dump_traceback_later(%d, exit=True); "
    "sys.argv = sys.argv[1:]; sys.path[0] = 'tests'; runpy.run_path(sys.argv[0], run_name='__main__')" % (LIMIT - 5)
)
_control_channel = threading.Lock()


def run(path: Path):
    text = path.read_text(encoding="utf-8")
    own = "from fakes import" in text  # that one gives them a control channel of their own
    shared = not own and ("control_listen" in text or "send_control" in text or "MainWindow" in text)
    with tempfile.TemporaryDirectory(prefix="rgbdeck-test-") as home:
        env = dict(os.environ, XDG_CONFIG_HOME=home, APPDATA=home, PYTHONPATH=str(ROOT), PYTHONFAULTHANDLER="1")
        env.setdefault("QT_QPA_PLATFORM", "offscreen")
        env.update(TMPDIR=home, TEMP=home, TMP=home)  # what a test leaves behind goes with the folder
        if shared:
            _control_channel.acquire()
        start = time.monotonic()
        try:
            p = subprocess.run(
                [sys.executable, "-c", BOOT, str(path)],
                cwd=ROOT,
                env=env,
                timeout=LIMIT,
                capture_output=True,
                text=True,
                errors="replace",
            )
            code, out = p.returncode, p.stdout + p.stderr
        except subprocess.TimeoutExpired as e:
            code = "timeout"
            out = "".join(x.decode(errors="replace") if isinstance(x, bytes) else x or "" for x in (e.stdout, e.stderr))
        finally:
            if shared:
                _control_channel.release()
    return path.name, code, time.monotonic() - start, out


def main() -> int:
    words = sys.argv[1:]
    files = [p for p in sorted((ROOT / "tests").glob("unit*.py")) if not words or any(w in p.name for w in words)]
    began, failed = time.monotonic(), []
    with ThreadPoolExecutor(max_workers=max(2, min(8, (os.cpu_count() or 2) // 2))) as pool:
        for name, code, took, out in pool.map(run, files):
            print(f"{'ok  ' if code == 0 else 'FAIL'} {took:6.1f}s  {name}", flush=True)
            if code != 0:
                failed.append(name)
                print("\n".join("      " + line for line in out.splitlines()[-40:]), flush=True)
    print(f"{len(files) - len(failed)}/{len(files)} files passed in {time.monotonic() - began:.1f}s")
    return 1 if failed or not files else 0


if __name__ == "__main__":
    sys.exit(main())
