//! Compare a fresh parse and a retained parsed index on exactly the same export.
use std::path::PathBuf;
use std::time::Instant;

use anyhow::{Result, ensure};
use clap::Parser;
use lev::check::{self, Conclusion, KernelKind, Options, PreparedExport};

#[derive(Parser)]
struct Args {
    export: PathBuf,
    reference: PathBuf,
    cache: PathBuf,
    toolchain: PathBuf,
    #[arg(long, default_value_t = 4)]
    jobs: usize,
    #[arg(long)]
    only: Vec<String>,
}

fn main() -> Result<()> {
    let a = Args::parse();
    let mut options = Options::new(a.export, a.reference);
    options.cache = Some(a.cache);
    options.toolchain = Some(a.toolchain);
    options.jobs = a.jobs;
    options.only = a.only;
    options.kernels = vec![
        KernelKind::Official,
        KernelKind::Paranoid,
        KernelKind::Nanoda,
    ];
    // Prime the standard slice verdict cache identically for both paths.
    ensure!(
        check::run(&options)?.verdict == Conclusion::Accept,
        "prime failed"
    );
    let baseline = check::run(&options)?;
    let start = Instant::now();
    let snapshot = PreparedExport::open(&options.export, options.jobs)?;
    let prepare = start.elapsed().as_secs_f64();
    let retained = snapshot.check(&options)?;
    let signature = |report: &check::Report| -> Result<_> {
        let mut value = serde_json::to_value(report)?;
        value
            .as_object_mut()
            .expect("report object")
            .remove("timings");
        Ok(value)
    };
    ensure!(
        signature(&baseline)? == signature(&retained)?,
        "coverage or verdict differed"
    );
    println!(
        "{}",
        serde_json::to_string_pretty(&serde_json::json!({
            "export_digest": snapshot.digest(), "prepare_seconds": prepare,
            "fresh_parse": baseline.timings, "prepared": retained.timings,
            "modules": retained.checked_modules, "kernels": retained.kernels,
            "verdict": retained.verdict, "verdict_reuse": retained.slices,
            "slurm_job_id": std::env::var("SLURM_JOB_ID").ok(),
        }))?
    );
    Ok(())
}
