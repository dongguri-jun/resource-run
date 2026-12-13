//! macOS heavy-job admission CLI.
#[cfg(not(target_os = "macos"))]
compile_error!("resource-run requires macOS");

mod clock;
mod domain;
mod events;
mod history;
mod legacy;
mod metrics;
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
    /// Run one heavy command through the shared Mac-wide slot.
    Run {
        #[arg(long,default_value="300",value_parser=timeout)]
        wait_timeout: f64,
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
        Action::Run {
            wait_timeout,
            command,
        } => return runner::run(&dir, &command, wait_timeout),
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
