# lev

Build and check large Lean projects. **Lakefleet** distributes a single Lake build across Slurm CPU nodes. After an edit, lev can explain what rebuilt, reuse external kernel verdicts, and show which cached artifacts your projects still use.

[Lakefleet guide](https://robertboy18.github.io/lev/lakefleet.html) · [Incremental checking](https://robertboy18.github.io/lev/checking.html) · [Command reference](https://robertboy18.github.io/lev/reference.html)

## Install

Install [Rust](https://rustup.rs/) and [elan](https://github.com/leanprover/elan), then run:

```sh
cargo install --git https://github.com/Robertboy18/lev --locked lev-cli
lev doctor
```

## Build on a CPU cluster

From a project checkout on shared storage, install its pinned toolchain and submit a build. Add your site's partition and account options to the submission.

```sh
elan toolchain install "$(cat lean-toolchain)"
sbatch --nodes=2 --ntasks-per-node=1 --cpus-per-task=8 --time=00:30:00 \
  --wrap='lev lakefleet build --jobs-per-node 4 --threads-per-job 2'
```

This requests eight CPUs on each of two nodes. Each worker can run four compiler processes with two Lean threads apiece. One Lake instance resolves imports, runs targets and records the traces. It sends ready `lean` and `leanir` actions to the workers. Native compilation, linking and custom build actions run on the coordinator node. The checkout, dependencies and toolchain must have the same absolute paths on every worker. Multi-node builds need Python 3 and a trusted network between compute nodes.

On Batteries, a two-node build took **66.7 s** versus **102.9 s** for stock Lake on one node, with four allocated CPUs per node. A separate four-node test completed 1,027 compiler actions for a generated executable.

Pass ordinary Lake targets after `--` or use `--trace` to see placement. For an evaluation pipeline, these commands can run in the same batch script:

```sh
lev lakefleet build --trace -- MyLibrary
lake --no-build build MyLibrary
```

Use `--step-retries 1` to restart an interrupted worker step once in the same allocation. Use `--action-timeout 600` for a ten-minute per-compiler budget. Slurm stops the peer ranks on worker loss, and a fresh Lake instance resumes from completed artifacts. A Lean error is returned without retrying the step.

The second command verifies that ordinary Lake considers the requested artifacts current. A warm build submits zero compiler actions. Wide import graphs offer the most parallel work. Deep import chains, filesystem latency and per-process memory limit how much a larger allocation can help. The [guide](https://robertboy18.github.io/lev/lakefleet.html) covers sizing, failure recovery and measured results.

## Explain a rebuild

```sh
lev inspect build --why Mathlib.Order.Basic -- Mathlib
lev inspect build --json
```

lev snapshots Lake's traces before and after the build it runs. It follows changes in a source file, its imports, build options or toolchain back to the module that started a rebuild.

## Check what changed

```sh
lev check --kernel official --kernel nanoda --jobs 16
lev check --no-build --json
```

lev exports per-module slices, runs external kernels and caches verdicts by content hash. After a proof edit it can reuse verdicts for unchanged slices. On a historical 20-commit Mathlib run, a typical edit rechecked one to seven slices in about 20 seconds of checking. Those measurements cover kernel checking. Lakefleet compilation timings are recorded separately in the guide.

An accept relies on lev's linker to establish that accepted slices compose. This differs from replaying the full environment with `lake check`. Exit codes are 0 for accept, 1 for reject, and 2 when a check could not finish. The [checking guide](https://robertboy18.github.io/lev/checking.html) describes the trust assumptions, checker compatibility and measurements.

## Maintain an installation

| Command | Use it to |
| --- | --- |
| `lev doctor` | Inspect the project toolchain, kernels, sandbox and cache locations. |
| `lev cache status` | Inventory lev's caches and the Lake caches used by registered projects. |
| `lev cache gc --lake` | Preview aged, unreferenced entries. Add `--apply` to delete the listed entries. |

Garbage collection uses registered projects to determine which artifacts to keep. Projects that share a cache and have never run through lev may have to rebuild collected entries.

## What Lake handles

Lev originally included package management, import minimization, remote-cache tools and a profiler. The [Lev 2.0 change](https://github.com/Robertboy18/lev/commit/21928a9) retired those commands as the workflows moved into Lake. Use `lake shake` for imports, `lake samply` for executable profiling, and `lake check` for full-environment checking. Lakefleet uses the project's Lake to schedule both elaboration and deferred IR compilation.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md) for Rust, exporter, compatibility and distributed tests, and [SECURITY.md](SECURITY.md) for the build and checking trust boundaries. The [agent skill](.agents/skills/lev/SKILL.md) describes the same workflows for coding agents.

Made by Robert Joseph George. lev is available under the [MIT License](LICENSE-MIT). The writer in [lean/export](lean/export) derives from LeanExport, under Apache-2.0.
