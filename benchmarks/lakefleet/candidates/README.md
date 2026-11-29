# Fixed candidate replay

The controlled workload uses six small Lean 4.36 submissions for one fixed challenge. The controller compiles each exact proof body, invokes the installed `leanchecker` on the compiled `Submitted` module, tests definitional equality with the trusted reference statement, and inspects transitive axiom dependencies. Its policy requires a theorem declaration and an empty axiom set. A checker infrastructure failure or missing evidence leaves an incomplete verdict. The verifier binds receipts to the proof body, compiled module, challenge, policy and binaries and checks log digests.

```sh
python3 scripts/candidate-lakefleet.py replay "$SHARED/independent" --lanes 2
python3 scripts/candidate-lakefleet.py replay "$SHARED/shared" --lanes 2 --share
python3 scripts/candidate-lakefleet.py verify "$SHARED/shared"
```

Both modes seed a compiled common challenge and verify its freshness separately in each executing workspace. All candidates arrive at batch start. With sharing, the single controller coalesces exact requests for this closed fixture, checks each distinct proof body, and materializes separate subscriber evidence. The service retains demands independently and fences a replacement execution from an obsolete one. Results and execution paths belong to one invocation. The corpus and controller run in trusted directories. The implementation currently serves this controlled trace. Production Lake builds continue to use Lake's normal cache and scheduler.

A second corpus replays the published E and Vampire reconstructions for ITPEval’s Lean Horn task. Both source records use the same proof bytes. Add `--corpus itpeval-horn` to the two replay commands and to verification. The checked-in trace pins the ITPEval revision, source path, solver identities and upstream evidence digest. On the stable CPU pilot both independent executions passed and both subscribers passed with sharing. [Upstream evidence](https://github.com/lean-dojo/ITPEval/blob/432febebf40141cc1be6364fc141452811b0dea4/benchmarks/runtime/evidence/lean-horn-search.json)

Use `python3 scripts/replay-lakefleet-trace.py "$SHARED/shared" --slots 2 --policy fifo` to simulate the verified stage durations. The other policies prioritize the largest remaining chain, the shortest remaining chain, or the most shared obligation. Add `--share`, `--first-success`, `--arrival-gap SECONDS` and `--deadline SECONDS` to vary demand and resource limits. A deadline leaves unresolved candidates unknown. Ranking uses fixed stage priors, which can be supplied using `--priors FILE.json`. Measured service results and simulated schedules are reported separately. [Measured ITPEval receipts](../results/itpeval-horn/)

The offline `oracle` policy computes the exact minimum sum of feedback times for at most eighteen measured stages on one lane. It uses realized durations, simultaneous arrivals and full batch completion. Under those assumptions the six-candidate control trace gave 105.6 total feedback-seconds with the oracle, 114.8 with shortest-remaining, 123.6 with sharing-aware, 144.4 with FIFO and 178.8 with critical-chain. Each policy returned the same three acceptances and three rejections. These are simulations. The raw candidate archives can be downloaded and verified before replay. [Evidence release](https://github.com/Robertboy18/lev/releases/tag/lakefleet-evidence-436)

### CPU-only closed-loop control

Run `python3 -B scripts/search-lakefleet.py NEW_DIRECTORY` on a CPU allocation, then repeat in another directory with `--share`. Two deterministic tactic searches each get three attempts on the same fixed Horn challenge. Only a checked rejection advances the search. A timeout or infrastructure failure stops that agent. The two-lane runs used a sixty-second per-process limit and zero model tokens. Both agents reached a verified solution in both settings. Independent execution performed six validations in 16.5 seconds. Sharing performed three in 10.2 seconds. This is one task, with deliberately identical agents and one timing per setting. Use `--verify` to reconstruct the controller's choices and revalidate each receipt. [Recorded control runs](../results/search/)

The control workload contains one intentional duplicate, two different valid proof bodies, a weakened statement, a forbidden axiom and an ill-typed submission. It measures the mechanism under known overlap. Generalizing to naturally occurring agent submissions requires a measured real trace, a fixed model/token budget and an independently controlled execution environment.
