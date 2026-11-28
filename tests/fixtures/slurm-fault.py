#!/usr/bin/env python3
"""Test-only srun shim. Terminate one owned worker after Lake commits a trace."""
import os
from pathlib import Path
import subprocess
import sys
import time

if sys.argv[1] != "supervise":
    # Slurm still launches all ranks. Only the test executable is interposed.
    argv = sys.argv[1:]
    index = argv.index("python3")
    program = os.environ["LEV_TEST_SRUN"]
    os.execv(program, [program, *argv[:index], sys.executable, str(Path(__file__).resolve()),
                       "supervise", *argv[index:]])

cmd = sys.argv[2:]
receipt = Path(os.environ["LEV_TEST_FAULT_RECEIPT"])
if os.environ["SLURM_PROCID"] != "1" or receipt.exists():
    os.execvp(cmd[0], cmd)

child = subprocess.Popen(cmd)
while child.poll() is None:
    trace = next(Path(".lake/build/lib/lean/Fleet").glob("Leaf*.trace"), None)
    if trace is not None:
        receipt.write_text(str(trace) + "\n" + str(trace.stat().st_mtime_ns))
        child.kill()
        break
    time.sleep(0.03)
sys.exit(1 if child.wait() else 0)
