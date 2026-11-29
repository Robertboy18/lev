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

The archived four-node Mathlib run dispatched 9,117 `lean` actions and zero separate `leanir` actions. Measuring this opportunity on that workload requires enabling deferred compilation for eligible modules and charging its overhead. A full-build comparison needs stock Lake and the modified scheduler with the same setting on both one and multiple nodes, plus the original unmodified configuration. [Mathlib run](results/mathlib-16.json)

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
