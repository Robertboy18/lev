# Security and trust boundaries

One of the reasons I care about formal verification is that I want us to be precise about what we are trusting. Lev makes building and checking large projects more practical, but that does not mean every part of the surrounding infrastructure is formally verified. This page describes the current assumptions and where there is still work to do.

## Reporting a security issue

Report security-sensitive issues through a
[private security advisory](https://github.com/robertboy18/lev/security/advisories/new).
Do not publish credentials, private repository URLs, or exploit details in a
public issue.

## What happens when we build a project?

Lev runs elan, Lean, Lake, Git, and bwrap. `lev inspect build` and
`lev check` run `lake build`, which executes the project's Lakefile and the
code of every dependency with the user's permissions, so a project and its
dependencies must be treated as executable code. lev is not a sandbox for
builds.

## Distributed builds

Lakefleet executes the same trusted project on every allocated node. Its temporary session below `.lake` is private to the user. Workers authenticate using a random per-build key and exchange compiler requests over the cluster network. Traffic is unencrypted. Use a trusted compute fabric and protect the shared checkout and toolchain.

## External checking

After the build, `lev check` runs Lake's queries, lev-export and the kernels
in a bwrap sandbox: `/` read-only, home directories and scratch space
covered, the toolchain and the project bound read-only, only the export
directory writable, a cleared environment, and no network. `--no-sandbox`
turns that off and `--no-build` skips the unsandboxed build. There are two additional trust assumptions worth highlighting. First, cached verdicts are trusted: anyone who can write to lev's cache directory can plant a verdict. Second, the composition of independently checked slices is decided by lev's linker, which is not yet formally verified. We should not confuse this with the guarantee of a full-environment check. A machine-checked composition theorem is something I would particularly like to work towards.

## Cache collection

`lev cache gc --apply` deletes files in lev's own cache directory, and with
`--lake` also in Lake's artifact caches, and only the files it listed. It
counts a registered project as the only evidence that a Lake entry is in
use, so Lake builds of other projects on the same cache may have to rebuild
what it removed. It skips a Lake cache whose references it cannot read in
full. Report any way to make it delete a file outside those directories
privately.

## Releases

Release installers verify SHA-256 files downloaded from the same GitHub
release as the executable. This detects corruption and mismatched assets but
is not an independent signing authority; release security still depends on
TLS and control of the configured GitHub repository.

If you see a gap in the trust model or have ideas for reducing the trusted computing base, I would be very happy to hear about them. For a potential vulnerability, please use the private reporting channel above; for research questions and non-sensitive improvements, an ordinary GitHub issue is fine.
