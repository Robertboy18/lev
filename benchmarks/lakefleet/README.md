# LakeFleet on Lean 4.36.0

This suite measures the project's own Lake build on Linux CPU nodes. Source and dependency acquisition, cache preparation, the timed build, stock Lake freshness and project testing have independent records. Project manifests identify the exact targets. The Verso default workload records a toolchain incompatibility in its nested website examples. The separately named `verso-literate` workload builds the Verso library, native HTML renderer and literate facet on the stable toolchain. The Physlib scope includes `Physlib` and `QuantumInfo`. Mathlib's library run covers `Mathlib`.

The import-pipelining experiment measures when a batch importer can start while its dependency is still generating code. [Lean 4.36 experiment, paired timings and scheduling model](IMPORT_PIPELINING.md)

LakeFleet distributes the compiler invocations from a project's own Lake build within one Slurm allocation. Other open-source approaches include Lean build rules for Bazel with remote execution, and TurboLean's build-graph scheduler and distributed verification. These systems differ in who owns the build graph and how workers receive work. [Bazel rules for Lean](https://github.com/atvrager/rules_lean) · [TurboLean](https://github.com/Th0rgal/turbo-lean)

## Reproduce the Batteries pilot

Use Python 3.9 or later, Git, elan, a built lev binary and Slurm. Install Lean 4.36.0 and place the checkout, toolchain, binary, result directory and preparation store on shared storage with identical absolute paths on all nodes. Permit worker TCP connections inside the allocation. Configure account, partition, memory, constraints, time and budget in a copy of `site.example.json`. Run the following from the Lev repository on a CPU allocation.

```sh
export PATH="$HOME/.elan/bin:$HOME/.cargo/bin:$PATH"
elan toolchain install leanprover/lean4:v4.36.0
cargo build --locked
python3 scripts/bench-lakefleet.py prepare batteries --store "$SHARED/lakefleet/store"
python3 scripts/bench-lakefleet.py submit --experiment benchmarks/lakefleet/pilot.json \
  --site "$SHARED/site.json" --store "$SHARED/lakefleet/store" \
  --out "$SHARED/lakefleet/runs" --lev "$PWD/target/debug/lev"
```

The last command prints each proposed submission. Add `--execute` to submit across actual allocations. Keep the same output directory for a campaign. Its locked reservation ledger charges the full requested node × CPU × wall limit before each submission, including an ambiguous submission after a launcher crash. A 40-minute nine-trial Batteries pilot reserves 24 CPU-hours. Slurm's final accounting gives actual allocation cost.

To run a matrix in a CPU allocation you already hold, use the same manifest with `within-allocation`. The driver starts each variant in its own compute-node step, waits for the build and checks, then starts the next variant. It checks the entire matrix against the running allocation before the first step. Supply `--job-id JOB` if your shell is outside the allocation.

```sh
python3 scripts/bench-lakefleet.py within-allocation \
  --experiment benchmarks/lakefleet/experiments/batteries-scaling.json \
  --store "$SHARED/lakefleet/store" --out "$SHARED/lakefleet/runs" \
  --lev "$PWD/target/debug/lev" --execute
```

Choose a uniform allocation large enough for every variant. This Batteries manifest requires at least four nodes with eight CPUs available per node to accommodate its one-node stock baseline and four-node Fleet runs. Each trial records its driver step. The report charges the shared allocation once for all its steps, including unused slots. For a dedicated allocation per trial, use `submit`.

We checked the workflow on the stable Aesop project. A one-node stock step and a two-node Fleet step both built `+Aesop.Options:olean` and passed freshness. Each Fleet node compiled two modules. All 28 compiler outputs matched. The two setup files and four Lake traces differed between the two workspace paths. [Logs, digests and receipts](results/allocation-steps-436.tar.gz)

To execute a single trial within a two-node batch allocation with two CPUs per node:

```sh
python3 scripts/bench-lakefleet.py run batteries --system fleet --mode cold \
  --nodes 2 --cpus 2 --threads 1 --events --check-after \
  --store "$SHARED/lakefleet/store" --out "$SHARED/lakefleet/runs" --lev "$PWD/target/debug/lev"
```

Every invocation creates a private checkout and new run ID. `run.json` contains the command, stage outcome, revision, binary hashes, timings and Slurm metadata. Inspect `prepare.log` for missing prerequisites and `build.log` for build failures. `check RUN` can be run independently. It checks freshness first, hashes the root package's entire build directory, then runs each declared project test. It retains the outcome in a new receipt. A scope without a project test records an empty test list.

## Cache and resource settings

* `cold` starts with fresh project and dependency checkouts, private cache directories and package downloads disabled.
* `warm` uses a successful stock prebuild of the same targets and source generation.
* `edit` builds the recorded pre-edit state and times the transition. The Batteries example reverses upstream patch `4af7237d` on the stable tag for the prebuild and reapplies its exact bytes. This is a real patch replay on 4.36.0. The patch's original parent used an earlier toolchain. Chronological manifests can instead specify two genuine stable revision IDs.
* `cached_dependencies` materializes a stock build, removes the root build and private offline cache, and verifies dependency artifacts are present.
* `remote_restore` permits the project's configured Lake cache lookup from a fresh trial. Outcomes depend on the project and remote service. A successful build alone does not establish a remote hit.

The runner records `LEAN_NUM_THREADS` for stock Lake. Fleet controls node count, compiler slots per node and threads per compiler. Lake also performs native/custom work on its coordinator. The build timer includes that work, worker startup, compilation and publication. CPU time in the action stream covers observed compiler processes. `sacct` reports the full reservation, including preparation, tests and idle workers.

For a memory-limited build, `--memory-per-job-mib 2048 --memory-reserve-mib 1024` caps slots using the memory Slurm assigned. This is admission based on an estimate. Site cgroups enforce actual memory limits. `--guard-inputs` checks tracked and unignored files of the project and its Git dependency checkouts before and after the build and across retries. Repeat `--guard-input PATH` for ignored generated inputs. Prepare dependencies before using the guard. The experiment runner uses isolated checkouts and checks their revisions and clean states. Neither mode confines arbitrary metaprogram filesystem reads.

## Traces and comparisons

```sh
python3 scripts/analyze-lakefleet.py events "$RUN/actions.jsonl"
python3 scripts/analyze-lakefleet.py account "$RUN/run.json"
python3 scripts/analyze-lakefleet.py compare "$STOCK_CHECK" "$FLEET_CHECK"
python3 scripts/analyze-lakefleet.py index "$RUNS" "$NEW_INDEX"
python3 scripts/analyze-lakefleet.py plot "$NEW_INDEX" "$FIGURE"
python3 scripts/analyze-lakefleet.py package "$NEW_ARCHIVE" "$RUN"
```

Run `lev lakefleet runtime --json` to identify the exact embedded worker and Lake driver. A runner using this interface saves both identities alongside the executable digest. The event stream starts at local wrapper submission. Times are coordinator observations, including worker-start and process-exit messages. Successful actions require acknowledged publication. A terminated step's launcher closes outstanding requests as interrupted after Slurm reaps the ranks. A truncated stream fails reconciliation. Look at Slurm's final state before attributing a signal to an OOM. The plot requires matplotlib. The other analysis commands use the Python standard library.

The first stable pilot completed all nine builds, freshness checks and Batteries tests. At four total CPUs the cold times were 131.6 s for stock, 155.9 s for one-node Fleet and 166.4 s for two-node Fleet. The two-node cold build dispatched 111 and 77 actions to the two workers. Both warm Fleet builds dispatched zero actions. Each incremental Fleet build dispatched 11. Each configuration ran once, on independently scheduled nodes. The cold artifact comparison found identical path sets and byte-identical Lean artifacts, generated C, native objects and executable. The differing files were 212 Lake traces, 98 setup JSON files and one linker response file. The archive retains their raw digests. An exact comparison of the differing text attributed 123 files to the absolute workspace path and 188 compiler trace files to the recorded stock compiler or session proxy path.

For the sixteen-CPU Mathlib trial, all three builds of the library passed stock freshness. The four-node workers completed 2,089, 2,171, 2,310 and 2,547 actions. All three root-package inventories contained 139,408 paths. Each Fleet inventory agreed with stock on 121,983 file digests. Differences were confined to 8,713 traces and 8,712 JSON files. The manifest declares the library build and freshness scope. [Mathlib run index](results/mathlib-16.json) · [Raw archives](https://github.com/Robertboy18/lev/releases/tag/lakefleet-evidence-436)

Verify a downloaded archive with `python3 scripts/analyze-lakefleet.py verify-package ARCHIVE`. Extract it into an empty directory, then run `index` and `report` on those records. `compare LEFT_CHECK RIGHT_CHECK --summary` counts exact byte matches and groups differences by suffix. Both comparison views exit with status 1 when bytes differ.

For a measured elaboration profile, run `lev --project "$RUN/workspace" inspect imports --json > imports.json`, then `python3 scripts/analyze-lakefleet.py profile "$RUN" imports.json`. The profiler matches successful compiler intervals to direct Lake imports in the same workspace and checks their ordering. It reports observed concurrency, total compiler time and the heaviest import chain. Deferred IR, native jobs and already-built imports fall outside this profile.

The matched repeat on Skylake uses one Fleet executable for all twelve stock and Fleet comparison trials, with three independently scheduled runs per layout. The stock eight-CPU median was 65.3 s. Fleet medians at one, two and four nodes with four CPUs each were 132.7 s, 87.9 s and 57.8 s. An earlier scaling batch contained two Fleet executable digests. Keep that batch separate in analyses. [Matched repeat index](results/batteries-fixed-scaling.json) · [Plot](results/batteries-fixed-scaling.png) · [Earlier batch](results/batteries-scaling.json)

[Failure and recovery](RECOVERY.md) · [Chronological edit replay](history/README.md) · [Candidate evaluation](candidates/README.md)

[Run index](results/batteries-436.json) · [Figure](results/batteries-436.png) · [Evidence archive](results/batteries-436.tar.gz) · [Implementation ledger](STATUS.md) · [Formal model](../../lean/lakefleet/model/README.md)

## Repeated external checks

A process checking the same immutable export more than once can retain its parsed modules and Merkle index using `lev::check::PreparedExport`. Each check reads and verifies the export digest and reapplies the requested scope, reference, kernels and linking policy. Drop the handle to release the index.

On one stable 4.36 ITPEval submission with 670 modules, a fresh parse and check with cached slice verdicts took 27.39 s. Preparing the index once took 20.45 s and checking with it took 8.84 s. Both paths produced identical reports apart from timing. Each reused 2,243 slice verdicts across the official, paranoid and Nanoda policies. This measures the cost of repeated checking after export and initial kernel validation. [Complete check with cold and warm verdict caches](results/itpeval-horn/multi-kernel-436.json) · [Index reuse pilot](results/prepared-export-436.json) · [Runnable comparison](../../examples/prepared_export.rs)

For the import pipeline and native coordinator options, see the [stable 4.36 build instructions and measurements](IMPORT_PIPELINING.md).

## Whole-file proof feedback

In a fixed ITPEval replay, we opened a published proof, submitted an ill-typed replacement, then repaired it. Three fresh Lean server sessions took 3.079 and 3.046 seconds across two repetitions. Retaining the session for all three file versions took 1.371 and 1.486 seconds. Each timing includes startup and shutdown. Fresh and retained sessions returned identical errors at the same source positions for the bad file and cleared them after the repair.

Run `python3 benchmarks/lakefleet/context_feedback.py "$SHARED/feedback-trial" --memory-mib 2048` on a Linux CPU node. The harness samples the server process tree every 50 ms. The highest sampled RSS was 727.5 MiB. Shared pages can count toward more than one process. This measures editor feedback on one trusted sequence. The candidate validator separately checks the exact submitted proof, target and kernel policy. [Per-version diagnostics, times and memory](results/whole-file-feedback-436.json) · [Acceptance protocol](candidates/README.md)
