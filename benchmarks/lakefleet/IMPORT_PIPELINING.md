# Import pipelining on Lean 4.36

For the ordinary batch import tested here, the importer can start as soon as the producer's public interface is available. In this fixture, Lean checks a theorem in `Probe.B` using a theorem from `Probe.A` while a second CPU generates A's intermediate representation (IR). Both compilers run to completion. This is the P3-01 experiment from the LakeFleet research plan.

## The wait in Lake

With `compiler.postponeCompile` enabled on modules, Lean can elaborate A and let `leanir` generate its IR and C in a separate process. Lake 4.36 requests `metaExportInfo` for local imports. That job waits for both A's public exports and the IR job. The same setup also serves the language server, which has broader requirements. Lean's importer computes visibility and IR requirements across the transitive import graph. A scheduler has to follow those rules even when the direct import looks ordinary. [Lake's import job](https://github.com/leanprover/lean4/blob/v4.36.0/src/lake/Lake/Build/Module.lean#L26-L43) · [How Lake assembles its artifacts](https://github.com/leanprover/lean4/blob/v4.36.0/src/lake/Lake/Build/Module.lean#L530-L569) · [Lean's import rules](https://github.com/leanprover/lean4/blob/v4.36.0/src/Lean/Environment.lean#L2510-L2565)

| Consumer in the fixture | Observation |
| --- | --- |
| Batch elaboration of B with `public import Probe.A` | B's `.olean`, `.olean.server`, `.olean.private` and `.ilean` matched stock Lake byte for byte with only A's public `.olean` available among its compiler products. |
| Code generation of B | The stock setup tried to open A's full IR even with the signature present. A copy of the setup listing only A's IR signature produced byte-identical B IR, IR signature and C. |
| `meta import Probe.A` with `#eval`, and `import all Probe.A` | Stock compiler invocations rejected both when A's IR files were withheld. Both produced their stock outputs after publication. |

The signature-only result depends on changing the consumer's setup. Exposing A's signature ahead of its full IR in a running build also needs a successful, validated publication boundary. A filename appearing in a shared directory is insufficient evidence of completion. [Reading the paths supplied in the setup](https://github.com/leanprover/lean4/blob/v4.36.0/src/Lean/Environment.lean#L2595-L2613) · [Writing the IR parts](https://github.com/leanprover/lean4/blob/v4.36.0/src/LeanIR.lean#L169-L183)

## Two compiler actions on one CPU node

On Slurm CPU node `hpc-22-09`, job `8790225`, two separate runs of eight serial/pipeline pairs produced 16 observations per arm. The combined median fell from **1.461 s serial to 0.812 s overlapped** (1.80×). Overlap finished earlier in all 16 pairs. The median ratios in the two runs were 1.95× and 1.75×.

The timed window begins after A's elaboration. Both arms invoke the same two compiler commands and publish the same three producer outputs and four importer outputs. The serial arm publishes A's IR before starting B. The pipelined arm overlaps the commands and keeps A's IR outside B's search path until both commands finish. The harness alternates arm order, uses fresh output files, and checks SHA-256 against stock Lake outside the timer. These are warm compiler-action timings on one host. They exclude project startup, Slurm dispatch between nodes and a full build. [Paired observations](results/import-pipeline-436.json) · [Reproducer](import_pipeline.py)

Run the fixture on an allocated CPU node with the stable 4.36.0 toolchain installed.

```sh
python3 benchmarks/lakefleet/import_pipeline.py --pairs 8
```

The archived four-node Mathlib run dispatched 9,117 `lean` actions and zero separate `leanir` actions. Its mean occupancy was 14.33 of 16 compiler slots over the Fleet step. That build measures parallelism across independent modules. The selective Mathlib experiment below measures what happens when the two phases can run separately. [Full Mathlib run](results/mathlib-16.json)

## Which wait affects the final target?

Fix the actions, their durations and worker order. Let `L` be the longest path to the target through one candidate wait and `H` the longest path around it. If an earlier release shortens every path through that wait by `d` ticks, the reduction in completion time is `min(d, max(0, L − H))`. For example, with 12 seconds through the wait and an 11-second independent path, removing 3 seconds from the wait saves 1 second at the target. If two paths tie, shortening either alone saves zero. [Lean proof](../../lean/lakefleet/model/Schedule.lean)

This gives LakeFleet a way to prioritize experiments across nodes. Measure when the required artifacts become visible on the destination, the other inputs arrive, and a worker slot opens. Score the releases against the target's competing paths. The fixed-order result applies to that schedule. A worker reassignment or a different transfer cost needs a new calculation.

## Running the 4.36 driver

Inside a CPU allocation, run `lev lakefleet build --pipeline-imports -- MyLibrary`. The flag selects an alternate elaboration facet for the exact stable 4.36.0 toolchain. The default driver still uses the project's Lake. The default path passed the cold, warm, edit, recovery and native executable fixture on stable 4.35.0. The fixture also verifies that requesting either new option on that release reports the supported pin. The project controls which modules defer compilation with `compiler.postponeCompile`. Enabling that option across the entire pinned Batteries package made stock Lake fail while compiling `Array.heapSort`; the comparison below enables it only for four modules.

For a unique ordinary local import, the driver feeds batch elaboration the producer's published public interface and keeps the trace Lake uses for freshness. It retains the server artifact path so a stronger transitive import can promote that entry. Meta and all imports keep Lake’s full view. Code generation and editor setup use the original prerequisites. Explicit job dependencies prevent a one-slot coordinator from blocking on work it must still schedule. The build monitor still waits for required IR. A test delays the producer until its consumer checks, injects an IR failure, verifies the target fails, then retries and compares the repaired build to stock.

The driver uses the stock path for unsupported import layouts, raw compiler flags, plugins and native precompilation. A workspace that overrides any of the affected Lake facets keeps its project-defined scheduler. The regression fixture checks generated inputs, transitive promotion, executable plugin loading, legacy imports, editor setup, artifact hashes, and stock freshness. [Driver](../../lean/lakefleet/Pipeline.lean) · [Integration test](../../tests/test_import_pipeline.py)

An independent `--native-driver` flag builds the coordinator executable on the first rank. Its cache binds the source, architecture, installed compiler and Lake libraries. Each use verifies the binary digest. First-use wall time includes compilation. Set `--events FILE` to record whether the driver was built or reused and how long preparation took.

## Batteries across two CPU nodes

The study used Batteries at `b4b25a38` with Lean 4.36.0. From a checkout of that revision, append this stanza to `lakefile.toml` to reproduce the profile.

```toml
[[lean_lib]]
name = "PipelineSubset"
roots = []
globs = ["Batteries.Data.Nat.Lemmas", "Batteries.Data.Fin.Lemmas", "Batteries.Data.AssocList.Lemmas", "Batteries.Data.AssocList"]
leanOptions = { compiler.postponeCompile = true }
```

Build `+Batteries.Data.Fin.Lemmas:irArts` and `+Batteries.Data.AssocList:irArts`. Give stock Lake two threads on one node. Give Fleet two nodes with two single-threaded compiler slots per node. For each arm start with an empty project build directory and set `LAKE_NO_CACHE=1` and `LAKE_ARTIFACT_CACHE=0`. Retain the coordinator cache only when measuring its reuse. Check both targets with stock `lake --no-build build` after each run. Fleet dispatched eight `lean` and four `leanir` actions per build. The inventory covers 56 files across seven compiler output types. [Pinned project](https://github.com/leanprover-community/batteries/tree/b4b25a3886a16daacaf6615c2eea7170a6e8f458) · [Per-run times, worker counts, freshness and hashes](results/import-build-436.json)

Two early runs illustrate why worker placement matters. On the same pair of nodes, the second rank took 25–30 seconds to discover the endpoint and the first rank compiled everything. After workers refreshed the shared session directory on a missed lookup, all four repeat builds used both hosts. All lanes registered within 0.05–0.30 seconds. Stock completed in 11.82 s, ordinary Fleet in 14.27 and 16.45 s, and pipelined Fleet in 15.24 and 16.70 s. These runs used the interpreted coordinator.

The final driver ran on `hpc-90-29` and `hpc-90-30` in Slurm job `8791181`. Both hosts ran compiler actions in all ten Fleet builds. Every arm matched the 56 stock files byte for byte and passed ordinary Lake’s 17-job freshness check.

| Coordinator | Ordinary scheduling | Import pipelining |
| --- | ---: | ---: |
| Interpreted | 17.35 s, 14.63 s | 14.24 s, 15.28 s |
| Native, including first compilation | 17.70 s | 16.23 s |
| Native, executable cached | 10.98 s, 9.91 s | 10.23 s, 10.15 s |

Stock Lake on one node took 13.31 s. Each arm rebuilt the project from empty outputs. With a cached coordinator, each scheduling policy won one of the two paired comparisons. Reusing the coordinator was the clearest improvement on this target. Fleet had four allocated CPUs versus stock’s two, and the table contains only one or two observations per cell.

As a compatibility check, we also built `+Aesop.Options:irArts` from the unmodified pinned Aesop project on two one-CPU nodes. Both workers compiled two modules. All 28 outputs matched stock Lake, which accepted all nine jobs as current. [Run index](results/import-build-436.json) · [Raw logs, event streams, executed benchmark scripts and SHA-256 manifest](results/import-build-436.tar.gz)

## A four-node rebuild on Mathlib

We chose every module below `Mathlib.LinearAlgebra.Matrix` and `Mathlib.Combinatorics.SimpleGraph` at revision `fc4f59e5`. The selection has 170 modules, 234 direct imports between them, and a transitive closure of 3,197 modules. Every timed arm removed the selected outputs, retained the same built dependencies, and requested all 170 `:irArts` targets. All four Xeon Platinum 8352Y nodes stayed in the same allocation. We used one thread per compiler, prewarmed both native coordinators, and ran the two schedulers in both orders at each slot count.

On stable Lean 4.36.0, deferring compilation for all 170 modules made stock `leanir` fail on generated declarations, including an optimized `Equiv.refl` reference needed for `Matrix.of`. We kept each failing module on ordinary compilation and repeated stock validation. This left 73 modules with separate IR and 97 compiling normally. We rebuilt stock reference outputs separately for the original and selective profiles. The archive includes all 16 rounds of exclusions and the successful final preflight.

Changing that compiler setting itself changed the stock bytes of 198 files, including 73 IR files and 73 IR signatures. We compare each Fleet run with its own profile's stock inventory, covering the public, server and private oleans, ilean, IR, IR signature and generated C for each module. Stock Lake subsequently checks the freshness of the entire 6,408-job target closure.

| Four-node layout | Pair | Ordinary, 73 split | Pipelined, 73 split | Simultaneous import pairs on different hosts | Wall time with related compilers overlapping |
| --- | ---: | ---: | ---: | ---: | ---: |
| 4 slots per node | 1 | 154.74 s | 140.15 s | 12 | 27.31 s |
| 4 slots per node | 2 | 132.59 s | 148.22 s | 9 | 24.05 s |
| 8 slots per node | 1 | 136.72 s | 125.64 s | 11 | 22.32 s |
| 8 slots per node | 2 | 123.56 s | 125.00 s | 12 | 22.91 s |

With the project's original settings, Fleet rebuilt the same modules in **156.32 and 133.78 s** at 16 slots, and **121.52 and 137.72 s** at 32 slots. These controls bracket the scheduler pairs. They ran 170 elaborations and no separate IR jobs. The fastest single observation used the original profile with 32 slots. All twelve runs rebuilt on all four hosts, matched the corresponding stock reference on 1,190 files, and passed ordinary Lake freshness. Slurm charged 28.72 CPU-hours for the whole allocation, including preflight, tests, and time with unused slots.

![Paired ordinary and pipelined build times at 16 and 32 total slots](results/mathlib-phase-pairs-436.png)

In every pipelined run, 14 importers began checking before a direct dependency finished generating IR. In every ordinary run, zero did. Each scheduler finished earlier once at each slot count. Across all eight selective-profile traces, the longest chain in the fixed-duration direct-edge model ran through 14 matrix modules and ended at `Mathlib.LinearAlgebra.Matrix.Cartan.Realisation`. Releasing the candidate waits leaves that chain intact. Other modules can start earlier while the final target still waits for that chain. The measured time also includes queueing, setup, and publication.

[Run index, pins and stock exclusions](results/mathlib-phase-436.json) · [Checksummed compiler events, stock inventories, build logs and executed scripts](results/mathlib-phase-436.tar.gz). Verify the archive with `python3 scripts/analyze-lakefleet.py verify-package mathlib-phase-436.tar.gz`. After extraction, run `phase-study` on the contained directory to regenerate the profiles, critical chains and paired ratios.

### Reproduce or select another split set

Start on a CPU node with a built checkout of the pinned Mathlib revision and the pinned dependencies. Use a fresh study directory on shared storage. Preparation copies the dependency builds, selected artifacts, and compiler driver into a private workspace. The runner can then execute the full matrix in one allocation with at least eight CPUs per node.

```sh
LEV="$PWD/target/debug/lev"
"$LEV" --project "$MATHLIB" inspect imports --json > "$SHARED/imports.json"
python3 benchmarks/lakefleet/phase_scaling.py "$SHARED/study" --prepare-from "$MATHLIB" \
  --imports "$SHARED/imports.json" --lev "$LEV"
python3 benchmarks/lakefleet/phase_scaling.py "$SHARED/study" --slots 4 8
python3 scripts/analyze-lakefleet.py phase-study "$SHARED/study" > "$SHARED/summary.json"
python3 scripts/analyze-lakefleet.py phase-plot "$SHARED/study/study.json" "$SHARED/pairs.png"
```

For one trace, use `phases EVENTS.jsonl IMPORTS.json --headers HEADERS.jsonl`. The header reader uses Lean's own import parser. The profile counts direct consumers that started before their producer finished publishing IR, simultaneous compiler processes on different hosts, and the total wall time covered by those intervals. Several pairs can overlap during the same second. The profile counts that second once. It also reports observed process durations and the longest dependency chain in a direct-edge model. Setup, transitive promotion and finite-worker scheduling can extend real completion time beyond the modeled span.

All compiler timings use observations on the coordinator's clock. When Slurm puts the submitting process on a different host, `observation_window_end` records that the occupancy calculation ends at Lake's exit on the coordinator. The benchmark's outer wall timer always includes the return from Slurm.

Of the 73 stock-compatible deferred modules, 40 touch one of the 33 direct edges that the driver could release early on this workload. The other 33 produce an extra compiler invocation without such an edge in the measured graph. To test just the 40, save `.fixed_work_model.participating_deferred_modules` from a deferred trace's profile as a JSON array and pass it to the runner with `--defer-list FILE` in a new prepared study directory. Every target is still rebuilt and the new configuration gets its own stock reference. The measurements here used all 73.

## How much do the setup files cost to send?

The original-profile Fleet trace forwarded 145.59 MB of Lake setup data for 170 compiler actions. The selective profile forwarded about 212 MB for 243 actions. We replayed the same 170 modules' setup files from the pinned reference workspace over one persistent TCP connection between two CPU nodes. The files totaled 167.23 MB in that checkout because the setup records include workspace paths.

Across four alternating pairs, sending the original bytes and checking them at the receiver took a median **1.426 s**. Compressing each file with zlib level 1, sending it, decompressing it and checking the same bytes took **0.711 s**. The payload fell to **6.36 MB**. Median sender CPU time rose from 0.10 s to 0.70 s. The experiment excludes filesystem reads and compiler time. It measures one stream on this cluster. Fleet's production builds above use the original bytes. [Transport samples and all input digests](results/setup-transport-436.json)

```sh
srun --nodes=2 --ntasks=2 --ntasks-per-node=1 --cpus-per-task=1 --kill-on-bad-exit=1 \
  python3 benchmarks/lakefleet/setup_transport.py "$MATHLIB" "$SHARED/study/selection.json" "$SHARED/transport"
```
