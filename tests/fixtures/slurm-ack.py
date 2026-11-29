#!/usr/bin/env python3
"""Drop one acknowledgment after all real coordinator renames in this test session."""
import os
from pathlib import Path
import sys

args = sys.argv[1:]
script = Path(args[args.index("-I") + 1])
if script.name != "fleet.py" or not script.parent.name.startswith("lev-lakefleet-"):
    raise ValueError("expected a private LakeFleet test session")
source = script.read_text()
needle = '                    client.send_bytes(b"published")'
assert source.count(needle) == 1
injection = """
                    if module == "Fleet.Leaf0":
                        marker = Path(os.environ["LEV_TEST_ACK_MARKER"])
                        marker.touch(exist_ok=False)
                        os._exit(1)
"""
script.write_text(source.replace(needle, injection + needle))
real = os.environ["LEV_TEST_ACK_SRUN"]
os.execv(real, [real, *args])
