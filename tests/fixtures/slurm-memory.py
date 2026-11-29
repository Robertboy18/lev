"""Fault fixture. Run only as a child of a compiler in a small, dedicated Slurm cgroup."""
import os
from pathlib import Path
import sys

if not os.environ.get("SLURM_JOB_ID"):
    sys.exit("the memory fault fixture requires Slurm")
entry = next((line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines()
              if line.startswith("0::")), None)
if not entry or "job_" + os.environ["SLURM_JOB_ID"] not in Path(entry).parts:
    sys.exit("unable to verify this process belongs to its Slurm job cgroup")
group = Path("/sys/fs/cgroup") / entry.lstrip("/")
limits = []
for parent in (group, *group.parents):
    file = parent / "memory.max"
    if file.is_file():
        bound = file.read_text().strip()
        if bound.isdecimal():
            limits.append(int(bound))
if not limits or min(limits) > 1536 * 1024 ** 2:
    sys.exit("use an enforced, dedicated memory allocation of at most 1536 MiB")
# Touch pages explicitly. The extra demand is bounded by the verified job limit.
pages = []
for _ in range(min(limits) // (4 * 1024 ** 2) + 2):
    pages.append(bytearray(b"x" * (4 * 1024 ** 2)))
sys.exit("memory limit did not interrupt the worker")
