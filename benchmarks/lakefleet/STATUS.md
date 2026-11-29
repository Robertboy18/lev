# LakeFleet implementation and evidence

The development and measured cohort is Lean 4.36.0. Older releases have their own historical compatibility evidence. Trials using other toolchains are excluded from the stable campaign. No project pin may silently override its upstream toolchain. The additional campaign ceiling is 500 allocated CPU-hours.

Development began at `08262814bd60648dbc03f8fc5ef7775fcf8cfc2a`, clean. Since the plan's inspection commit `b057af3`, only README and website GRH results had changed. The original runtime already had persistent workers, per-destination staging, an NFS visibility fence, bounded whole-step retries and a two-node worker-loss fixture. Existing measurements and kernel results remain available in the [LakeFleet guide](../../docs/lakefleet.html).

| Task | State | Implementation and evidence | Remaining requirement |
| --- | --- | --- | --- |
| P0-01 pinned runner | in_progress | `scripts/bench-lakefleet.py`, project and experiment manifests. Preparation checks actual toolchain and locked dependency revisions. | Nine stable Batteries receipts in `results/batteries-436.tar.gz`. Runner commit `8b13d84`; later increments pin a private executable. |
| P0-02 telemetry | in_progress | `fleet.py`, `--events`, `scripts/analyze-lakefleet.py events` and `account`. | Reconcile real failure and success, measure overhead |
| P0-03 generations | in_progress | Each trial has independent project, package, build and cache directories. Every declared Git revision and clean tree is checked at both ends. | Mutable-source and generated-input campaign |
| P0-04 publication | in_progress | Each requested output is checked before coordinator rename. The launcher finalizes interrupted attempts after srun exits. | Two-node job `8789435` passed worker death, one bounded retry and completed trace reuse. Lost success acknowledgment and mid-rename interruption still need dedicated evidence. |
| P0-05 differential | in_progress | `check` runs stock freshness, records exact file hashes, then invokes the pinned project checks. `compare` retains all differences. | Plugin/custom and broader corpus |
| P0-06 baselines | in_progress | Stock and Fleet share the same manifest. CPU slots and compiler threads are recorded separately. | Equal-resource stable runs and cache baselines |
| P1-01 admission | in_progress | Fixed CPU slots, finite Slurm memory budget and bounded coordinator queue. | Grid and measured resource limits |
| P1-02 scaling and edit histories | in_progress | Prior GRH study is historical evidence. | Stable project scaling and 50-revision chronology |
| P1-03 Slurm usability | in_progress | Site template and budget-checked submission rendering. | Independent reproduction |
| P1-04 locality | deferred | Shared filesystem is the reference configuration. | G3 evidence of storage headroom |
| P2-01 shared actions | implemented | The primed six-submission fixture has one exact duplicate. Independent and shared execution both returned all six expected verdicts, with six and five executions respectively. | External trace headroom and general compiler action identity remain open. |
| P2-02 candidate scheduling | deferred | Requires queueing and overlap traces. | G3 |
| P2-03 acceptance ledger | validated | The fixed 4.36 fixture binds exact sources, compiled proof, stock checker, reference statement and axiom allowlist. Stock and two-node replay both matched all six expected verdicts. | Controlled fixture only; authentic external submissions require a protected controller. |
| P2-04 bounded model | validated | `lean/lakefleet/model/Execution.lean` models publication, demand, coverage and differential replay. | Lean 4.36.0 checked commit `ca7c5f8`; the model README records the bridge and assumptions. |
| P2-05 persistent contexts | deferred | Requires measured setup cost. | G3 |
| P2-06 export/indexing | deferred | Requires measured export bottleneck. | G3 |
| P3-01 phase release | deferred | Research follow-on. | Valid phase-specific dependency model |
| P3-02 demand-traced kernel reuse | deferred | Research follow-on. | Kernel-observed demand and coverage argument |
| P3-03 wider scale | deferred | Research follow-on. | Prior scale, budget and workload gates |

The initial CPU allocation was Slurm `8789211`. The stock 4.36 Batteries library build completed and ordinary Lake accepted all 376 jobs. A separate two-node run `8789295` built the same target with the pre-change runtime and ordinary Lake again accepted all 376 jobs. These baseline checks targeted the library only. Freshness and project-level tests have distinct receipts.

States are `not_started`, `in_progress`, `implemented`, `validated`, `blocked` and `deferred`. Validation requires a command, a run or proof log and a stated scope. Raw site evidence is under `/resnick/scratch/rgeorge/lev-research-8789211`.
