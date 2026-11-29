#!/usr/bin/env python3
"""Select chronological first-parent edits before measuring their performance."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


def manifest(repo, revision, name):
    p = subprocess.run(["git", "show", revision + ":" + name], cwd=repo, capture_output=True)
    return p.stdout if p.returncode == 0 else None


def select(spec, repo, tip, window, n):
    history = git(repo, "rev-list", "--first-parent", "--max-count", str(window + 1), tip).splitlines()
    expected = (spec["toolchain"] + "\n").encode().strip()
    rows, projects = [], {}
    for rev, parent in reversed(list(zip(history, history[1:]))):
        before, after = (manifest(repo, v, "lean-toolchain") for v in (parent, rev))
        reason = None
        if any(t is None or t.strip() != expected for t in (before, after)):
            reason = "outside_stable_cohort"
        else:
            old, new = (manifest(repo, v, "lake-manifest.json") for v in (parent, rev))
            if old is None or new is None:
                reason = "missing_dependency_manifest"
            elif old != new:
                reason = "dependency_transition_requires_separate_cold_trial"
        files = git(repo, "diff", "--name-only", parent, rev).splitlines()
        if reason is None and len(projects) >= n:
            reason = "chronological_limit"
        if reason is None:
            entry = dict(spec, revision=rev, edit_base=parent)
            entry.pop("edit_patch", None)
            projects[rev] = entry
        rows.append({"revision": rev, "parent": parent, "changed_paths": files,
                     "included": reason is None, "exclusion_reason": reason})
    return rows, projects


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("project")
    p.add_argument("--projects", type=Path, default=Path(__file__).resolve().parents[1] /
                   "benchmarks/lakefleet/projects.json")
    p.add_argument("--tip", required=True, help="exact upstream commit fixing the sampling window")
    p.add_argument("--window", type=int, default=150)
    p.add_argument("--count", type=int, default=25)
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    if not re.fullmatch(r"[0-9a-f]{40}", a.tip) or min(a.count, a.window) < 1:
        p.error("use a full tip SHA and positive bounds")
    spec = json.loads(a.projects.read_bytes())["projects"][a.project]
    cohort = (Path(__file__).resolve().parents[1] / "benchmarks/lakefleet/lean-toolchain").read_text().strip()
    if spec["toolchain"] != cohort:
        p.error(f"the sampling cohort requires {cohort}")
    a.out.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(dir=a.out) as tmp:
        subprocess.run(["git", "init", "--bare", "-q", tmp], check=True)
        subprocess.run(["git", "fetch", "--quiet", "--depth", str(a.window + 1), "--no-tags",
                        spec["repository"], a.tip], cwd=tmp, check=True)
        census, entries = select(spec, tmp, a.tip, a.window, a.count)
    data = {"schema_version": 1, "project": a.project, "tip": a.tip, "requested": a.count,
            "included": len(entries), "selection": "oldest compatible first-parent pairs in window",
            "revisions": census}
    (a.out / "census.json").write_text(json.dumps(data, indent=2) + "\n")
    specs = {a.project + "-" + k: v for k, v in entries.items()}
    (a.out / "projects.json").write_text(json.dumps({"schema_version": 1, "projects": specs}, indent=2) + "\n")
    print(f"{len(entries)} of {len(census)} first-parent pairs included", flush=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as e:
        sys.exit(str(e))
