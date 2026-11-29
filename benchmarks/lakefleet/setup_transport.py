"""Replay actual Lake setup files over one persistent pair of Slurm worker sockets."""
import argparse
import hashlib
import json
from multiprocessing.connection import Listener
import os
from pathlib import Path
import re
import runpy
import secrets
import socket
import subprocess
import time
import zlib

FLEET = runpy.run_path(str(Path(__file__).resolve().parents[2] / "lean/lakefleet/fleet.py"))
CHUNK = FLEET["CHUNK"]


def send_json(peer, data):
    peer.send_bytes(json.dumps(data).encode())


def receive(peer, count, mode):
    digest = hashlib.sha256()
    size = 0
    for _ in range(count):
        frames = []
        for frame in iter(lambda: peer.recv_bytes(CHUNK), b""):
            frames.append(frame)
            size += len(frame)
        payload = b"".join(frames)
        if mode == "zlib-1":
            payload = zlib.decompress(payload)
        digest.update(hashlib.sha256(payload).digest())
    return size, digest.hexdigest()


def receiver(root):
    endpoint = FLEET["wait_for_endpoint"](root)
    with FLEET["connect_worker"](endpoint) as peer:
        send_json(peer, socket.gethostname())
        while command := json.loads(peer.recv_bytes()):
            count, mode = command
            start = time.process_time()
            size, digest = receive(peer, count, mode)
            send_json(peer, [size, digest, time.process_time() - start])


def sender(peer, payloads, mode, expected):
    send_json(peer, [len(payloads), mode])
    start, cpu = time.monotonic(), time.process_time()
    for data in payloads:
        payload = zlib.compress(data, 1) if mode == "zlib-1" else data
        for pos in range(0, len(payload), CHUNK):
            peer.send_bytes(payload[pos : pos + CHUNK])
        peer.send_bytes(b"")
    size, digest, remote_cpu = json.loads(peer.recv_bytes())
    wall = time.monotonic() - start
    if digest != expected:
        raise ValueError("worker received different setup bytes")
    return {
        "mode": mode,
        "wall_seconds": wall,
        "wire_payload_bytes": size,
        "sender_cpu_seconds": time.process_time() - cpu,
        "receiver_cpu_seconds": remote_cpu,
    }


def main(args):
    if os.environ.get("SLURM_NTASKS") != "2" or os.environ.get("SLURM_STEP_NUM_NODES") != "2":
        raise ValueError("launch this study with srun --nodes=2 --ntasks=2 --ntasks-per-node=1")
    root = args.output.resolve()
    if os.environ["SLURM_PROCID"] == "1":
        receiver(root)
        return
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    workspace = args.project.resolve()
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=workspace, text=True).strip()
    modules = json.loads(args.selection.read_bytes())
    if (
        not modules
        or len(set(modules)) != len(modules)
        or any(not re.fullmatch(r"[\w']+(?:\.[\w']+)*", name) for name in modules)
    ):
        raise ValueError("expected a unique list of module names")
    files, payloads = {}, []
    digest = hashlib.sha256()
    for name in modules:
        path = workspace / ".lake/build/ir" / Path(*name.split(".")).with_suffix(".setup.json")
        data = path.read_bytes()
        if json.loads(data).get("name") != name:
            raise ValueError(f"unexpected setup for {name}")
        payloads.append(data)
        value = hashlib.sha256(data).digest()
        files[name] = value.hex()
        digest.update(value)
    host, key = socket.gethostname(), secrets.token_bytes(32)
    with Listener((host, 0), family="AF_INET", authkey=key) as listener:
        temp = root / "endpoint.tmp"
        temp.write_text(json.dumps([listener.address, "AF_INET", key.hex()]))
        temp.replace(root / "endpoint")
        try:
            with listener.accept() as peer:
                other = json.loads(peer.recv_bytes())
                if other == host:
                    raise ValueError("expected two distinct hosts")
                runs = []
                for pair in range(4):
                    modes = ("raw", "zlib-1") if pair % 2 == 0 else ("zlib-1", "raw")
                    for mode in modes:
                        result = sender(peer, payloads, mode, digest.hexdigest())
                        runs.append(dict(result, pair=pair + 1))
                send_json(peer, None)
        finally:
            (root / "endpoint").unlink()
    results = {
        "scope": "one in-memory setup stream, receiver verifies bytes, filesystem and compilation excluded",
        "revision": revision,
        "toolchain": (workspace / "lean-toolchain").read_text().strip(),
        "job": os.environ["SLURM_JOB_ID"],
        "step": os.environ["SLURM_STEP_ID"],
        "hosts": [host, other],
        "bytes": sum(map(len, payloads)),
        "chunk_bytes": CHUNK,
        "files": files,
        "runs": runs,
    }
    (root / "results.json").write_text(json.dumps(results, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("project", "selection", "output"):
        parser.add_argument(arg, type=Path)
    main(parser.parse_args())
