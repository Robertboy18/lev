//! Launch one Slurm task per node. Rank zero drives a single Lake build.
use anyhow::Result;

use super::AppContext;
use crate::cli::FleetBuildArgs;

#[cfg(not(target_os = "linux"))]
pub(super) fn run(_: &AppContext, _: FleetBuildArgs) -> Result<i32> {
    anyhow::bail!("Lakefleet requires a Linux Slurm allocation")
}

#[cfg(target_os = "linux")]
pub(super) fn run(context: &AppContext, args: FleetBuildArgs) -> Result<i32> {
    use std::{env, fs, os::unix::fs::PermissionsExt, process::Command};

    use anyhow::{Context, ensure};
    use fs2::FileExt;

    use crate::{
        cache::registry,
        core::{lock, process::exit_code},
    };

    ensure!(
        env::var_os("SLURM_JOB_ID").is_some(),
        "run lev lakefleet build inside salloc or sbatch"
    );
    let allocated = env::var("SLURM_JOB_NUM_NODES")
        .or_else(|_| env::var("SLURM_NNODES"))
        .context("missing Slurm node count")?
        .parse::<u32>()?;
    let nodes = args.nodes.map_or(allocated, |n| n.get());
    ensure!(
        nodes > 0 && nodes <= allocated,
        "requested {nodes} nodes from a {allocated}-node allocation"
    );
    let cpus: u32 = env::var("SLURM_CPUS_PER_TASK")
        .unwrap_or_else(|_| "1".into())
        .parse()?;
    let threads = args.threads_per_job.get();
    let jobs = args.jobs_per_node.map_or(cpus / threads, |n| n.get());
    ensure!(
        jobs > 0 && jobs <= cpus / threads,
        "compiler slots × threads must fit the {cpus} CPUs per task"
    );

    let project = context.project()?;
    let toolchain = context.toolchain_root(&project.toolchain)?;
    let cache = context.lake_cache(&project)?.path;
    let _cache_lock = lock::shared(&context.cache.lake_lock_path(&cache))?;
    let lake_dir = project.root.join(".lake");
    fs::create_dir_all(&lake_dir)?;
    let build_lock = fs::OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(lake_dir.join("lev-lakefleet.lock"))?;
    FileExt::try_lock_exclusive(&build_lock)
        .context("could not lock the workspace for Lakefleet")?;
    registry::record(&context.cache, &project, Some(&cache))?;

    context.info(format!("Lakefleet: {nodes} node(s), {jobs} compiler slot(s) per node, {threads} thread(s) per compiler"));
    let mut retries_left = args.step_retries;
    loop {
        let session = tempfile::Builder::new()
            .prefix("lev-lakefleet-")
            .permissions(fs::Permissions::from_mode(0o700))
            .tempdir_in(&lake_dir)?;
        let dir = session.path();
        fs::write(
            dir.join("Build.lean"),
            include_str!("../../lean/lakefleet/Build.lean"),
        )?;
        let worker = dir.join("fleet.py");
        fs::write(&worker, include_str!("../../lean/lakefleet/fleet.py"))?;
        fs::set_permissions(&worker, fs::Permissions::from_mode(0o700))?;
        for name in ["lean", "leanir"] {
            std::os::unix::fs::symlink("fleet.py", dir.join(name))?;
        }
        let mut step = Command::new("srun");
        step.current_dir(&project.root)
            .args([
                "--exact",
                "--kill-on-bad-exit=1",
                "--cpu-bind=cores",
                "--export=ALL",
                "--ntasks-per-node=1",
            ])
            .arg(format!("--nodes={nodes}"))
            .arg(format!("--ntasks={nodes}"))
            .arg(format!("--cpus-per-task={}", jobs * threads))
            .arg("python3")
            .arg("-I")
            .arg(&worker)
            .arg(&toolchain)
            .arg(jobs.to_string())
            .arg(threads.to_string())
            .args(&args.args)
            .env(
                "LEV_FLEET_TIMEOUT",
                args.action_timeout.map_or(0, |n| n.get()).to_string(),
            )
            .env("LEV_FLEET_TRACE", if args.trace { "1" } else { "0" })
            .env("LEV_FLEET_QUIET", if context.quiet { "1" } else { "0" });
        context.detail(crate::core::process::describe(&step));
        let status = step.status().context("could not start srun")?;
        let code = exit_code(status);
        if status.success()
            || retries_left == 0
            || code == 130
            || status.code().is_none()
            || !dir.join("started").try_exists()?
            || dir.join("finished").try_exists()?
        {
            return Ok(code);
        }
        retries_left -= 1;
        context.info(format!("worker step interrupted; restarting from Lake traces ({retries_left} retries left after this restart)"));
    }
}
