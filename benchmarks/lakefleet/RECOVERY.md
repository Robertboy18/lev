# What happens when a worker fails

Lake runs once on the coordinator and schedules all targets. Each worker executes a supported compiler process in a private attempt directory. It sends a manifest of staged files, sizes and SHA-256 digests. The coordinator validates the output set and content, rechecks source and setup, and invalidates the previous Lake trace before the first rename. It acknowledges the materialization before the compiler proxy returns success. Lake then writes its new trace and can schedule downstream work.

If the proxy dies after writing an output, a previous generation's trace cannot certify the replacement. During an interruption some conventional output paths can exist without a new trace. Run ordinary Lake's freshness check or resume the build. Direct consumers should wait for a successful build before reading the paths.

If a worker lane breaks, the Slurm step ends. With `--step-retries 1` the launcher waits for the old step to finish, starts a private new attempt and lets Lake reuse previously completed traces. A normal compiler rejection ends the build. An action timeout is distinct from a logical rejection. Slurm accounting supplies the allocation's OOM, timeout, preemption and cancellation states.

## Test evidence

| Case | Evidence |
| --- | --- |
| Worker death after earlier work completed | A dedicated two-node test observed one restart and unchanged modification time on the earlier valid Lake trace. |
| Compiler death during private staging | A real child process died after writing a partial file. The previous destination remained unchanged and the worker sent no publication frame. |
| Corrupt, incomplete, duplicate or unexpected staged file | The bundle validator rejects the entire set before renaming its first file. |
| Dropped success after real coordinator renames | A test-only proxy stopped before acknowledging publication. After reverting the source, ordinary Lake required a rebuild and the rebuilt executable returned the original value. |
| Concurrent edit while Lean is compiling | The test waits for a marker from the compiler, edits the source, and requires the build to fail and stock freshness to reject the old result. |
| Logical rejection and action timeout | The native fixture checks distinct diagnostics and that neither triggers a whole-step infrastructure retry. |
| Slurm-enforced OOM | Job 8790199 requested 768 MiB on a dedicated CPU node. Slurm reported an OOM kill in the compiler step. The event stream and final accounting are kept together. Earlier attempts that completed or stopped at a fixture precondition were excluded from OOM evidence. [Evidence](results/faults/) |
| Subscriber cancellation | One cancellation preserves remaining demand. A new epoch's result survives a late obsolete completion. |

Run `python3 -B tests/test_fleet_contract.py` and `python3 -B tests/test_fleet_candidates.py` for the deterministic cases. In a dedicated two-node allocation run `python3 scripts/test-lakefleet.py --lev /absolute/path/to/lev --scratch /shared/scratch --slurm --lose-worker --lose-ack`. The fault shims operate only inside the integration harness.

The stable 4.36 native coordinator and import pipeline also ran this fixture together on two CPU nodes in job `8791224`. Killing one worker caused one step restart and preserved an already completed trace. After an injected publication acknowledgement loss and a source reversion, stock Lake required a rebuild and the repaired executable returned the expected value. [Job receipt](results/import-build-436.json)
