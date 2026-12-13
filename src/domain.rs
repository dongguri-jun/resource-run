//! Pure admission decisions, worker limits and v1 timing semantics.
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize, clap::ValueEnum)]
#[serde(rename_all = "lowercase")]
pub enum Profile {
    #[default]
    Default,
    Interactive,
    Batch,
    Background,
    Quick,
}

impl Profile {
    pub fn timeout(self, explicit: Option<f64>) -> Option<f64> {
        explicit.or(match self {
            Self::Default => Some(300.),
            Self::Interactive => Some(900.),
            Self::Batch => Some(1800.),
            Self::Quick => Some(5.),
            Self::Background => None,
        })
    }
}

/// Avoid an absolute swap threshold: an idle Mac can retain old swap files.
pub fn worker_cap(recovered: bool, swapouts: Option<u64>, pageouts: Option<u64>) -> i32 {
    if recovered || swapouts.is_some_and(|v| v > 0) || pageouts.is_some_and(|v| v > 0) {
        1
    } else {
        2
    }
}

pub const LIMITS: [&str; 5] = [
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "CMAKE_BUILD_PARALLEL_LEVEL",
    "CARGO_BUILD_JOBS",
];
pub const INTERNAL: [&str; 10] = [
    "RESOURCE_COMMAND_JSON",
    "RESOURCE_RESULT_FILE",
    "RESOURCE_DEADLINE",
    "RESOURCE_RESULT_VERSION",
    "RESOURCE_RUN_ID",
    "RESOURCE_ALLOW_IMMEDIATE",
    "RESOURCE_ACTIVE_FILE",
    "RESOURCE_CALLER_PARALLEL_HOME",
    "RESOURCE_CALLER_PARALLEL_HOME_SET",
    "RESOURCE_SEM_PGID",
];

pub fn worker_limit(raw: &str) -> i32 {
    raw.trim().parse::<i64>().unwrap_or(2).clamp(1, 2) as i32
}

#[derive(Debug, PartialEq, Eq, Clone, Copy)]
pub struct Outcome(pub i32, pub &'static str);
pub const RUNNER_ERROR: Outcome = Outcome(70, "runner_error");

pub fn admission(label: &str, now: f64, deadline: f64, immediate: bool) -> Result<bool, Outcome> {
    if label == "normal" {
        if immediate || now <= deadline {
            Ok(true)
        } else {
            Err(Outcome(75, "admission_timeout"))
        }
    } else if now >= deadline || immediate {
        Err(Outcome(75, "memory_timeout"))
    } else {
        Ok(false)
    }
}

#[derive(Default, Serialize)]
pub struct Progress {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub acquired: Option<f64>,
    pub pressure: Option<&'static str>,
    pub blocked_pressure: Option<&'static str>,
    pub decided: Option<f64>,
    pub command_started: Option<bool>,
    pub started: Option<f64>,
    pub finished: Option<f64>,
    #[serde(skip)]
    pub requested: Option<f64>,
}

fn ms(from: f64, to: f64) -> u64 {
    ((to - from) * 1000.).round_ties_even() as u64
}

impl Progress {
    pub fn event(
        &self,
        id: &str,
        timestamp: &str,
        submitted: f64,
        timeout: f64,
        end: f64,
        outcome: Outcome,
    ) -> Value {
        let decided = self.decided.unwrap_or(end);
        let slot_end = self
            .acquired
            .or_else(|| (outcome.1 == "slot_timeout").then_some(decided));
        let slot = self.requested.zip(slot_end).map(|(a, b)| ms(a, b));
        let memory = self.pressure.map(|_| {
            ms(submitted, self.requested.unwrap_or(decided))
                + self.acquired.map_or(0, |a| ms(a, decided))
        });
        json!({"schema_version":1, "timestamp":timestamp, "run_id":id, "reason":outcome.1,
            "exit_code":outcome.0,"command_started":self.command_started,"pressure":self.pressure,
            "blocked_pressure":self.blocked_pressure,"timeout_seconds":timeout,
            "wait_ms":ms(submitted,decided),"slot_wait_ms":slot,"memory_wait_ms":memory,
            "run_ms":self.started.map(|t|ms(t,self.finished.unwrap_or(end)))})
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn profile_budgets_accept_explicit_zero() {
        use Profile::*;
        for (profile, budget) in [
            (Default, Some(300.)),
            (Interactive, Some(900.)),
            (Batch, Some(1800.)),
            (Quick, Some(5.)),
            (Background, None),
        ] {
            assert_eq!(profile.timeout(None), budget);
            assert_eq!(profile.timeout(Some(0.)), Some(0.));
        }
    }
    #[test]
    fn worker_policy_uses_recent_activity() {
        assert_eq!(worker_cap(false, Some(0), Some(0)), 2);
        assert_eq!(worker_cap(true, None, None), 1);
        assert_eq!(worker_cap(false, Some(1), None), 1);
        assert_eq!(worker_cap(false, None, Some(1)), 1);
        assert_eq!(worker_limit("1").min(worker_cap(false, None, None)), 1);
    }
    #[test]
    fn only_normal_can_start_even_with_zero_budget() {
        for label in ["unknown", "critical", "warning"] {
            assert_eq!(admission(label, 1., 2., false), Ok(false));
            assert_eq!(
                admission(label, 2., 2., true),
                Err(Outcome(75, "memory_timeout"))
            );
        }
        assert_eq!(admission("normal", 3., 2., true), Ok(true));
        assert_eq!(
            admission("normal", 3., 2., false),
            Err(Outcome(75, "admission_timeout"))
        );
    }
    #[test]
    fn time_is_partitioned_before_and_after_slot() {
        let p = Progress {
            pressure: Some("normal"),
            requested: Some(2.),
            acquired: Some(4.),
            decided: Some(7.),
            ..Default::default()
        };
        let e = p.event("id", "stamp", 1., 10., 8., Outcome(75, "command_exit"));
        assert_eq!(e["memory_wait_ms"], 4000);
        assert_eq!(e["slot_wait_ms"], 2000);
        assert_eq!(e["wait_ms"], 6000);
    }
}
