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

The control workload contains one intentional duplicate, two different valid proof bodies, a weakened statement, a forbidden axiom and an ill-typed submission. It measures the mechanism under known overlap. Generalizing to naturally occurring agent submissions requires a measured real trace, a fixed model/token budget and an independently controlled execution environment.
