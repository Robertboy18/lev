# Execution and coverage model

Run `elan run leanprover/lean4:v4.36.0 lean lean/lakefleet/model/Execution.lean` from the repository root. Check the schedule proof with `elan run leanprover/lean4:v4.36.0 lean lean/lakefleet/model/Schedule.lean`. Check the feedback lemmas with `elan run leanprover/lean4:v4.36.0 lean lean/lakefleet/model/Feedback.lean`. Each file imports Lean's standard library and has no proof holes or added axioms.

| Statement | Operational interpretation |
| --- | --- |
| `stale_attempt`, `incomplete_bundle` | A ticket from another action, epoch or generation cannot commit. All expected output identities must match. |
| `committed_once`, `publish_complete` | The initial complete current bundle can commit, and that model state cannot be overwritten. |
| `cancel_preserves_other`, `cancel_removes_demand` | Removing one candidate's demand preserves every other subscriber. |
| `accepted_requires_each`, `empty_scope_fails` | Every obligation has a receipt for the exact snapshot, proof body, challenge, target, checker and policy. |
| `Schedule.schedule_refines` | Any sequence of swaps of independent deterministic actions preserves the final abstract store. Writes must be distinct and neither action may read the other output. |
| `Schedule.barrier_makespan_gain` | On a fixed schedule, releasing an import earlier can save at most the lead of its path over the longest bypass. [Import-pipelining experiment](../../../benchmarks/lakefleet/IMPORT_PIPELINING.md) |
| `shorter_first`, `complementary` | For independent jobs in a single lane, swapping a shorter job ahead cannot increase total feedback time. With two required obligations, completing the second has greater marginal reward once the first has completed. |
| `replay_refines` | A successful bounded differential replay returns the reference outputs in the reference action order. |

The Python runtime isolates staging by attempt, validates staged bytes and acknowledges publication on the coordinator. The launcher waits for Slurm to terminate the old step before starting a retry. Ordinary Lake orders consumers and writes its own traces. The implementation materializes files individually under its workspace lock. The model's single commit transition represents the success visible to Lake after materialization. It does not prove atomic directory updates, crash durability, Linux scheduling, NFS consistency or correctness of arbitrary external readers.

The demand and coverage statements concern the abstract definitions. They require trusted, correctly bound obligation results for any application to a checker. `replay_refines` compares supplied outcomes to a deterministic reference and assumes the action order and descriptor interpretation as inputs. This proof does not establish determinism of Lean plugins or semantic correctness of any kernel.
