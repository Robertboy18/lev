<h1><img src="docs/favicon.svg" width="30" height="30" alt=""> lev: Distributed builds and verification for Lean</h1>

[Documentation](https://robertboy18.github.io/lev/) · [Distributed builds](https://robertboy18.github.io/lev/lakefleet.html) · [Incremental checking](https://robertboy18.github.io/lev/checking.html) · [Command reference](https://robertboy18.github.io/lev/reference.html)

## Motivation

A lot of the recent work on AI and Lean has focused on how to generate proofs. As we start formalizing entire areas of mathematics, verifying numerical algorithms and software, and developing agents that can work on large formal libraries, I think we also need to pay more attention to the infrastructure that makes formalization possible at scale.

Suppose we have a Lean library with thousands of modules and an agent proposes a change to one of them. We need to elaborate the affected modules, rebuild their downstream dependencies where necessary, and potentially replay the resulting declarations with an external kernel. Even if generating the change is cheap, obtaining feedback on it may not be. This becomes particularly important when we want to evaluate many candidate changes to the same library.

Lev was inspired by [uv](https://docs.astral.sh/uv/), Python's fast, unified package and project manager. I wanted a similarly convenient experience for working with large Lean developments: a single tool for building, inspecting, checking and managing artifacts, without replacing Lake's package management or changing the project format.

There are two fairly natural questions:

- Can we use more than one machine to build a single Lean development, without replacing Lake or changing the project?
- When we change a proof, can we avoid repeating the parts of external verification whose inputs have not changed?

Lev is an attempt to address both. **Lakefleet** distributes compiler actions across Slurm CPU nodes. **Incremental checking** exports declarations into per-module slices, checks them with external kernels, and reuses verdicts when the checking inputs are identical. The two workflows are complementary: a distributed build is not itself a distributed kernel check, and a current Lake artifact is not the same thing as an independent verification result.

## Installation

Install [Rust](https://rustup.rs/) and [elan](https://github.com/leanprover/elan), then run:

```sh
cargo install --git https://github.com/Robertboy18/lev --locked lev-cli
lev doctor
```

Lev is a standalone executable, not a Lean package dependency. Install it once in your user account and use it in any compatible Lake project without modifying its lakefile. Lev works alongside the toolchain already pinned by your project. External checking uses bubblewrap on Linux by default. Multi-node Lakefleet builds require Linux, Python 3, GNU coreutils, shared storage and a trusted compute network.

## Distributed builds with Lakefleet

LakeFleet is a Lake-native distributed Lean build system for Slurm. It exposes **module-level parallelism** within a single Lake build. Suppose two modules both import a common library. Once Lake has built their imports, persistent workers on different CPU nodes can elaborate the two modules at the same time. Lake still decides what is current and which actions are ready. LakeFleet distributes eligible Lean compilation and deferred IR work.

```mermaid
flowchart TD
    A["Lake: dependency graph and traces"] --> B["Lakefleet coordinator"]
    A --> L["Native compilation and linking (local)"]
    B --> C["Node 1: compiler slots"]
    B --> D["Node 2: compiler slots"]
    B --> E["Node N: compiler slots"]
    C --> F["Shared checkout and Lake artifacts"]
    D --> F
    E --> F
    L --> F
    F --> G["Ordinary Lake can reuse artifacts"]
```

Slurm starts a persistent worker task on each selected node. The workers run ready `lean` and `leanir` actions, while native compilation, linking and custom Lakefile jobs remain on the coordinator. The checkout, dependencies and toolchain must be visible at the same absolute paths on all workers.

A lab with a compatible Slurm CPU cluster can install lev in a shared home directory and use it in existing projects. No GPUs or special Lake package configuration are required. Make sure the executable and toolchain are visible to each node, and follow your cluster's account, partition, memory and network policies. The [Slurm submission manual](https://slurm.schedmd.com/sbatch.html) describes the allocation flags.

From a project on shared storage:

```sh
elan toolchain install "$(cat lean-toolchain)"
sbatch --nodes=2 --ntasks-per-node=1 --cpus-per-task=8 --time=00:30:00 \
  --wrap='lev lakefleet build --jobs-per-node 4 --threads-per-job 2'
```

This requests eight CPUs on each node, with four compiler slots and two threads per compiler. Add your site's partition, account and memory options as needed. For memory-heavy modules, it is often better to reduce the number of concurrent processes rather than fill every CPU.

Within the same allocation, we can build a particular target and then ask ordinary Lake whether its artifacts are current:

```sh
lev lakefleet build --trace -- MyLibrary
lake --no-build build MyLibrary
```

The ambition is to make very large CPU allocations useful for building formal libraries. For example, 32 nodes with eight slots and four threads per slot would request 256 compiler slots and 1,024 CPUs. This is a hypothetical configuration, not a measured result; the reported experiments extend to four nodes.

A wide import graph provides more opportunities for parallelism than a deep sequential chain. In an idealized dependency DAG with total work $W$, critical-path duration $S$ and $P$ identical slots, the makespan satisfies $T_P \geq \max(W/P,S)$. Memory requirements, storage contention, communication and coordinator work also affect scaling. See the [Lakefleet guide](https://robertboy18.github.io/lev/lakefleet.html) for the architecture, an allocation worksheet and recovery details, including `--step-retries 1` and `--action-timeout 600`.

### Overlapping compilation across an import

On the stable 4.36 release, `--pipeline-imports` can start checking B after A publishes its public interface, while another slot generates A’s intermediate representation. This applies to ordinary module imports when the project enables deferred compilation. Meta imports, `import all`, and native plugins keep their required dependencies. If A’s code generation later fails, the build fails even if B already finished.

```sh
lev lakefleet build --pipeline-imports --native-driver -- MyLibrary
lake --no-build build MyLibrary
```

The two flags are independent. `--native-driver` compiles and caches the coordinator on its first use. Existing invocations keep the project’s normal Lake scheduler. In a four-node rebuild of 170 Mathlib modules, the pipeline started 14 importers early in every run. At both 16 and 32 slots, each policy won one of two paired comparisons. All 1,190 compiler outputs matched stock for the same configuration. [Timings, limiting import chain and reproduction](benchmarks/lakefleet/IMPORT_PIPELINING.md#a-four-node-rebuild-on-mathlib)

### Mathlib on one node and four nodes

We cold-built the full Mathlib library with sixteen allocated CPUs. Stock Lake on one node took 46 min 51 s. Lakefleet took 46 min 48 s on one node and 46 min 27 s on four nodes with four CPUs each. All three completed 18,249 Lake jobs and passed ordinary Lake’s freshness check. Each layout ran once. The small difference shows comparable wall time for these allocations. [Measurements and artifact comparison](https://robertboy18.github.io/lev/lakefleet.html#stable-mathlib)

When the cluster gives us more CPUs, the question changes. In a repeated cold build of Batteries and its native linter, LakeFleet took a median **132.7 s on 1 × 4 CPUs**, **87.9 s on 2 × 4**, and **57.8 s on 4 × 4**. Each configuration ran three times with the same binary and CPU model. Four machines gave one build access to sixteen compiler slots and finished **2.30× faster** than the four-slot run. [Individual timings and allocation costs](benchmarks/lakefleet/results/batteries-fixed-scaling.json)

### Reproducing the stable Batteries build

The benchmark runner pins the project and dependency commits, records the compiler binaries, and keeps each run's build log, action trace and correctness receipts. On Batteries, four total CPUs built the library and its native linter in 131.6 seconds with stock Lake, 155.9 seconds with one-node Lakefleet, and 166.4 seconds with two-node Lakefleet. Both workers compiled modules in the two-node run. All nine cold, warm and incremental trials subsequently passed ordinary Lake freshness and the Batteries test driver. Each configuration ran once. [Reproduction instructions and raw evidence](benchmarks/lakefleet/README.md)

### Initial experiments

| Workload | Configuration | Wall time |
| --- | --- | ---: |
| Batteries, cold build | Stock Lake, one node, four CPUs | 102.9 s |
| Same target, cold build | Lakefleet, two nodes, four CPUs per node | 66.7 s |

The exact Batteries revision and toolchain are recorded in the [benchmark documentation](https://robertboy18.github.io/lev/lakefleet.html#measurements). This was one paired trial on shared NFS with the same checkout, pinned toolchain and artifact-cache settings (disabled). The two-node run achieved a 1.54× wall-clock speedup (102.9 / 66.7), and all 1,309 compared compiled Lean, IR and generated C files were byte-identical. Ordinary Lake considered all 376 build jobs current; a warm Lakefleet run launched zero compiler actions. In a separate generated executable experiment, four nodes completed 1,027 elaboration and deferred IR actions. These are initial experiments rather than a claim about scaling every Lean workload.

On the compact GRH proof, two ways of using eight CPUs finished within four seconds of each other. Stock Lake on one node took 108 min 21 s, and Lakefleet on two four-CPU nodes took 108 min 25 s. Giving Lakefleet four eight-CPU nodes reduced the build to 47 min 29 s. The [compact GRH experiment](https://robertboy18.github.io/lev/lakefleet.html#grh-build) reports the five configurations and the comparison with the independently published proof export.

## Incremental external checking

Elaboration translates source syntax, runs tactics and constructs a term $t$ of the stated type $T$. The kernel then checks the judgment $\Gamma \vdash t : T$ in the environment $\Gamma$. Independent kernel replay checks the exported declarations rather than running tactic search again. This distinction is why a proof-only edit may change build traces without changing all downstream kernel-check inputs.

Suppose module B uses a theorem proved in module A. If we replace the proof in A while keeping the theorem's type unchanged, it is possible that B's checking context is unchanged. If we change the theorem's statement, or a definition that B needs to unfold, then B may need to be checked again.

```sh
lev check --kernel official --kernel nanoda --jobs 16
lev check --no-build --json
```

For example, in module `Demo.A`:

```lean
namespace Demo

-- Both proofs establish the same statement.
theorem add_swap (a b : Nat) : a + b = b + a := by
  -- Use the existing commutativity theorem.
  exact Nat.add_comm a b

end Demo
```

And in module `Demo.B`:

```lean
import Demo.A

namespace Demo

-- Reuse the theorem from module A without proving it again.
theorem swap_zero (n : Nat) : n + 0 = 0 + n := by
  exact add_swap n 0

end Demo
```

If both modules are imported by the library target, build and check them. Now replace the proof of `add_swap` with `rw [Nat.add_comm a b]` and repeat. An importer that sees only the imported theorem type may keep its checking key, even if Lake rebuilds it. Exact slice counts depend on the checking view and toolchain.

Lev exports the project's declarations into per-module slices and checks those slices with the selected external kernels. In smaller views, imported theorems and opaques are represented by axioms of the corresponding types. The checker falls back to larger views when necessary. Each verdict is keyed by the content of the slice and the identity of the kernel; a linker checks that the accepted slices compose, including the ownership and agreement of declarations and the allowed axioms.

On Mathlib (11,136 modules), a historical sequence of 20 commits typically required one to seven slices to be rechecked, taking about 19–21 seconds of checking. These times exclude export, which currently runs over the entire import closure on each invocation. The [checking guide](https://robertboy18.github.io/lev/checking.html) gives the experimental setup, cold and warm measurements, and the precise composition rules.

An important distinction: the composition condition is implemented in lev's linker, not yet established by a machine-checked theorem. An acceptance by lev therefore has a different trust boundary from replaying the full environment with `lake check`. Verdict caches must also be protected against untrusted writes. Exit status 0 indicates acceptance, 1 rejection, and 2 an incomplete check (including a timeout).

The compact GRH formalization gives us a way to measure full-environment checking on a fixed input. On one Resnick CPU node, con-ron checked the 204,583-declaration export in 15 min 07 s with one CPU and 2 min 53 s with eight. Con-leche took 36 min 58 s and 7 min 58 s respectively. Both ran in verified mode. The [verification guide](https://robertboy18.github.io/lev/checking.html#grh-kernels) records the proof revision, what the timers include, and how the exports relate to the five challenged statements.

## Understanding rebuilds

When a small edit causes a much larger rebuild than expected, the first question is often which inputs actually changed.

```sh
lev inspect build --why Mathlib.Order.Basic -- Mathlib
lev inspect build --json
```

Lev snapshots Lake's traces before and after a real build. It follows changes in source files, imports, options and the toolchain back to the modules that initiated the rebuild. The report describes the build it just ran; it cannot reconstruct an earlier build after Lake has overwritten its traces.

## Managing caches

| Command | Purpose |
| --- | --- |
| `lev doctor` | Inspect the toolchain, kernels, sandbox and cache locations. |
| `lev cache status` | Inventory lev's caches and Lake caches used by registered projects. |
| `lev cache gc --lake` | Preview aged, unreferenced entries. Add `--apply` only after reviewing the plan. |

Compiled artifacts and kernel verdicts are different forms of reuse. A cache shared by several projects needs to account for all of them; projects that have never registered with lev may have to rebuild collected artifacts.

## Relationship to Lake

Lev is intended to complement Lake, not replace it. Package management, dependency resolution and normal artifact tracking belong in Lake. The [Lev 2.0 change](https://github.com/Robertboy18/lev/commit/21928a9) retired several earlier commands as their workflows moved into Lake. Use `lake shake` for imports, `lake samply` for executable profiling and `lake check` for full-environment checking.

For an automated workflow in a Slurm allocation, the three stages can be run separately:

```sh
lev lakefleet build
lake --no-build build
lev check --no-build --kernel official --json
```

The first distributes compilation, the second tests artifact reuse, and the third independently checks exported declarations using local parallelism and cached verdicts.

## Related tools

[uv](https://docs.astral.sh/uv/) inspired the unified CLI experience. [Icecream](https://github.com/icecc/icecream) and [distcc](https://www.distcc.org/man/distcc_1.html) distribute conventional compiler invocations. [Dask-jobqueue](https://jobqueue.dask.org/en/stable/) illustrates how a distributed worker runtime can use existing HPC schedulers such as Slurm. Lakefleet differs in its focus on Lean compiler actions within a single Lake build; it is not a general distributed executor.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md) for Rust, exporter, compatibility and distributed tests, [SECURITY.md](SECURITY.md) for the build and checking trust boundaries, and the [agent skill](.agents/skills/lev/SKILL.md) for using lev in automated Lean workflows.

If you are working on a large formalization or have access to a CPU cluster, I would be particularly interested in hearing what works and what does not. I am happy to discuss ideas, help reproduce experiments, and work towards stronger verification guarantees together :)

Developed by Robert Joseph George. Lev is available under the [MIT License](LICENSE-MIT). The writer in [lean/export](lean/export) derives from LeanExport, under Apache-2.0.
