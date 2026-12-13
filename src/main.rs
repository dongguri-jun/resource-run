//! macOS heavy-job admission CLI.
#[cfg(not(target_os = "macos"))]
compile_error!("resource-run requires macOS");

mod clock;
mod diagnostics;
mod domain;
mod events;
mod history;
mod legacy;
mod metrics;
mod queue;
mod runner;
mod slot;
mod state;

use clap::{Parser, Subcommand};
use std::{env, ffi::OsString, io, path::PathBuf, process::ExitCode};

#[derive(Parser)]
#[command(
    name = "resource",
    version,
    about = "Inspect Mac pressure and serialize heavy commands."
)]
struct Cli {
    #[command(subcommand)]
    command: Action,
}

#[derive(Subcommand)]
enum Action {
    /// Print a read-only resource snapshot.
    Status {
        #[arg(long)]
        json: bool,
        /// Skip sampling swap activity.
        #[arg(long)]
        fast: bool,
    },
    /// Summarize recorded runs without changing history.
    History {
        #[arg(long)]
        json: bool,
        #[arg(long,default_value="30",value_parser=clap::value_parser!(u64).range(1..))]
        days: u64,
    },
    /// List live requests in FIFO order or move a waiting request to the front.
    Queue {
        #[arg(long)]
        json: bool,
        #[arg(long, value_name = "RUN_ID")]
        promote: Option<String>,
    },
    /// Show recent admission decisions and memory activity, newest first.
    Diagnostics {
        #[arg(long)]
        json: bool,
        #[arg(long, default_value="20",value_parser=clap::value_parser!(u32).range(1..=1000))]
        limit: u32,
    },
    /// Run one heavy command through the shared Mac-wide slot.
    Run {
        /// Start budgets: default 300s, interactive 900s, batch 1800s, quick 5s, background unlimited.
        #[arg(long,value_enum,default_value_t=domain::Profile::Default)]
        profile: domain::Profile,
        /// Override the profile's start budget, including for background jobs.
        #[arg(long,value_parser=timeout)]
        wait_timeout: Option<f64>,
        /// Share the result of a pending or running background job with this key.
        #[arg(long, value_name = "KEY")]
        coalesce_key: Option<String>,
        #[arg(required = true, trailing_var_arg = true)]
        command: Vec<OsString>,
    },
    #[command(name = "_guard-exec", hide = true)]
    Guard,
}
fn timeout(s: &str) -> Result<f64, &'static str> {
    s.parse::<f64>()
        .ok()
        .filter(|x| x.is_finite() && *x >= 0.)
        .ok_or("expected a finite non-negative timeout")
}

fn cli(action: Action) -> io::Result<i32> {
    let home = env::var_os("HOME")
        .map(PathBuf::from)
        .filter(|p| p.is_absolute())
        .ok_or_else(|| io::Error::other("missing home directory"))?;
    let dir = home.join("Library/Caches/resource-runner");
    match action {
        Action::Status { json, fast } => {
            let snapshot = metrics::status(state::active(&dir.join("active.json")), fast);
            if json {
                println!("{snapshot}");
            } else {
                println!("{}", metrics::format_text(&snapshot));
            }
        }
        Action::History { json, days } => {
            let summary = history::summary(&dir, days)?;
            if json {
                println!("{summary}");
            } else {
                println!("{}", history::format_text(&summary));
            }
        }
        Action::Queue { json, promote } => {
            let report = match queue::snapshot(&dir, promote.as_deref()) {
                Err(e) if e.kind() == io::ErrorKind::NotFound => {
                    eprintln!("resource: no such waiting request");
                    return Ok(64);
                }
                result => result?,
            };
            if json {
                println!("{report}");
            } else {
                println!("{}", queue::format_text(&report));
            }
        }
        Action::Diagnostics { json, limit } => {
            let report = diagnostics::recent(&dir, limit as usize)?;
            if json {
                println!("{report}");
            } else {
                println!("{}", diagnostics::format_text(&report));
            }
        }
        Action::Run {
            profile,
            wait_timeout,
            coalesce_key,
            command,
        } => {
            if let Some(key) = &coalesce_key
                && (profile != domain::Profile::Background || key.trim().is_empty())
            {
                eprintln!(
                    "resource: --coalesce-key requires --profile background and a non-empty key"
                );
                return Ok(2);
            }
            return runner::run(
                &dir,
                &command,
                profile,
                wait_timeout,
                coalesce_key.as_deref(),
            );
        }
        Action::Guard => return runner::guard(&dir),
    }
    Ok(0)
}
fn main() -> ExitCode {
    match cli(Cli::parse().command) {
        Ok(code) => ExitCode::from(code as u8),
        Err(e) => {
            eprintln!("resource: runner unavailable ({})", e.kind());
            ExitCode::from(70)
        }
    }
}
