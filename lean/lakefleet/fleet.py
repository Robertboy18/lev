#!/usr/bin/env python3
"""Persistent Slurm compiler workers. One Lake process owns the build graph."""
from contextlib import ExitStack
import hashlib
import json
from multiprocessing.connection import Client, Listener
import os
from pathlib import Path
import queue
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time

SESSION = Path(__file__).resolve().parent
CHUNK = 65536


def file_version(path):
    st = os.stat(path)
    return (st.st_ino, st.st_size, st.st_mtime_ns)


def input_versions(tool, args, setup):
    paths = set()
    def collect(value):
        if isinstance(value, str):
            paths.add(value)
        elif isinstance(value, list):
            for part in value:
                collect(part)
    for arts in setup.get("importArts", {}).values():
        collect(arts)
    if tool == "leanir":
        # leanir loads its own just-elaborated module via LEAN_PATH. Lake's
        # importArts lists its imports, but omits the target module itself.
        olean = Path(args[1]).with_suffix(".olean")
        for suffix in ("", ".server", ".private"):
            path = str(olean) + suffix
            if os.path.isfile(path):
                paths.add(path)
    return {path: file_version(path) for path in paths}


def wait_for_inputs(versions, cwd):
    # Close-to-open consistency alone does not invalidate an earlier failed
    # lookup on all NFS clients. Wait for the coordinator's exact versions.
    remaining = list(versions)
    deadline = time.monotonic() + 90
    delay = 0.05
    while remaining:
        stale = []
        for path in remaining:
            try:
                if file_version(os.path.join(cwd, path)) == tuple(versions[path]):
                    continue
            except FileNotFoundError:
                pass
            stale.append(path)
        if not stale:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError(f"{socket.gethostname()} cannot see current build input {stale[0]}")
        # Ask Linux to refresh directory attributes, including ancestors that
        # the client may have cached before the build directories existed.
        parents = {p for path in stale for p in Path(os.path.join(cwd, path)).parents}
        ordered = sorted(parents, key=lambda p: len(p.parts))
        for offset in range(0, len(ordered), 64):
            subprocess.run(["stat", "--cached=never", "--", *ordered[offset:offset + 64]],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(delay)
        delay = min(delay * 2, 1)
        remaining = stale


def fingerprint(value):
    return hashlib.sha256(os.fsencode(value)).hexdigest()


def submit(tool, args):
    # Preserve Slurm's node-local environment. Only Lake's per-action changes
    # are forwarded. The baseline holds hashes, never environment values.
    local = Path(os.environ["LEV_FLEET_LOCAL"])
    baseline = json.loads((local / "environment").read_bytes())
    changes = {k: v for k, v in os.environ.items() if baseline.get(k) != fingerprint(v)}
    removed = list(baseline.keys() - os.environ.keys())
    # Lake probes final filenames before spawning the compiler. On NFS that
    # negative lookup can outlive a remote write. Publish by coordinator-side
    # rename before returning success to Lake. Stage on each destination mount.
    if tool == "leanir":
        outputs = [1, 2]
    else:
        outputs = [i + 1 for i, arg in enumerate(args[:-1]) if arg in ("-o", "-i", "-c", "-b")]
    setup = setup_index(tool, args)
    versions = {}
    if setup is not None:
        with open(args[setup], "rb") as source:
            versions = input_versions(tool, args, json.load(source))
    with ExitStack() as cleanup:
        stages = {}
        for i in outputs:
            dest = Path(args[i]).absolute()
            if dest.parent not in stages:
                # A killed compiler proxy cannot run its Python cleanup.
                # Keep same-mount staging inside the step owner's session.
                parent = SESSION if dest.parent.stat().st_dev == SESSION.stat().st_dev else dest.parent
                tmp = cleanup.enter_context(tempfile.TemporaryDirectory(prefix=".fleet-", dir=parent))
                stages[dest.parent] = Path(tmp)
            args[i] = str(stages[dest.parent] / dest.name)
        request = json.dumps([tool, args, os.getcwd(), changes, removed,
                              [str(stage) for stage in stages.values()], versions]).encode()
        client = cleanup.enter_context(Client(str(local / "submit"), family="AF_UNIX"))
        client.send_bytes(request)
        # The coordinator just wrote this file. A remote NFS client can
        # retain a negative lookup for the file or its parent directory.
        if setup is not None:
            with open(args[setup], "rb") as source:
                for chunk in iter(lambda: source.read(CHUNK), b""):
                    client.send_bytes(chunk)
        client.send_bytes(b"")
        while True:
            frame = client.recv_bytes(CHUNK + 1)
            if frame.startswith(b"x"):
                return int(frame[1:])
            if frame.startswith(b"p"):
                index, name = json.loads(frame[1:])
                if not name or Path(name).name != name or name in (".", ".."):
                    raise ValueError("invalid compiler output name")
                dest, stage = list(stages.items())[index]
                os.replace(stage / name, dest / name)
            else:
                stream = sys.stdout.buffer if frame.startswith(b"o") else sys.stderr.buffer
                stream.write(frame[1:])


def setup_index(tool, args):
    if tool == "leanir":
        return 0
    if "--setup" in args:
        return len(args) - args[::-1].index("--setup")
    return None


def compile_action(peer, toolchain, threads, node, request):
    tool, args, cwd, changes, removed, stages, versions = json.loads(request)
    if tool not in ("lean", "leanir"):
        raise ValueError("unknown Lake compiler " + tool)
    env = os.environ.copy()
    env.update(changes)
    for name in removed:
        env.pop(name, None)
    env["LEAN_NUM_THREADS"] = str(threads)
    if os.environ["LEV_FLEET_TRACE"] == "1":
        print("lakefleet [{}] {} {}".format(node, tool, json.dumps(args)), file=sys.stderr, flush=True)
    # Preserve Lake's two byte streams, with bounded memory for large diagnostics.
    with tempfile.TemporaryDirectory() as scratch, tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        setup = Path(scratch) / "setup.json"
        with setup.open("wb") as destination:
            for chunk in iter(lambda: peer.recv_bytes(CHUNK), b""):
                destination.write(chunk)
        index = setup_index(tool, args)
        if index is not None:
            args[index] = str(setup)
        wait_for_inputs(versions, cwd)
        timeout = int(os.environ["LEV_FLEET_TIMEOUT"]) or None
        try:
            code = subprocess.run([str(toolchain / "bin" / tool), *args], cwd=cwd, env=env,
                                  stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                  timeout=timeout).returncode
        except subprocess.TimeoutExpired:
            err.write(f"Lakefleet: {tool} on {node} exceeded {timeout}s\n".encode())
            code = 124
        for prefix, stream in [(b"o", out), (b"e", err)]:
            stream.seek(0)
            for chunk in iter(lambda: stream.read(CHUNK), b""):
                peer.send_bytes(prefix + chunk)
    if code == 0:
        for i, stage in enumerate(stages):
            for name in os.listdir(stage):
                peer.send_bytes(b"p" + json.dumps([i, name]).encode())
    peer.send_bytes(b"x" + str(code if code >= 0 else 128 - code).encode())


def connect_worker(endpoint):
    address, family, key = endpoint
    if family == "AF_INET":
        address = tuple(address)
    return Client(address, family=family, authkey=bytes.fromhex(key))


def worker(endpoint, toolchain, threads):
    node = socket.gethostname()
    count = 0
    with connect_worker(endpoint) as peer:
        while True:
            request = peer.recv_bytes()
            if not request:
                return count
            compile_action(peer, toolchain, threads, node, request)
            count += 1


def route(peer, pending):
    with peer:
        while True:
            client = pending.get()
            if client is None:
                peer.send_bytes(b"")
                return
            with client:
                peer.send_bytes(client.recv_bytes())
                for chunk in iter(lambda: client.recv_bytes(CHUNK), b""):
                    peer.send_bytes(chunk)
                peer.send_bytes(b"")
                while True:
                    frame = peer.recv_bytes(CHUNK + 1)
                    client.send_bytes(frame)
                    if frame.startswith(b"x"):
                        break


def start_thread(function, *args):
    # A failed lane invalidates the whole build. Exiting the rank lets Slurm
    # kill the rest of the step, including blocked compiler proxies, immediately.
    def checked():
        try:
            function(*args)
        except Exception:
            import traceback
            traceback.print_exc()
            os._exit(1)
    thread = threading.Thread(target=checked, daemon=True)
    thread.start()
    return thread


def serve(local, toolchain, jobs, threads, nodes, lake_args, start_lanes):
    total = jobs * nodes
    family = "AF_UNIX" if nodes == 1 else "AF_INET"
    address = str(local / "workers") if nodes == 1 else ("0.0.0.0", 0)
    key = secrets.token_bytes(32)
    pending = queue.Queue()
    routers = []
    ready = threading.Event()
    with Listener(address, family=family, backlog=total, authkey=key) as workers:
        advertised = workers.address if nodes == 1 else [socket.gethostname(), workers.address[1]]
        endpoint = [advertised, family, key.hex()]
        (SESSION / "endpoint.tmp").write_text(json.dumps(endpoint))
        (SESSION / "endpoint.tmp").replace(SESSION / "endpoint")
        start_lanes(endpoint)

        def accept_workers():
            for _ in range(total):
                routers.append(start_thread(route, workers.accept(), pending))
            ready.set()

        start_thread(accept_workers)
        if not ready.wait(timeout=120):
            raise RuntimeError("workers could not reach the coordinator within 120 seconds")
    stopping = threading.Event()
    with Listener(str(local / "submit"), family="AF_UNIX", backlog=total) as submissions:
        def accept_actions():
            while not stopping.is_set():
                try:
                    pending.put(submissions.accept())
                except OSError:
                    if not stopping.is_set():
                        raise
        start_thread(accept_actions)
        env = dict(os.environ, LEV_FLEET_LOCAL=str(local), LEV_FLEET_SESSION=str(SESSION),
                   LEAN_NUM_THREADS=str(total))
        (local / "environment").write_text(json.dumps({k: fingerprint(v) for k, v in env.items()}))
        (SESSION / "started").touch()
        code = subprocess.call([str(toolchain / "bin/lean"),
                                "--load-dynlib=" + str(toolchain / "lib/lean/libLake_shared.so"),
                                "--run", str(SESSION / "Build.lean"), *lake_args], env=env)
        if code >= 0:
            (SESSION / "finished").touch()
        for _ in routers:
            pending.put(None)
        for thread in routers:
            thread.join()
        stopping.set()
    return code


def rank(toolchain, jobs, threads, lake_args):
    nodes = int(os.environ["SLURM_NTASKS"])
    lanes = []
    counts = []

    def start_lanes(endpoint):
        def run_lane():
            counts.append(worker(endpoint, toolchain, threads))
        for _ in range(jobs):
            lanes.append(start_thread(run_lane))

    for tool in ("lean", "leanir"):
        if not os.access(toolchain / "bin" / tool, os.X_OK):
            raise RuntimeError("{} cannot execute {}/bin/{}".format(socket.gethostname(), toolchain, tool))
    if int(os.environ["SLURM_PROCID"]) == 0:
        # Unix socket paths must fit in sockaddr_un, irrespective of checkout depth.
        with tempfile.TemporaryDirectory(prefix="lev-fleet-", dir="/tmp") as tmp:
            code = serve(Path(tmp), toolchain, jobs, threads, nodes, lake_args, start_lanes)
    else:
        deadline = time.monotonic() + 120
        while True:
            try:
                endpoint = json.loads((SESSION / "endpoint").read_bytes())
                break
            except FileNotFoundError:
                if time.monotonic() >= deadline:
                    raise RuntimeError("coordinator session is not visible from " + socket.gethostname())
                time.sleep(0.1)
        start_lanes(endpoint)
        code = 0
    for lane in lanes:
        lane.join()
    if os.environ["LEV_FLEET_QUIET"] != "1":
        print("lakefleet [{}] {} compiler actions".format(socket.gethostname(), sum(counts)),
              file=sys.stderr, flush=True)
    return code


if __name__ == "__main__":
    name = Path(sys.argv[0]).name
    if name in ("lean", "leanir"):
        sys.exit(submit(name, sys.argv[1:]))
    sys.exit(rank(Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3]), sys.argv[4:]))
