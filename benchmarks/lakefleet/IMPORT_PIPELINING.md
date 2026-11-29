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

## Measurement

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

The production path still uses Lake's dependency jobs. A general implementation needs equivalent outputs for mixed and transitive imports, plugins, generated inputs, native builds and editor setup. It must bind early outputs to the same source generation and propagate a required producer failure to the final target even if some consumers have already finished.
