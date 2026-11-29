//! Launch one Slurm task per node. Rank zero drives a single Lake build.
use anyhow::Result;

use super::AppContext;
use crate::cli::FleetBuildArgs;

const DRIVER: &str = include_str!("../../lean/lakefleet/Build.lean");
const PIPELINE_TOOLCHAIN: &str = include_str!("../../benchmarks/lakefleet/lean-toolchain");
const PIPELINE_DRIVER: &str = include_str!("../../lean/lakefleet/Pipeline.lean");
const WORKER: &str = include_str!("../../lean/lakefleet/fleet.py");

pub(super) fn runtime(json: bool) -> Result<i32> {
    use crate::core::json_output::{self, schema};
    let driver_sha256 = crate::cache::digest(DRIVER.as_bytes());
    let pipeline_driver_sha256 = crate::cache::digest(PIPELINE_DRIVER.as_bytes());
    let worker_sha256 = crate::cache::digest(WORKER.as_bytes());
    if json {
        json_output::print(
            schema::FLEET_RUNTIME,
            &serde_json::json!({
                "lev_version": env!("CARGO_PKG_VERSION"), "driver_sha256": driver_sha256,
                "worker_sha256": worker_sha256, "pipeline_driver_sha256": pipeline_driver_sha256,
                "pipeline_toolchain": PIPELINE_TOOLCHAIN.trim(),
            }),
        )?;
    } else {
        println!(
            "Lake driver SHA-256  {driver_sha256}\nPipeline driver SHA-256  {pipeline_driver_sha256}\nWorker SHA-256       {worker_sha256}"
        );
    }
    Ok(0)
}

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
    let mut jobs = args.jobs_per_node.map_or(cpus / threads, |n| n.get());
    ensure!(
        jobs > 0 && jobs <= cpus / threads,
        "compiler slots × threads must fit the {cpus} CPUs per task"
    );

    if let Some(per_job) = args.memory_per_job_mib {
        let memory = match env::var("SLURM_MEM_PER_NODE") {
            Ok(value) => value.parse::<u64>()?,
            Err(_) => {
                let per_cpu = env::var("SLURM_MEM_PER_CPU")
                    .context("memory admission requires Slurm --mem or --mem-per-cpu")?
                    .parse::<u64>()?;
                per_cpu
                    .checked_mul(u64::from(cpus))
                    .context("Slurm memory limit overflow")?
            }
        };
        ensure!(
            memory > 0,
            "memory admission requires a finite Slurm memory limit"
        );
        let slots =
            memory.saturating_sub(u64::from(args.memory_reserve_mib)) / u64::from(per_job.get());
        jobs = jobs.min(u32::try_from(slots).unwrap_or(u32::MAX));
        ensure!(
            jobs > 0,
            "no compiler slot fits the requested Slurm memory budget"
        );
    }
    let project = context.project()?;
    let toolchain = context.toolchain_root(&project.toolchain)?;
    if args.pipeline_imports || args.native_driver {
        let version = Command::new(toolchain.join("bin/lean"))
            .arg("--version")
            .output()?;
        let pinned = PIPELINE_TOOLCHAIN.trim();
        let release = pinned
            .strip_prefix("leanprover/lean4:v")
            .context("invalid embedded LakeFleet toolchain pin")?;
        ensure!(
            version.status.success()
                && String::from_utf8_lossy(&version.stdout)
                    .starts_with(&format!("Lean (version {release},")),
            "the selected Lake driver option requires {pinned}"
        );
    }
    let driver = if args.pipeline_imports {
        PIPELINE_DRIVER
    } else {
        DRIVER
    };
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
    let events = if let Some(path) = &args.events {
        let path = std::path::absolute(path)?;
        fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&path)
            .with_context(|| format!("could not create a new event log at {}", path.display()))?;
        Some(path)
    } else {
        None
    };
    let mut input_generation = None;
    let mut run_id = env::var_os("LEV_FLEET_RUN_ID");
    let mut retries_left = args.step_retries;
    loop {
        let session = tempfile::Builder::new()
            .prefix("lev-lakefleet-")
            .permissions(fs::Permissions::from_mode(0o700))
            .tempdir_in(&lake_dir)?;
        let dir = session.path();
        let run_id =
            run_id.get_or_insert_with(|| session.path().file_name().unwrap_or_default().into());
        fs::write(dir.join("Build.lean"), driver)?;
        let worker = dir.join("fleet.py");
        fs::write(&worker, WORKER)?;
        fs::set_permissions(&worker, fs::Permissions::from_mode(0o700))?;
        for name in ["lean", "leanir"] {
            std::os::unix::fs::symlink("fleet.py", dir.join(name))?;
        }
        let snapshot = || -> Result<Vec<u8>> {
            let result = Command::new("python3")
                .arg("-I")
                .arg(&worker)
                .arg("snapshot")
                .args(&args.guard_input)
                .current_dir(&project.root)
                .output()
                .context("could not inspect guarded inputs")?;
            ensure!(
                result.status.success(),
                "guarded input inspection failed: {}",
                String::from_utf8_lossy(&result.stderr).trim()
            );
            Ok(result.stdout)
        };
        if args.guard_inputs {
            let actual = snapshot()?;
            ensure!(
                input_generation.get_or_insert_with(|| actual.clone()) == &actual,
                "guarded inputs changed between Slurm attempts"
            );
        }
        let generation = env::var_os("LEV_FLEET_GENERATION").or_else(|| {
            input_generation
                .as_ref()
                .map(|snapshot| std::ffi::OsString::from(String::from_utf8_lossy(snapshot).trim()))
        });
        let mut step = Command::new("srun");
        if args.native_driver {
            step.env(
                "LEV_FLEET_NATIVE_CACHE",
                context.cache.root.join("lakefleet-drivers-v1"),
            );
        } else {
            step.env_remove("LEV_FLEET_NATIVE_CACHE");
        }
        step.envs(
            generation
                .as_ref()
                .map(|value| ("LEV_FLEET_GENERATION", value)),
        );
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
        if let Some(path) = &events {
            step.env("LEV_FLEET_EVENTS", path)
                .env("LEV_FLEET_RUN_ID", &*run_id);
        } else {
            step.env_remove("LEV_FLEET_EVENTS");
        }
        context.detail(crate::core::process::describe(&step));
        let status = step.status().context("could not start srun")?;
        let code = exit_code(status);
        if let Some(path) = &events {
            let finalized = Command::new("python3")
                .arg("-I")
                .arg(&worker)
                .envs(
                    generation
                        .as_ref()
                        .map(|value| ("LEV_FLEET_GENERATION", value)),
                )
                .arg("finish-events")
                .arg(path)
                .arg(code.to_string())
                .env("LEV_FLEET_RUN_ID", &*run_id)
                .status()?;
            ensure!(
                finalized.success(),
                "could not finalize the Lakefleet event stream"
            );
        }
        if args.guard_inputs {
            ensure!(
                Some(snapshot()?) == input_generation,
                "guarded inputs changed during the build"
            );
        }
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
