//! Distributed build settings. Slurm owns the allocation and Lake owns targets.
use std::ffi::OsString;
use std::num::NonZeroU32;

use clap::{Args, Subcommand};

#[derive(Debug, Args)]
pub struct LakefleetArgs {
    #[command(subcommand)]
    pub command: LakefleetCommand,
}

#[derive(Debug, Subcommand)]
pub enum LakefleetCommand {
    /// Build Lake targets on the CPU nodes of the current Slurm allocation.
    Build(FleetBuildArgs),
    /// Identify the worker and Lake integration embedded in this executable.
    Runtime {
        /// Print the versioned machine-readable record.
        #[arg(long)]
        json: bool,
    },
}

#[derive(Debug, Args)]
pub struct FleetBuildArgs {
    /// Number of nodes to use (default: all allocated nodes).
    #[arg(long)]
    pub nodes: Option<NonZeroU32>,
    /// Concurrent compiler processes per node (default: allocated CPUs divided by threads).
    #[arg(long)]
    pub jobs_per_node: Option<NonZeroU32>,
    /// Lean threads per compiler process.
    #[arg(long, default_value = "1")]
    pub threads_per_job: NonZeroU32,
    /// Compile and cache the coordinator driver for repeated builds on the pinned stable toolchain.
    #[arg(long)]
    pub native_driver: bool,
    /// Overlap deferred code generation with eligible batch imports on the pinned stable toolchain.
    #[arg(long)]
    pub pipeline_imports: bool,
    /// Restart an interrupted Slurm step this many times in the same allocation.
    #[arg(long, default_value = "0")]
    pub step_retries: u8,
    /// Wall-clock limit in seconds for each compiler action.
    #[arg(long)]
    pub action_timeout: Option<NonZeroU32>,
    /// Reject changes to Git working trees and declared extra inputs during this build.
    #[arg(long)]
    pub guard_inputs: bool,
    /// Additional input file to guard, including ignored generated inputs. Repeatable.
    #[arg(long, requires = "guard_inputs")]
    pub guard_input: Vec<std::path::PathBuf>,
    /// Write a new coordinator-observed JSONL event stream to this path.
    #[arg(long)]
    pub events: Option<std::path::PathBuf>,
    /// Reserve this much Slurm memory per compiler slot, in MiB.
    #[arg(long)]
    pub memory_per_job_mib: Option<NonZeroU32>,
    /// Leave this much Slurm memory per node for Lake, native work and the OS.
    #[arg(long, default_value_t = 0, requires = "memory_per_job_mib")]
    pub memory_reserve_mib: u32,
    /// Log the node, compiler and arguments of each dispatched action.
    #[arg(long)]
    pub trace: bool,
    /// Lake targets, or Lake options and targets following --.
    #[arg(value_name = "LAKE_ARGS", trailing_var_arg = true)]
    pub args: Vec<OsString>,
}
