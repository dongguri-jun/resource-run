# resource-run v0.3 design

The default runner is a standalone Rust executable for macOS. The Python v0.1 implementation remains available for comparisons and rollback. Claude Fable 5.2 reviewed the original README, runner, and tests at `20fef51`.

## Design priorities

Choose the fastest design under real workloads among the options that meet the safety and compatibility requirements below. Exclude the development cost of switching languages from that decision. Keep project documentation, release notes, and user-facing messages in English.

## One shared slot per user

If Codex is running a build, a test suite submitted through Claude Code or a terminal waits for the build to finish and for macOS to report normal memory pressure. Agents participate through their global instructions. People opt in by running `resource run -- COMMAND`. Remote sessions, including Orca sessions, follow the policy on the host that runs the work.

The runner controls when jobs start. It preserves worker limits and rejects nested invocations. It does not enforce hard CPU or RAM limits after launch. Elevated or unknown memory pressure blocks admission. A wait timeout means the job never started.

## v0.3 admission and scheduling

Pending requests, in order of registration, share a single per-user queue. The native CLI takes a short file lock to change the queue and atomically replaces the metadata file. Reading the queue never takes a lock or creates files. Every request retains its own process, input, arguments, and credentials. The queue stores a random run ID, PID and process start time when available, UTC submission time, profile, a digest of an optional grouping key, and scheduling state. Dead or reused PIDs are filtered on read and removed by the next write. Files are private to the user.

All v0.3 native requests register before the first pressure check. Only the head of the queue can obtain the shared semaphore. It rechecks its position under the queue lock after acquisition. A promotion changes only the order of pending jobs. The semaphore remains the authority for exclusion across native and legacy versions. The queue's running entry represents the slot holder, including the final pressure check. The active marker distinguishes waiting for memory from actual command execution.

The start budget is 300 seconds by default, 5 for `quick`, 900 for `interactive`, 1800 for `batch`, and unlimited for `background`. An explicit timeout takes precedence. An unlimited wait keeps the requesting process alive and cancellable. No command is persisted for replay.

An explicit `--coalesce-key` on a background request groups it with an existing pending or running request with the same key. Independent requests stay separate by default. The grouping key is authoritative, and its plaintext never enters queue or diagnostic files. Followers receive the original exit code only. They can cancel or time out independently. If the original process disappears before publishing its result, followers fail with code 70. This avoids repeating a job whose outcome is unknown. A later independent submission can run normally.

Worker limits are selected immediately before launch. Use one worker after non-normal pressure or an increase in VM page-out or swap-out counters during admission. Otherwise retain the existing ceiling of two. Do not increase a lower user limit. The supported variables are `OMP_NUM_THREADS`, `OPENBLAS_NUM_THREADS`, `MKL_NUM_THREADS`, `CMAKE_BUILD_PARALLEL_LEVEL`, and `CARGO_BUILD_JOBS`. An absolute swap size is insufficient to infer current activity.

### Private admission diagnostics

Keep the v1 history schema intact. Unlimited waits use the numeric placeholder 0 in v1. The matching diagnostic event has a null timeout, distinct from an explicit zero. Followers appear only in diagnostics so that a shared child counts once in run history.

`resource diagnostics` lists the latest 20 requests by default. `--limit` accepts 1 through 1,000. Read-only queries scan two rotating files of at most 4 MiB each. Measurements are local and omit command names, arguments, paths, grouping keys, environment variables, and command I/O. A write failure cannot replace the child's exit code.

Capture VM counters at submission, the first observed pressure block, and the launch decision or timeout. Compute nonnegative rate deltas only over intervals of at least 100 ms. Record time spent waiting on non-normal pressure separately from slot contention. Queue depth excludes the new request and the running job. When both timestamps exist, report the interval between the preceding native job's completion and observed pressure recovery. This measures timing only and cannot attribute memory use to an individual process.

## Rust execution path

### System metrics

`status` reads macOS metrics directly through `sysctlbyname` and Mach statistics. The standard command samples swap activity over 350 ms. The `--fast` flag skips that sample, keeps the same JSON keys and admission rules, and sets `memory.swap_activity` to `null`. Rust returns the raw swap usage in bytes. Python parses rounded text, so the values may differ slightly.

### Admission and deadlines

The Rust process makes the admission decision and spawns the child directly. It waits for normal memory pressure before requesting the slot and checks again after acquiring it, just before launch. A macOS notification wakes the runner when pressure returns to normal. The runner always reads the current pressure before admitting work. It checks at least once a second while waiting, even if no notification arrives or a measurement fails.

Both memory checks and the slot wait share one monotonic deadline. Positive timeouts retain fractional seconds. With `--wait-timeout 0`, the runner checks memory immediately and allows up to one second for slot contention.

### Sharing a slot with GNU Parallel

The Python runner uses GNU Parallel's `sem`. Both versions use the following settings.

| Setting | Value |
|---|---|
| `PARALLEL_HOME` | `$HOME/Library/Caches/resource-runner/parallel` |
| Slot ID | `codex-resource-heavy-<UID>` |
| Concurrent jobs | 1 |
| Active job file | `active.json`, mode `0600` |
| Active job fields | `pid`, `executable`, `state`, `started_at`, `run_id` |
| Active job states | `waiting_for_memory`, `running` |

To share a slot with GNU Parallel 20260922 without launching Perl, Rust counts hard links to the anchor file under `parallel/semaphores/id-codex-resource-heavy-<UID>`. It briefly locks the corresponding `.lock` file and verifies that the open descriptor still refers to the file at that path. Rerun the interoperability tests in both directions when the GNU version changes.

Rust adds a link for the runner PID and then one for its direct child. On normal shutdown, it clears the active job marker before releasing the links. After an abnormal exit, it reclaims only links for dead PIDs on the same host. Cleanup is not guaranteed if SIGKILL arrives between spawning the child and creating its link, or if descendants leave the process group.

### Cancellation and results

The runner registers handlers for SIGINT, SIGTERM, and SIGHUP once, before waiting, and keeps them through child exit. Before acquisition, cancellation interrupts the wait. When a command is running, the supervisor kills the isolated process group with SIGKILL and reaps the direct child. A directly invoked compatibility guard forwards the received signal to its child. The history reason is `cancelled`.

Diagnostics go to standard error. The runner preserves the child's standard streams and exit status. A failure to update metadata, write history, or clean up temporary files must preserve an already determined result.

Native Rust runs pass results in memory. If a Python caller is waiting in GNU sem when an upgrade replaces the executable, it can still invoke `_guard-exec`. Callers request structured JSON with `RESOURCE_RESULT_VERSION=1`. The guard returns an integer exit code when the marker is absent. The Python caller accepts both formats, including an integer returned by an older guard after rollback.

## CLI and exit codes

```sh
resource status [--fast] [--json]
resource history [--days N] [--json]
resource queue [--json] [--promote RUN_ID]
resource diagnostics [--json] [--limit N]
resource run [--profile PROFILE] [--wait-timeout SECONDS] [--coalesce-key KEY] -- COMMAND [ARGS...]
```

The default start timeout is 300 seconds. A timeout before launch returns 75. Failure to communicate a result between the caller and guard returns 70. A command that starts returns its own exit code, or `128 + signal` for signal termination. A child that returns 75 has the history reason `command_exit`.

For a failed queued request, the Rust caller writes one best-effort diagnostic to stderr using its own measured outcome. The line includes reason, exit code, whether this caller started a child, profile, pressure, wait time and run ID. A follower reports its own wait or the original exit code. The diagnostic never reads a different caller's history or prints arguments, paths, child output or environment values. Success output, cancellation, admission rules and v1 history stay unchanged.

## Python compatibility and temporary files

The v0.1 Python caller checks for nested execution and the availability of GNU sem. It waits for memory outside the slot without creating `active.json`. Once memory pressure is normal, it requests the slot with the remaining time budget. The guard rechecks pressure after acquisition. GNU sem uses a minimum one-second slot timeout for zero or subsecond budgets. With a positive budget, the guard rejects a late start as `admission_timeout`.

At the end of a request, the runner cleans up its own result file, if any, and active marker. When no live job is active, it removes regular files named `result.*`, `result.*.pending`, or `.active.*` at least one hour old directly under the state directory. The sweep preserves the active marker, history files, and semaphore directory.

## Run history v1

The caller appends one UTF-8 JSON Lines record per request that passes preflight, including timeouts and cancellations before the slot request. A forced termination or a write failure can leave a gap in the history. Both `status` and `history` are read-only.

| Fields | Meaning |
|---|---|
| `schema_version`, `timestamp`, `run_id` | Version 1, UTC ISO 8601 timestamp with milliseconds, and a 32-digit hexadecimal run ID |
| `reason`, `exit_code` | Outcome and return code. Reasons are `slot_timeout`, `memory_timeout`, `admission_timeout`, `command_exit`, `cancelled`, `spawn_error`, `runner_error`, and `legacy_result`. The last indicates an integer-only result from an older guard. |
| `command_started` | Whether the command started, or `null` if cancellation or an internal failure left this unknown |
| `pressure`, `blocked_pressure` | Last pressure in the result and last abnormal pressure observed while waiting. Values are `normal`, `warning`, `critical`, `unknown`, or `null` if unobserved. |
| `timeout_seconds` | Configured time limit for starting the command |
| `wait_ms`, `slot_wait_ms`, `memory_wait_ms`, `run_ms` | Total time to the launch decision, time from slot request to acquisition or timeout, combined memory waits before and after acquisition, and command runtime. Values are monotonic milliseconds or `null` for unobserved intervals. |

### Retention and privacy

Both implementations hold an exclusive `flock` on `history.v1.lock` during migration, retention, and append. Daily segments use `history.v1.YYYY-MM-DD.NNNNNN.jsonl`. Writers rotate to the next sequence number before a segment exceeds 16 MiB.

Each write retains the most recent 30 UTC dates including the record date and evicts the oldest files before the total exceeds 1,000,000,000 bytes. The next write migrates the two legacy files into daily `history.v1.YYYY-MM-DD.legacy-<SHA-256>.jsonl` segments under the same retention policy.

History files use mode `0600`. They exclude command names, arguments, paths, environment variables, input, and output. Incompatible schema changes require a new filename version.

### Read-only summaries

By default, `resource history` covers 30 UTC days including today. The `--days N` option accepts a positive integer. The reader scans daily segments and remaining legacy files. It counts started jobs and timeouts, groups results by reason, exit code, and pressure, and reports minimum, p50, p90, and maximum durations. Malformed lines contribute to `corrupt_lines`.

An empty history returns zero runs. Queries never create state directories, acquire locks, or migrate records. Concurrent writes can affect which records a query sees. Rust retains the numeric duration samples for percentiles and ensures p90 is at least p50, correcting a two-sample edge case in Python.

## Release and migration checks

- Verify installation in a clean macOS account and record the macOS, Python, and GNU Parallel versions used for testing. The project uses the MIT license.
- Submit jobs from different directories and in both version orders. Check that jobs never overlap, including during upgrades and rollbacks.
- Check pressure warnings, timeout diagnostics, stream forwarding, and exit codes. Distinguish slot contention from memory pressure.
- Cancel a waiter and a running job. Verify that other waiters survive and a subsequent job can acquire the same slot. Test terminal closure and forced supervisor termination separately. Check the child processes and slot state after each test.
- Verify that Codex and Claude Code use the intended global policy. Keep local installation and GitHub publication as separate steps.

The proposed deployment model uses this repository as the source of truth and a separate settings repository to manage installed versions and agent policy. Compare both copies before switching and retain the version and hash needed for reproducible installation and rollback.
