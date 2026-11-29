"""Measure whole-file Lean server feedback with fresh and retained one-file sessions.

Run in a Slurm CPU allocation. The fixed project and submitted proof sources are
trusted fixtures. Diagnostics are feedback only; the candidate validator handles
the statement, axiom policy, and kernels separately.
"""
import argparse
import asyncio
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
PIN = (ROOT / "benchmarks/lakefleet/lean-toolchain").read_text().strip()


async def publish(proc, message):
    body = json.dumps({"jsonrpc": "2.0", **message}).encode()
    proc.stdin.write(b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
    await proc.stdin.drain()


async def response(proc, request, uri=None, version=None):
    diagnostics = []
    while True:
        header = await proc.stdout.readuntil(b"\r\n\r\n")
        fields = dict(line.split(b":", 1) for line in header.strip().lower().split(b"\r\n"))
        msg = json.loads(await proc.stdout.readexactly(int(fields[b"content-length"])))
        if msg.get("id") == request and "method" not in msg:
            if "error" in msg:
                raise ValueError(msg["error"])
            return diagnostics
        if msg.get("method") == "textDocument/publishDiagnostics":
            p = msg["params"]
            if uri is not None and p["uri"] == uri and p.get("version") == version:
                if not p.get("isIncremental", False):
                    diagnostics.clear()
                diagnostics.extend(p["diagnostics"])
        elif "method" in msg and "id" in msg:
            await publish(
                proc,
                {"id": msg["id"], "error": {"code": -32601, "message": "unsupported client request"}},
            )


def tree_rss(pid):
    """Sample Linux process-tree RSS, including descendants forked on worker threads."""
    seen, todo, kib = set(), [pid], 0
    while todo:
        child = todo.pop()
        if child in seen:
            continue
        seen.add(child)
        proc = Path("/proc") / str(child)
        try:
            for line in (proc / "status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    kib += int(line.split()[1])
                    break
            for thread in (proc / "task").iterdir():
                try:
                    todo.extend(map(int, (thread / "children").read_text().split()))
                except (FileNotFoundError, ProcessLookupError):
                    pass
        except (FileNotFoundError, ProcessLookupError):
            pass
    return kib


async def measure_rss(proc, limit_mib, stop):
    peak = 0
    while not stop.is_set():
        peak = max(peak, tree_rss(proc.pid))
        if peak > limit_mib * 1024:
            # This process group contains only the study's local language server.
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            raise ValueError("language server exceeded sampled process-tree RSS budget")
        try:
            await asyncio.wait_for(stop.wait(), 0.05)
        except asyncio.TimeoutError:
            pass
    return peak


async def session(project, proposals, env, log, limit_mib):
    uri = (project / "Submitted.lean").as_uri()
    start = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        "lake",
        "serve",
        cwd=project,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=log,
        start_new_session=True,
    )
    stop = asyncio.Event()
    monitor = asyncio.create_task(measure_rss(proc, limit_mib, stop))

    async def rpc(n, method, params, version=None):
        await publish(proc, {"id": n, "method": method, "params": params})
        return await asyncio.wait_for(response(proc, n, uri, version), 90)

    try:
        await rpc(
            0, "initialize", {"processId": os.getpid(), "rootUri": project.as_uri(), "capabilities": {}}
        )
        await publish(proc, {"method": "initialized", "params": {}})
        rows = []
        for v, (name, text, valid) in enumerate(proposals, 1):
            t = time.monotonic()
            doc = {"uri": uri, "version": v}
            if v == 1:
                await publish(
                    proc,
                    {
                        "method": "textDocument/didOpen",
                        "params": {"textDocument": {**doc, "languageId": "lean", "text": text}},
                    },
                )
            else:
                await publish(
                    proc,
                    {
                        "method": "textDocument/didChange",
                        "params": {"textDocument": doc, "contentChanges": [{"text": text}]},
                    },
                )
            diagnostics = await rpc(v, "textDocument/waitForDiagnostics", {"uri": uri, "version": v}, v)
            errors = sorted(
                ((d["range"], d["message"]) for d in diagnostics if d.get("severity") == 1),
                key=lambda entry: json.dumps(entry, sort_keys=True),
            )
            if bool(errors) == valid:
                raise ValueError(f"unexpected feedback for {name} at document version {v}: {errors}")
            rows.append(
                {
                    "proposal": name,
                    "source_sha256": hashlib.sha256(text.encode()).hexdigest(),
                    "version": v,
                    "errors": errors,
                    "feedback_seconds": time.monotonic() - t,
                }
            )
        await publish(proc, {"method": "textDocument/didClose", "params": {"textDocument": {"uri": uri}}})
        await rpc(len(proposals) + 1, "shutdown", None)
        await publish(proc, {"method": "exit", "params": None})
        if await asyncio.wait_for(proc.wait(), 15):
            raise ValueError("Lean server exited unsuccessfully")
        stop.set()
        return {
            "session_seconds": time.monotonic() - start,
            "sampled_tree_peak_rss_kib": await monitor,
            "responses": rows,
        }
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except asyncio.TimeoutError:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()
        stop.set()
        await monitor


async def main(out, limit_mib):
    if limit_mib <= 0 or not Path("/proc/self/status").exists():
        raise ValueError("expected a positive RSS budget on Linux")
    if not os.getenv("SLURM_JOB_ID"):
        raise ValueError("run this study inside a CPU allocation")
    out.mkdir(parents=True, exist_ok=False)
    project = out / "project"
    project.mkdir()
    trace_dir = ROOT / "benchmarks/lakefleet/candidates/itpeval-horn"
    trace = json.loads((trace_dir / "trace.json").read_text())
    sys.path.insert(0, str(ROOT / "scripts"))
    source = runpy.run_path(str(ROOT / "scripts/candidate-lakefleet.py"))["source"]
    valid = source(trace["arrivals"][0])
    bad = valid.replace("exact hornFact3", "exact hpermitted")
    if bad == valid:
        raise ValueError("expected control mutation did not change the proof")
    proposals = [("published", valid, True), ("ill-typed", bad, False), ("repaired", valid, True)]
    shutil.copyfile(trace_dir / "Challenge.lean", project / "Challenge.lean")
    (project / "Submitted.lean").write_text(valid)
    (project / "lean-toolchain").write_text(PIN + "\n")
    (project / "lakefile.toml").write_text(
        'name="feedback"\n[[lean_lib]]\nname="Challenge"\n[[lean_lib]]\nname="Submitted"\n'
    )
    env = dict(os.environ, ELAN_TOOLCHAIN=PIN, LAKE_NO_CACHE="1", LAKE_ARTIFACT_CACHE="0")
    with (out / "build.log").open("wb") as log:
        subprocess.run(
            ["lake", "build", "Challenge"], cwd=project, env=env, stdout=log, stderr=log, check=True
        )
    rows = []
    with (out / "server.log").open("wb") as log:
        # Reverse order for the second pair. Every response must match its own version.
        for mode in ("fresh", "retained", "retained", "fresh"):
            groups = [proposals] if mode == "retained" else [[p] for p in proposals]
            sessions = [await session(project, g, env, log, limit_mib) for g in groups]
            rows.append(
                {
                    "mode": mode,
                    "seconds": sum(s["session_seconds"] for s in sessions),
                    "sessions": sessions,
                }
            )

    def signature(row):
        return [(p["source_sha256"], p["errors"]) for s in row["sessions"] for p in s["responses"]]

    if any(signature(row) != signature(rows[0]) for row in rows[1:]):
        raise ValueError("fresh and retained sessions returned different diagnostics")
    (out / "results.json").write_text(
        json.dumps(
            {
                "toolchain": PIN,
                "slurm_job": env["SLURM_JOB_ID"],
                "sampled_tree_rss_limit_mib": limit_mib,
                "sampling_seconds": 0.05,
                "scope": "sequential trusted whole-file feedback; session start and shutdown included",
                "runs": rows,
            },
            indent=2,
        )
        + "\n"
    )
    print([(r["mode"], round(r["seconds"], 3)) for r in rows], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--memory-mib", type=int, default=2048, help="sampled RSS budget for a server and its workers"
    )
    args = parser.parse_args()
    asyncio.run(main(args.output.resolve(), args.memory_mib))
