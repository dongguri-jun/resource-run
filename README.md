# resource-run

Run one heavy build or test at a time across projects on the same Mac. When you start a command with `resource run`, it waits for the current job to finish and for macOS to report normal memory pressure.

Terminals, Codex, Claude Code, and Orca share the same slot when they use the same macOS account and run their commands through `resource`.

## Install on a Mac with Apple silicon

Paste these three lines into Terminal. The [v0.3.1 release](https://github.com/dongguri-jun/resource-run/releases/tag/v0.3.1) works without Rust, Python, Homebrew, or administrator privileges.

```sh
curl -fsSL https://github.com/dongguri-jun/resource-run/releases/download/v0.3.1/install.sh | /bin/sh
export PATH="$HOME/.local/bin:$PATH"
resource --version
```

You should see `resource 0.3.1`. To make the command available in future zsh sessions, add the `export` line to `~/.zshrc` if `~/.local/bin` is missing from your PATH.

The [installer](install.sh) checks the archive's SHA-256 digest and installs one executable at `~/.local/bin/resource`. It leaves other files and symbolic links at that path untouched. To upgrade from an earlier release, wait for your current jobs to finish, move the old executable to a backup location, and run the three commands above. Keep the backup until you have verified the new version.

### Manual installation

1. Download the [Apple silicon archive](https://github.com/dongguri-jun/resource-run/releases/download/v0.3.1/resource-run-v0.3.1-macos-arm64.tar.gz) and [SHA256SUMS](https://github.com/dongguri-jun/resource-run/releases/download/v0.3.1/SHA256SUMS).
2. Run `shasum -a 256 resource-run-v0.3.1-macos-arm64.tar.gz` and compare the result with the archive's entry in `SHA256SUMS`.
3. If the hashes match, extract the archive and move `resource` into `~/.local/bin/`. Follow the PATH instructions above.

The prebuilt executable is ad hoc signed. It has no Apple Developer ID signature or notarization. If macOS blocks it, you can [build from source](#build-from-source).

## Run a command

```sh
resource status --fast
resource run -- /usr/bin/true
resource history --days 7
```

Replace `/usr/bin/true` with your build or test command. For example, run these in separate terminals to share the same slot.

```sh
resource run -- npm run build
resource run -- npx playwright test --workers=2
```

The default **300-second timeout** applies to waiting for a job to start. Once the command starts, it can run to completion. Use `resource run --wait-timeout 60 -- COMMAND` to change the wait limit.

The runner checks memory pressure before requesting the slot and again after acquiring it. If the wait expires, it reports the reason on standard error and returns exit code 75. A child can also return 75. From v0.3.1, failed requests print their reason and run ID on stderr. For example, `reason=memory_timeout exit=75 started=no` means admission expired. With `reason=command_exit exit=75 started=yes` the child ran and returned 75. Use the run ID to match `resource diagnostics --json` for more detail.

SIGINT, SIGTERM, and SIGHUP cancel the wait or stop the running command's process group. The runner limits selected worker settings. It does not enforce hard CPU or RAM limits. For remote jobs, apply the resource policy on the host that runs the command.

## Waiting profiles and the queue (v0.3.0)

Profiles and queue management require resource-run 0.3.0 or later. Existing commands keep the 300-second start timeout.

| Profile | Start budget | Typical use |
|---|---:|---|
| `default` or omitted | 300 seconds | Existing commands |
| `quick` | 5 seconds | Short checks |
| `interactive` | 15 minutes | Development tasks |
| `batch` | 30 minutes | Full builds or test suites |
| `background` | Unlimited | Scheduled jobs that can wait for recovery |

```sh
resource run --profile interactive -- npm run build
resource run --profile batch -- cargo test -j 2
resource run --profile background --coalesce-key hourly-backup -- ./backup.sh
resource queue
resource queue --json
resource diagnostics --limit 10
```

An explicit `--wait-timeout` overrides any profile. The runner always waits for normal pressure. Background jobs keep the calling process alive until the job finishes or is cancelled. They do not survive a reboot as saved commands. Keep the scheduler responsible for submitting the next request.

Only use `--coalesce-key` for interchangeable background jobs. While a request with that key is pending or running, another caller with the same key waits for its exit code without starting a second command. The key alone defines the group, even if the arguments differ. Use distinct, non-sensitive keys for different jobs. The original caller owns the input and output streams. A duplicate can cancel its own wait without stopping the original. If the original disappears without reporting a result, the duplicate returns 70.

Queued v0.3 requests run in registration order. Use `resource queue --promote RUN_ID` with an ID from `resource queue` to move a waiting request to the front. This does not interrupt a running job or bypass pressure checks. Older runners share the same execution slot but do not participate in queue ordering.

After a pressure warning or observed page-outs or swap-outs while waiting, the runner caps supported worker settings at one for that command. Otherwise the cap is two. It preserves stricter settings. Explicit application flags can override environment limits.

Use `resource diagnostics --json --limit 20` to inspect completed requests, including duplicates. The report includes queue depth, time spent waiting for memory, compressed memory, swap usage and growth, page-outs, swap-outs, and the selected worker cap. A missing rate means there was no reliable measurement interval. The private diagnostic logs rotate independently of run history.

## Inspect status and history

```sh
resource status --fast --json
resource status --json
resource history
resource history --days 7 --json
```

Both status modes use the same admission rules. The fast mode skips the 350 ms swap activity sample and returns `null` for `memory.swap_activity`.

History covers the last 30 UTC calendar days by default. Queries are read-only and do not take a lock. The runner stores daily `history.v1.*.jsonl` files in `~/Library/Caches/resource-runner/`. Each record includes wait times, memory pressure, whether the command started, its runtime, and its exit code.

History excludes command names, arguments, paths, environment variables, input, and output. Each write enforces a 30-day retention period and a 1 GB total limit. A failed history write produces a warning and preserves the command's exit code.

## Build from source

Install Rust and Cargo on macOS. From the repository root, run the following commands. If you already use resource-run for local builds, check `resource status --fast --json` first and prefix each heavy command with `resource run --wait-timeout 300 --`.

```sh
cargo build --locked --release -j 2
./target/release/resource status --fast --json
./target/release/resource run --wait-timeout 300 -- /usr/bin/true
```

The build produces a standalone executable. To install it, back up any existing copy first.

```sh
mkdir -p "$HOME/.local/bin"
install -m 755 target/release/resource "$HOME/.local/bin/resource.rust-new"
mv -f "$HOME/.local/bin/resource.rust-new" "$HOME/.local/bin/resource"
"$HOME/.local/bin/resource" --version
```

The [Python implementation](bin/resource) remains available for comparison and rollback. It requires Python 3.10 or later and GNU Parallel. The Rust implementation shares the slot format used by GNU Parallel 20260922. See the [design document](DESIGN.md) for compatibility details.

## Test and benchmark

Build the release executable first so the cross-version tests can run. The integration suite uses temporary home directories and requires Python 3.10 or later and GNU Parallel. Tests that require live command admission may skip when memory pressure is elevated.

```sh
cargo fmt --check
cargo clippy --locked --all-targets -j 2 -- -D warnings
cargo test --locked -j 2 -- --test-threads=2
basedpyright --warnings bin/resource
python3 -m unittest discover -s tests -v
```

The [benchmark script](benchmarks/compare.py) uses Hyperfine. It runs both versions in separate temporary homes with identical histories of 1,000 records. Only the outer benchmark run appears in your regular history.

```sh
resource status --fast --json
resource run --wait-timeout 300 -- python3 benchmarks/compare.py
```

See the [benchmark results](benchmarks/RESULTS.md) for the test environment, median and p95 latency, and peak resident memory.

## License

[MIT](LICENSE)
