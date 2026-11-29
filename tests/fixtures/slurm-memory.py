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
# An allocation with permitted swap can survive pressure above its RAM ceiling.
# Bound the entire experiment, including swapped-out pages, before touching memory.
swap = int(next(l.split()[1] for l in Path("/proc/meminfo").read_text().splitlines()
                if l.startswith("SwapTotal:"))) * 1024
for parent in (group, *group.parents):
    file = parent / "memory.swap.max"
    if file.is_file():
        value = file.read_text().strip()
        if value.isdecimal():
            swap = min(swap, int(value))
chunk = 4 * 1024 ** 2
cap = min(limits)
pages = []
print(f"verified job cgroup RAM={cap} swap={swap}", file=sys.stderr, flush=True)
if swap <= 1024 ** 3:
    for _ in range((cap + swap) // chunk + 3):
        pages.append(os.urandom(chunk))
else:
    # Bound resident demand even when the site enables a large swap pool.
    import ctypes
    import mmap
    import resource
    soft, _ = resource.getrlimit(resource.RLIMIT_MEMLOCK)
    if soft != resource.RLIM_INFINITY and soft < cap + 3 * chunk:
        sys.exit(f"site swap and memory-lock limits preclude this fixture (memlock={soft})")
    lock = ctypes.CDLL(None, use_errno=True).mlock
    lock.argtypes = (ctypes.c_void_p, ctypes.c_size_t)
    for _ in range(cap // chunk + 3):
        page = mmap.mmap(-1, chunk)
        if lock(ctypes.addressof(ctypes.c_char.from_buffer(page)), chunk):
            sys.exit(f"site refused memory lock, errno={ctypes.get_errno()}")
        pages.append(page)
sys.exit("memory limit did not interrupt the worker")
