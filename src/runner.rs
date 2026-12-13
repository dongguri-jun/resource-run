use crate::{
    clock,
    domain::{self, Outcome, Progress, RUNNER_ERROR},
    events::Events,
    history,
    legacy::Guard,
    metrics,
    slot::{Semaphore, Slot},
    state::{self, Active},
};
use std::{
    env,
    ffi::OsString,
    io,
    os::unix::process::{CommandExt, ExitStatusExt},
    path::Path,
    process::{Child, Command},
};

/// Admission uses the same deadline on both sides of the shared semaphore.
trait AdmissionPort {
    fn pressure(&self) -> &'static str;
    fn now(&self) -> f64;
    fn cancel(&self) -> Option<i32>;
    fn wait_pressure(&mut self, seconds: f64) -> io::Result<()>;
}
impl AdmissionPort for Events {
    fn pressure(&self) -> &'static str {
        metrics::pressure()
    }
    fn now(&self) -> f64 {
        clock::monotonic()
    }
    fn cancel(&self) -> Option<i32> {
        self.cancel()
    }
    fn wait_pressure(&mut self, seconds: f64) -> io::Result<()> {
        self.monitor_memory();
        // A notification could have arrived while the source was being armed.
        if metrics::pressure() != "normal" {
            self.wait(seconds.min(1.))?;
        }
        Ok(())
    }
}

type Step<T = ()> = Result<T, Outcome>;
fn check_cancel(port: &impl AdmissionPort) -> Step {
    if let Some(sig) = port.cancel() {
        Err(Outcome(128 + sig, "cancelled"))
    } else {
        Ok(())
    }
}

fn memory(
    port: &mut impl AdmissionPort,
    p: &mut Progress,
    deadline: f64,
    immediate: bool,
    guard: Option<&Guard>,
) -> Step {
    loop {
        check_cancel(port)?;
        let label = port.pressure();
        let now = port.now();
        p.pressure = Some(label);
        if label != "normal" && p.blocked_pressure != Some(label) {
            p.blocked_pressure = Some(label);
            publish(guard, p)?;
        }
        if domain::admission(label, now, deadline, immediate)? {
            return Ok(());
        }
        port.wait_pressure(deadline - now)
            .map_err(|_| RUNNER_ERROR)?;
    }
}
fn publish(guard: Option<&Guard>, p: &Progress) -> Step {
    if let Some(g) = guard {
        g.publish(p, None).map_err(|_| RUNNER_ERROR)?;
    }
    Ok(())
}

fn acquire(events: &mut Events, dir: &Path, deadline: f64, immediate: bool) -> Step<Slot> {
    let sem = Semaphore::new(dir).map_err(|_| RUNNER_ERROR)?;
    let end = if immediate {
        clock::monotonic() + 1.
    } else {
        deadline
    };
    let mut delay: f64 = 0.002;
    loop {
        check_cancel(events)?;
        if let Some(slot) = sem.try_acquire().map_err(|_| RUNNER_ERROR)? {
            return Ok(slot);
        }
        let remaining = end - clock::monotonic();
        if remaining <= 0. {
            return Err(Outcome(75, "slot_timeout"));
        }
        events
            .wait(delay.min(remaining))
            .map_err(|_| RUNNER_ERROR)?;
        delay = (delay * 2.).min(0.05);
    }
}

fn command(args: &[OsString], legacy: bool) -> Command {
    let mut cmd = Command::new(&args[0]);
    cmd.args(&args[1..]);
    for name in domain::INTERNAL {
        cmd.env_remove(name);
    }
    for key in domain::LIMITS {
        let limit = domain::worker_limit(&env::var(key).unwrap_or_default());
        cmd.env(key, limit.to_string());
    }
    cmd.env("RESOURCE_RUN_ACTIVE", "1");
    if legacy {
        if env::var("RESOURCE_CALLER_PARALLEL_HOME_SET").as_deref() == Ok("1") {
            cmd.env(
                "PARALLEL_HOME",
                env::var_os("RESOURCE_CALLER_PARALLEL_HOME").unwrap_or_default(),
            );
        } else {
            cmd.env_remove("PARALLEL_HOME");
        }
    } else {
        cmd.process_group(0);
    }
    cmd
}

fn supervise(events: &mut Events, child: &mut Child, legacy: bool) -> Step<i32> {
    let pid = child.id() as i32;
    let mut sent = false;
    loop {
        if !sent && let Some(sig) = events.cancel() {
            // Native children lead their own group. A Python guard is already
            // in the caller's group; there we forward only to its direct child.
            unsafe {
                if legacy {
                    libc::kill(pid, sig);
                } else {
                    libc::killpg(pid, libc::SIGKILL);
                }
            }
            sent = true;
        }
        if let Some(status) = child.try_wait().map_err(|_| RUNNER_ERROR)? {
            check_cancel(events)?;
            let code = status
                .code()
                .unwrap_or_else(|| 128 + status.signal().unwrap_or(0));
            return Ok(code);
        }
        // SIGCHLD and all cancellation signals wake this poll. If the wakeup
        // channel fails, continue supervising instead of abandoning the child.
        if events.wait(30.).is_err() {
            std::thread::sleep(std::time::Duration::from_millis(10));
        }
    }
}

struct Request<'a> {
    dir: &'a Path,
    args: &'a [OsString],
    id: &'a str,
    deadline: f64,
    immediate: bool,
    guard: Option<&'a Guard>,
}

impl Request<'_> {
    fn execute(&self, events: &mut Events, p: &mut Progress) -> Step<i32> {
        let mut slot = if let Some(g) = self.guard {
            if !g.join() {
                return Err(Outcome(126, "runner_error"));
            }
            None
        } else {
            memory(events, p, self.deadline, self.immediate, None)?;
            p.requested = Some(clock::monotonic());
            Some(acquire(events, self.dir, self.deadline, self.immediate)?)
        };
        p.acquired = Some(clock::monotonic());
        publish(self.guard, p)?;
        let active_path = self
            .guard
            .map_or_else(|| self.dir.join("active.json"), |g| g.active.clone());
        let active = Active::new(active_path, self.id, &self.args[0]).map_err(|_| RUNNER_ERROR)?;
        let mut cmd = command(self.args, self.guard.is_some());
        memory(events, p, self.deadline, self.immediate, self.guard)?;
        p.command_started = None;
        p.decided = Some(clock::monotonic());
        publish(self.guard, p)?;
        p.command_started = Some(false);
        check_cancel(events)?;
        if !self.immediate && clock::monotonic() > self.deadline {
            return Err(Outcome(75, "admission_timeout"));
        }
        let mut child = cmd.spawn().map_err(|e| {
            Outcome(
                if e.kind() == io::ErrorKind::NotFound {
                    127
                } else {
                    126
                },
                "spawn_error",
            )
        })?;
        p.command_started = Some(true);
        p.started = Some(clock::monotonic());
        if let Some(s) = &mut slot
            && s.track(child.id()).is_err()
        {
            eprintln!("resource: could not track child in shared slot");
        }
        if publish(self.guard, p).is_err() || active.set("running", std::process::id()).is_err() {
            eprintln!("resource: could not update running state");
        }
        let result = supervise(events, &mut child, self.guard.is_some());
        p.finished = Some(clock::monotonic());
        result
    }
}

fn execute(req: Request<'_>, events: &mut Events, timeout: f64, submitted: f64) -> i32 {
    let mut p = Progress {
        command_started: Some(false),
        ..Default::default()
    };
    let outcome = match req.execute(events, &mut p) {
        Ok(code) => Outcome(code, "command_exit"),
        Err(error) => error,
    };
    let end = clock::monotonic();
    p.decided.get_or_insert(end);
    if let Some(guard) = req.guard {
        return if guard.publish(&p, Some(outcome)).is_ok() {
            outcome.0
        } else {
            70
        };
    }
    let event = p.event(
        req.id,
        &clock::utc_stamp(),
        submitted,
        timeout,
        end,
        outcome,
    );
    if history::append(req.dir, &event).is_err() {
        eprintln!("resource: could not write local run history");
    }
    let _ = state::sweep(req.dir);
    let detail = match outcome.1 {
        "slot_timeout" => Some("shared slot wait timed out".to_string()),
        "memory_timeout" => Some(format!(
            "memory pressure is {}",
            p.pressure.unwrap_or("unknown")
        )),
        "admission_timeout" => Some("wait timeout expired before launch".to_string()),
        "runner_error" => {
            eprintln!("resource: could not complete the runner protocol");
            None
        }
        _ => None,
    };
    if let Some(detail) = detail {
        eprintln!(
            "resource: heavy job not started: {detail} (waited {:.3}s)",
            end - submitted
        );
    }
    outcome.0
}

pub fn run(dir: &Path, args: &[OsString], timeout: f64) -> io::Result<i32> {
    if env::var("RESOURCE_RUN_ACTIVE").as_deref() == Ok("1") {
        eprintln!("resource: nested heavy runner invocation is not allowed");
        return Ok(64);
    }
    let mut events = Events::install()?;
    let submitted = clock::monotonic();
    state::private_dir(dir)?;
    let id = state::run_id();
    Ok(execute(
        Request {
            dir,
            args,
            id: &id,
            deadline: submitted + timeout,
            immediate: timeout == 0.,
            guard: None,
        },
        &mut events,
        timeout,
        submitted,
    ))
}

pub fn guard(dir: &Path) -> io::Result<i32> {
    let Some(g) = Guard::read(dir) else {
        eprintln!("resource: invalid internal invocation");
        return Ok(64);
    };
    let mut events = Events::install()?;
    Ok(execute(
        Request {
            dir,
            args: &g.command,
            id: &g.id,
            deadline: g.deadline,
            immediate: g.immediate,
            guard: Some(&g),
        },
        &mut events,
        0.,
        clock::monotonic(),
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    struct Fake {
        now: f64,
        recovery: f64,
        cancel: Option<i32>,
    }
    impl AdmissionPort for Fake {
        fn pressure(&self) -> &'static str {
            if self.now >= self.recovery {
                "normal"
            } else {
                "warning"
            }
        }
        fn now(&self) -> f64 {
            self.now
        }
        fn cancel(&self) -> Option<i32> {
            self.cancel
        }
        fn wait_pressure(&mut self, seconds: f64) -> io::Result<()> {
            self.now += seconds.min(1.);
            Ok(())
        }
    }
    #[test]
    fn shared_deadline_and_cancellation() {
        let mut fake = Fake {
            now: 0.,
            recovery: 2.,
            cancel: None,
        };
        let mut p = Progress::default();
        memory(&mut fake, &mut p, 3., false, None).unwrap();
        assert_eq!(fake.now, 2.);
        assert_eq!(p.blocked_pressure, Some("warning"));
        fake.recovery = 4.;
        assert_eq!(
            memory(&mut fake, &mut p, 3., false, None),
            Err(Outcome(75, "memory_timeout"))
        );
        assert_eq!(fake.now, 3.);
        fake.cancel = Some(libc::SIGHUP);
        assert_eq!(
            memory(&mut fake, &mut p, 3., false, None),
            Err(Outcome(129, "cancelled"))
        );
    }
}
