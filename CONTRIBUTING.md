# Contributing to lev

Thanks for taking an interest in lev! I started this project because I wanted a better way to work with large Lean developments, and I would love to see what other people need from the infrastructure as their own formalizations grow. If you have ideas about distributed compilation, faster checking, or just a workflow that is unnecessarily painful, feel free to open an issue. I am happy to discuss the idea even if you do not have a patch yet :)

## Getting a local development environment working

Lev is written mainly in Rust, with a Lean exporter. You can run most of the development tests without a cluster. If your checkout is on slow or shared storage, I suggest putting the Rust target directory on a local disk:

```bash
export CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-${TMPDIR:-/tmp}/lev-target}"
cargo fmt --all -- --check
cargo clippy --locked --all-targets --all-features -- -D warnings
cargo test --locked
```

The Rust tests are a good first step, but changes to the way we invoke Lake or interpret its artifacts should also be checked against real Lean toolchains:

```bash
LEV_MATRIX_VERSIONS="stable nightly" \
  LEV_BIN="$CARGO_TARGET_DIR/debug/lev" \
  scripts/test-lean-matrix.sh
```

`LEV_MATRIX_VERSIONS` accepts any whitespace-separated releases, RCs,
nightlies, or complete elan toolchain identifiers. The script has no built-in
release list. For each toolchain it creates a small library with `lake init`,
explains a first build and a rebuild after one edit, and runs `lev doctor`;
it finishes with the cache commands.

## How the repository is organized

```text
src/
|-- app/      One module per command: lakefleet, inspect_build, check, cache, doctor;
|             exporter builds and runs lev-export for check
|-- cache/    lev's project registry, the check caches, Lake's artifact cache
|-- check/    The checking engine: export reader, hashes, slices, slice
|             writer, kernels, verdict cache, linker
|-- cli/      Side-effect-free clap argument schema
|-- core/     Small filesystem, process, and output helpers
`-- project/  Project discovery, Lake manifests, traces, and build output
lean/export/  lev-export, the per-module exporter `lev check` builds
```

Keep command parsing in `cli/`, command behavior in `app/`, and file formats
in `cache/` or `project/`. `core/` must not depend on the other modules.
`check/` is the library behind `lev check` (`lev::check::run`); it knows
nothing about elan, Lake or lev's cache layout.

`lean/export` is a Lean package. lev embeds its `lakefile.toml` and
`LevExport.lean`, and an edit to either changes the key of the exporter
build, so the next `lev check` builds it again. To compare its output with
the toolchain's `leanexport`, run `lake build` there and then
`lake env sh test/run.sh DIR`.

lev runs Lean and Lake through elan the way `lake build` would run in the
project. Lakefleet installs two compiler launchers in its private session and uses Lake's CLI from the project toolchain. Every `--json` command goes
through `core::json_output::print`. Add its schema identifier to
`schemas/cli-envelope-v1.schema.json` and cover it with a CLI test.

## A few things to keep in mind when making changes

- Lakefleet creates its private session and workspace lock under `.lake`. Lake writes the build outputs. Outside lev's
  own cache only `lev cache gc --lake --apply` deletes, and only what it
  listed.
- Read Lake's files by the captions and layouts Lake writes. Report what lev
  cannot read instead of guessing.
- Add process-level tests for user-visible behavior. Keep the shared fixture
  in `tests/cli.rs` and the scenarios in `tests/cli/`. Tests must not open
  network connections or listen on ports. `tests/check.rs` runs `lev check`
  on a tiny Lake project with the real toolchain and skips itself when elan,
  that toolchain or `bwrap` is missing.
- Add focused unit tests for parsing and collection decisions.
- Run `scripts/test-lean-matrix.sh` after changing how lev reads Lake's
  output, traces, or cache.

## Testing distributed compilation

Install the toolchain named in `lean/export/lean-toolchain`. On Linux, run
`python3 scripts/test-lakefleet.py --lev "$CARGO_TARGET_DIR/debug/lev"`.
This uses real Lake, a Lean lakefile, two local compiler lanes and a native executable.
To test Slurm placement, run the same script in a batch allocation of at least
two CPU nodes and two CPUs per task, with `--slurm --scratch /path/to/shared/scratch`.
It checks both directions of cache reuse, edit invalidation, failure and recovery.

With real Slurm, add `--lose-worker --leaves 64` to terminate one test-owned worker after a completed module and check step recovery and trace reuse.

## What I would particularly like to explore next

I am especially interested in how large a Lean build we can distribute in practice, how much of external checking we can make incremental, and how we can give the composition of separately checked modules stronger formal guarantees. If your lab has a Slurm cluster or a large Lean library, reproducible experiments would be very useful. Please record the toolchain, target, allocation, filesystem and cache settings so that we can understand the results. Small correctness improvements and better documentation are equally welcome. I am happy to help work through these questions together.
