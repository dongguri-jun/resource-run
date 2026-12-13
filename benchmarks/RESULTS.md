# Python and Rust benchmark results

On December 13, 2026, we compared the Python runner at `eae8b74` with a local Rust 0.2.0 release build on the same Mac. Rust reads system metrics directly and manages the slot and child process itself. The speedups include these changes as well as the change in language.

| Operation | Runs per version | Python median | Rust median | Python p95 | Rust p95 | Median speedup |
|---|---:|---:|---:|---:|---:|---:|
| Fast status, JSON | 30 | 49.848 ms | 2.039 ms | 89.705 ms | 2.409 ms | 24.45× |
| History, 1,000 records, JSON | 20 | 46.271 ms | 3.593 ms | 49.245 ms | 3.737 ms | 12.88× |
| Status with swap sampling, JSON | 10 | 448.641 ms | 364.627 ms | 458.594 ms | 371.122 ms | 1.23× |
| `run -- /usr/bin/true` | 30 | 212.938 ms | 3.752 ms | 235.695 ms | 3.977 ms | 56.76× |
| `run -- /bin/sleep 1` | 6 | 1,284.908 ms | 1,025.503 ms | 1,302.468 ms | 1,030.722 ms | 1.25× |

Both versions spend 350 ms sampling swap activity in the standard status command. All timings include process startup and shutdown. The one-second sleep illustrates how the benefit of lower startup overhead shrinks as the command itself takes longer.

## Peak resident memory

We measured each command five times with `/usr/bin/time -l`. The table shows the median of the peak resident set sizes for each command. System-wide memory use was outside the scope of this measurement.

| Operation | Python | Rust |
|---|---:|---:|
| Fast status | 28.66 MiB | 2.59 MiB |
| History, 1,000 records | 29.25 MiB | 2.86 MiB |

## Environment and method

- macOS 27.0.1, arm64, 11 logical cores
- Python 3.11.15 and GNU Parallel 20260922
- rustc 1.98.1 with pinned dependencies, built with `cargo build --release --offline --locked -j 2`
- Local benchmark binary SHA-256 `c84e3bf2b6751a40c4570634697faeb31ce901264b067df676c6634a37206767`. Use the release's `SHA256SUMS` to verify downloads.
- Hyperfine 1.20.0 with shell execution disabled

The [benchmark script](compare.py) gave each version its own temporary home directory and the same 1,000 history records. It ran Python first in one round and Rust first in the next, excluding one warm-up per batch. Every measured command succeeded. Hyperfine flagged some outliers. We retained all measured samples.

The p95 value is the sample at rank `ceil(0.95 × n)` in ascending order, counting from one. For the six- and ten-run samples, that value is the maximum.

These measurements exclude sustained memory warnings, contention for the shared slot, and real build or test throughput. They cannot predict how often a job will time out under memory pressure.
