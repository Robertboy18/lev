//! Incremental external checking of Lean developments.
//!
//! [`run`] reads a `lev-export/1` directory, which holds one LeanExport
//! 3.1.0 file per module with only that module's own constants, and checks
//! every module as a self-contained slice with external kernels. In a slice,
//! imported theorems, opaques and definitions hidden by the module system
//! are axioms with the same name, universe parameters and type; every other
//! imported constant appears in full. Each verdict is cached under the
//! kernel's identity and the slice's canonical content hash, so a proof-only
//! edit rechecks the edited module and the importers that needed the closure
//! view, whose slices copy imported proofs. A linker then checks that the
//! per-module results compose.
//!
//! Components: `read` (export reader), `hash` (canonical hashes and
//! references), `statement` (what an axiom says), `slice` (views and slice
//! keys), `write` (slice files),
//! `kernel` (sandboxed kernel runs), `cache` (verdicts), `link` (rules L1-L8)
//! and `driver` (the run and its report).

mod cache;
mod driver;
#[cfg(test)]
mod fixture;
mod hash;
mod kernel;
mod link;
mod read;
mod slice;
mod statement;
mod write;

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::Duration;

use anyhow::Result;

pub use driver::{
    Attempt, Conclusion, Fallback, KernelReport, Lean, ModuleResult, Rejection, Report,
    SliceCounts, Timings, ViewCounts,
};
pub use kernel::{KernelKind, Verdict};
pub(crate) use kernel::{SMALL_PAGES, Sandbox, sandbox_args};
pub use link::{Assumption, Violation};
pub use slice::View;

/// What to check and how.
#[derive(Debug, Clone)]
pub struct Options {
    /// The `lev-export/1` directory to check.
    pub export: PathBuf,
    /// An export of the toolchain's own `Init`: a `lev-export/1` directory or
    /// a plain LeanExport file. Pinned constants, standard axioms and
    /// everything they depend on must match it.
    pub reference: PathBuf,
    /// Kernels that must all accept every module.
    pub kernels: Vec<KernelKind>,
    /// Toolchain root with the kernels in `bin/`. Defaults to the elan
    /// toolchain of the export's Lean version.
    pub toolchain: Option<PathBuf>,
    /// Kernel runs (and parsing threads) at once.
    pub jobs: usize,
    /// Verdict cache directory; `None` disables the cache.
    pub cache: Option<PathBuf>,
    /// Run kernels without the bwrap sandbox.
    pub no_sandbox: bool,
    /// Check only these modules and what their slices rely on: their
    /// imports and the owners of the constants they reference.
    pub only: Vec<String>,
    /// Time limit of one kernel run.
    pub timeout: Duration,
    /// Directory for slice files. Defaults to a temporary directory inside
    /// the cache, or in the system's temporary directory without a cache.
    pub work_dir: Option<PathBuf>,
    /// Axioms accepted besides the standard ones: each name with the hashes
    /// of the statements it may have ([`Assumption::statement`]).
    pub axioms: BTreeMap<String, Vec<String>>,
}

/// One job per CPU, at most 16.
pub fn default_jobs() -> usize {
    std::thread::available_parallelism()
        .map(usize::from)
        .unwrap_or(1)
        .min(16)
}

impl Options {
    /// The official kernel, sandboxed, no cache, up to 16 parallel runs.
    pub fn new(export: impl Into<PathBuf>, reference: impl Into<PathBuf>) -> Self {
        Self {
            export: export.into(),
            reference: reference.into(),
            kernels: vec![KernelKind::Official],
            toolchain: None,
            jobs: default_jobs(),
            cache: None,
            no_sandbox: false,
            only: Vec::new(),
            timeout: Duration::from_secs(3600),
            work_dir: None,
            axioms: BTreeMap::new(),
        }
    }
}

/// Check a development. The report's verdict is accept when every slice was
/// accepted and every linker rule holds, reject when a kernel rejected a
/// slice in every view or a rule failed, and unknown when nothing was
/// rejected but a kernel run ended in an error, a timeout or a decline.
/// Errors are reserved for unreadable inputs and setup failures.
pub fn run(options: &Options) -> Result<Report> {
    driver::run_prepared(options, None)
}

/// A parsed, Merkle-indexed export held by its owner in memory. Each check
/// compares the supplied export's entire content to the bytes originally parsed.
/// The caller owns the lifetime and can drop the handle to release its memory.
/// Use immutable export directories while checking.
pub struct PreparedExport {
    digest: String,
    data: Arc<(read::Development, hash::Index)>,
}

impl PreparedExport {
    /// Parse one lev-export directory and index every declaration once.
    pub fn open(path: &Path, jobs: usize) -> Result<Self> {
        let (dev, digest) = read::read_export_observed(path, jobs.max(1), true)?;
        let index = hash::index(&dev, jobs.max(1));
        Ok(Self {
            digest: digest.expect("digest requested for prepared export"),
            data: Arc::new((dev, index)),
        })
    }

    /// Identity of the manifest and every parsed module file, in manifest order.
    pub fn digest(&self) -> &str {
        &self.digest
    }

    /// Reuse parsing and indexing while applying the requested scope, reference,
    /// kernel identities, slice checks and linking policy for this invocation.
    pub fn check(&self, options: &Options) -> Result<Report> {
        driver::run_prepared(options, Some(self))
    }
}

/// Map `f` over `items` on up to `jobs` scoped threads, keeping input order.
pub(crate) fn parallel_map<T: Sync, R: Send>(
    items: &[T],
    jobs: usize,
    f: impl Fn(usize, &T) -> R + Sync,
) -> Vec<R> {
    let jobs = jobs.clamp(1, items.len().max(1));
    if jobs == 1 {
        return items
            .iter()
            .enumerate()
            .map(|(i, item)| f(i, item))
            .collect();
    }
    let next = AtomicUsize::new(0);
    let mut results: Vec<(usize, R)> = std::thread::scope(|scope| {
        let workers: Vec<_> = (0..jobs)
            .map(|_| {
                scope.spawn(|| {
                    let mut out = Vec::new();
                    loop {
                        let index = next.fetch_add(1, Ordering::Relaxed);
                        let Some(item) = items.get(index) else {
                            break;
                        };
                        out.push((index, f(index, item)));
                    }
                    out
                })
            })
            .collect();
        workers
            .into_iter()
            .flat_map(|worker| {
                worker
                    .join()
                    .unwrap_or_else(|panic| std::panic::resume_unwind(panic))
            })
            .collect()
    });
    results.sort_by_key(|(index, _)| *index);
    results.into_iter().map(|(_, result)| result).collect()
}
