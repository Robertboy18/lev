#!/usr/bin/env python3
"""Discrete-event replay of measured candidate obligations, using fixed scheduling priors."""
import argparse
from collections import Counter
import hashlib
from functools import lru_cache
import heapq
import json
import math
from pathlib import Path
import statistics
import subprocess
import sys

STAGES = ("build", "kernel", "policy")


def load(path):
    return json.loads(path.read_bytes())


def key(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def obligations(root, share, gap):
    trace = load(root / "trace.json")
    jobs, candidates = {}, {}
    for i, spec in enumerate(trace["arrivals"]):
        r = load(root / spec["id"] / "receipt.json")
        if r["candidate_id"] != spec["id"] or r["status"] not in ("accepted", "rejected"):
            raise ValueError("replay requires a verified, determinate trace")
        binding = key(r["binding"])
        previous = None
        stages = []
        for stage, obligation in (("build", "build"), ("kernel", "kernel"), ("policy", "statement")):
            item = r["obligations"].get(obligation)
            if item is None:
                continue
            if item["binding"] != binding or not math.isfinite(item["seconds"]) or item["seconds"] < 0:
                raise ValueError("inconsistent stage identity or duration")
            ident = key([binding, stage, None if share else spec["id"]])
            # For a shared action, use duration of its first chronological observation.
            if ident not in jobs:
                jobs[ident] = {"stage": stage, "duration": item["seconds"], "previous": previous,
                               "ordinal": len(jobs), "users": set()}
            elif jobs[ident]["previous"] != previous:
                raise ValueError("shared stage with incompatible dependencies")
            jobs[ident]["users"].add(spec["id"])
            stages.append(ident)
            previous = ident
        if not stages:
            raise ValueError("missing measured obligations")
        candidates[spec["id"]] = {"task": r["task_id"], "arrival": gap * i, "expected": r["status"],
                                  "stages": stages, "status": "pending", "finish": None}
    return jobs, candidates


def offline_order(actions, candidates):
    """Exact minimum total feedback for one slot, all arrivals at zero, fixed costs."""
    names = list(actions)
    if len(names) > 18:
        raise ValueError("offline oracle is limited to 18 actions")
    bits = {name: 1 << i for i, name in enumerate(names)}
    prereqs = [bits.get(actions[n]["previous"], 0) for n in names]
    obligations = [sum(bits[n] for n in c["stages"]) for c in candidates.values()]
    full = (1 << len(names)) - 1

    @lru_cache(maxsize=None)
    def solve(done):
        if done == full:
            return 0.0, -1
        unfinished = sum((mask & done) != mask for mask in obligations)
        choices = ((unfinished * actions[n]["duration"] + solve(done | bits[n])[0], i)
                   for i, n in enumerate(names)
                   if not done & bits[n] and (done & prereqs[i]) == prereqs[i])
        return min(choices)

    order = {}
    done = 0
    while done != full:
        _, i = solve(done)
        order[names[i]] = len(order)
        done |= bits[names[i]]
    return order


def replay(root, policy, slots, share, gap, deadline, first, priors):
    actions, candidates = obligations(root, share, gap)
    if policy == "oracle" and (slots != 1 or gap != 0 or math.isfinite(deadline) or first):
        raise ValueError("offline oracle requires one slot, simultaneous arrivals and complete batch feedback")
    oracle = offline_order(actions, candidates) if policy == "oracle" else None
    completed, running, solved = set(), {}, set()
    heap, log = [], []
    now = work = 0.0
    epoch = 0

    def demanded(j):
        return [c for c in actions[j]["users"] if candidates[c]["status"] == "active"]

    def remaining(c):
        return sum(priors[actions[j]["stage"]] for j in candidates[c]["stages"] if j not in completed)

    def priority(j):
        users = demanded(j)
        if oracle is not None:
            score = (oracle[j],)
        elif policy == "critical":
            score = (-max(remaining(c) for c in users),)
        elif policy == "shortest":
            score = (min(remaining(c) for c in users),)
        elif policy == "sharing":
            score = (-len(users), min(remaining(c) for c in users))
        else:
            score = ()
        return (*score, actions[j]["ordinal"])

    while True:
        # Resolve simultaneous finishes before admitting new work at that instant.
        while heap and heap[0][0] <= now:
            _, j, ticket = heapq.heappop(heap)
            if j not in running or running[j][1] != ticket:
                continue
            work += now - running.pop(j)[0]
            completed.add(j)
            log.append([now, "complete", j])
        for c in candidates.values():
            if c["status"] == "pending" and c["arrival"] <= now:
                if first and c["task"] in solved:
                    c.update(status="canceled", finish=now)
                else:
                    c["status"] = "active"
        for c in candidates.values():
            if c["status"] == "active" and all(j in completed for j in c["stages"]):
                c.update(status=c["expected"], finish=now)
                if c["expected"] == "accepted":
                    solved.add(c["task"])
        if first:
            for c in candidates.values():
                if c["status"] == "active" and c["task"] in solved:
                    c.update(status="canceled", finish=now)
            for j in list(running):
                if not demanded(j):
                    work += now - running.pop(j)[0]
                    log.append([now, "cancel", j])
        if all(c["status"] not in ("active", "pending") for c in candidates.values()):
            break
        if now >= deadline:
            for c in candidates.values():
                if c["status"] in ("pending", "active"):
                    c.update(status="unknown", finish=now)
            work += sum(now - start for start, _ in running.values())
            break
        ready = [j for j, action in actions.items() if j not in completed and j not in running and demanded(j)
                 and (action["previous"] is None or action["previous"] in completed)]
        for j in sorted(ready, key=priority)[:slots - len(running)]:
            epoch += 1
            running[j] = (now, epoch)
            heapq.heappush(heap, (now + actions[j]["duration"], j, epoch))
            log.append([now, "start", j])
        while heap and (heap[0][1] not in running or running[heap[0][1]][1] != heap[0][2]):
            heapq.heappop(heap)
        upcoming = [c["arrival"] for c in candidates.values() if c["status"] == "pending"]
        if heap:
            upcoming.append(heap[0][0])
        if not upcoming:
            raise ValueError("unsatisfied obligations without ready actions")
        now = min(min(upcoming), deadline)
    feedback = [c["finish"] - c["arrival"] for c in candidates.values() if c["status"] in ("accepted", "rejected")]
    return {"measurement": "simulation using measured stage durations", "policy": policy, "priors_seconds": priors,
            "slots": slots, "sharing": share, "first_success": first, "makespan_seconds": now,
            "busy_slot_seconds": work, "reserved_slot_seconds": slots * now, "solved_tasks": len(solved),
            "total_feedback_seconds": sum(feedback), "offline_uses_realized_costs": oracle is not None,
            "median_feedback_seconds": statistics.median(feedback) if feedback else None,
            "max_feedback_seconds": max(feedback) if feedback else None,
            "outcomes": dict(Counter(c["status"] for c in candidates.values())), "candidates": candidates,
            "events": log}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("verified_run", type=Path)
    p.add_argument("--slots", type=int, required=True)
    p.add_argument("--policy", choices=("fifo", "critical", "shortest", "sharing", "oracle"), required=True)
    p.add_argument("--arrival-gap", type=float, default=0)
    p.add_argument("--deadline", type=float, default=float("inf"))
    p.add_argument("--share", action="store_true")
    p.add_argument("--first-success", action="store_true")
    p.add_argument("--priors", type=Path, help="positive fixed seconds for build, kernel and policy")
    a = p.parse_args()
    priors = load(a.priors) if a.priors else dict.fromkeys(STAGES, 1.0)
    if (set(priors) != set(STAGES) or any(not isinstance(v, (float, int)) or not math.isfinite(v)
                                         or v <= 0 for v in priors.values()) or a.slots < 1
            or not math.isfinite(a.arrival_gap) or a.arrival_gap < 0 or math.isnan(a.deadline) or a.deadline <= 0):
        p.error("invalid schedule, resource or prior")
    corpus = load(a.verified_run / "trace.json").get("corpus", "control")
    subprocess.run([sys.executable, "-B", str(Path(__file__).with_name("candidate-lakefleet.py")), "verify",
                    str(a.verified_run), "--corpus", corpus], check=True, stdout=subprocess.DEVNULL)
    data = replay(a.verified_run, a.policy, a.slots, a.share, a.arrival_gap, a.deadline, a.first_success, priors)
    print(json.dumps(data, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))
