# resource-run

여러 프로젝트에서 동시에 빌드와 테스트를 실행할 때, 같은 macOS 사용자 계정의 무거운 작업을 한 번에 하나씩 시작하는 명령줄 도구입니다. Rust 실행기가 기존 Python 버전과 같은 공용 슬롯을 사용하고 macOS의 메모리 압력이 정상으로 돌아올 때까지 기다립니다.

## Apple Silicon Mac에 설치하기

M 시리즈 Mac에서 터미널을 열고 아래 세 줄을 붙여 넣으세요. Rust, Python, Homebrew, 관리자 권한이 필요하지 않습니다.

```sh
curl -fsSL https://github.com/dongguri-jun/resource-run/releases/download/v0.2.0/install.sh | /bin/sh
export PATH="$HOME/.local/bin:$PATH"
resource --version
```

`resource 0.2.0`이 표시되면 설치된 상태입니다. 기본 셸인 zsh에서 새 터미널을 열 때도 명령을 사용하려면 `~/.local/bin`이 PATH에 없는 경우에만 위의 `export` 한 줄을 `~/.zshrc`에 추가하세요.

[설치 스크립트](https://github.com/dongguri-jun/resource-run/blob/v0.2.0/install.sh)는 압축 파일의 SHA-256을 확인한 뒤 `~/.local/bin/resource`에 실행 파일 하나를 설치합니다. 같은 경로의 다른 파일이나 심볼릭 링크는 덮어쓰지 않습니다. 구버전을 교체하려면 기존 파일을 먼저 다른 이름으로 옮기세요.

직접 설치하려면 [압축 파일](https://github.com/dongguri-jun/resource-run/releases/download/v0.2.0/resource-run-v0.2.0-macos-arm64.tar.gz)과 [SHA256SUMS](https://github.com/dongguri-jun/resource-run/releases/download/v0.2.0/SHA256SUMS)를 내려받으세요. `shasum -a 256 resource-run-v0.2.0-macos-arm64.tar.gz` 결과를 대조하고, 압축을 푼 뒤 `resource` 파일을 `~/.local/bin/`으로 옮기세요.

배포 파일은 Apple Silicon 전용이며 Apple의 개발자 ID 서명과 공증을 받지 않았습니다. macOS가 실행을 제한하면 [소스 빌드 방법](https://github.com/dongguri-jun/resource-run/tree/v0.2.0#build)을 이용하세요.

<a id="build"></a>

## 소스에서 빌드하기

기본 구현은 macOS용 Rust 실행 파일입니다. 빌드할 때 Rust와 Cargo가 필요합니다. 빌드한 파일은 Python과 GNU Parallel 없이 실행됩니다. Rust는 macOS API를 직접 호출하며 GNU Parallel 20260922의 공용 슬롯 형식과 호환됩니다. Python 3.10 이상과 GNU Parallel을 사용하는 기존 [bin/resource](bin/resource)는 성능 비교와 롤백용으로 유지합니다.

아래는 빌드와 사용 예입니다. 기존 실행기로 자원 관리를 하는 환경에서는 빌드와 전체 테스트 전에 `resource status --fast --json`을 확인하고 무거운 명령을 각각 `resource run --wait-timeout 300 --`으로 감싸세요.

```sh
cargo build --locked --release -j 2
./target/release/resource status --json
./target/release/resource status --fast --json
./target/release/resource run --wait-timeout 300 -- /usr/bin/true
```

`status --fast`는 350ms 스왑 활동 표본 수집을 건너뜁니다. 메모리 압력과 공용 슬롯으로 실행 가능 여부를 판단하는 방식은 같고, JSON의 `memory.swap_activity`는 `null`입니다.

사용자 명령으로 설치하려면 아래 명령을 실행하세요. 셸의 PATH에 ~/.local/bin이 포함돼 있어야 합니다. 이미 같은 이름의 명령을 관리하고 있다면 설치 위치를 먼저 확인하세요.

```sh
mkdir -p "$HOME/.local/bin"
install -m 755 target/release/resource "$HOME/.local/bin/resource.rust-new"
mv -f "$HOME/.local/bin/resource.rust-new" "$HOME/.local/bin/resource"
resource --version
```

기존 설치를 교체할 때는 먼저 원본을 백업하세요. [설계 문서](DESIGN.md)에 두 버전 간 호환 조건이 정리돼 있습니다.

## 사용 예

```sh
resource run -- npm run build
resource run -- npx playwright test --workers=2
```

터미널, Codex, Claude Code, Orca에서 같은 사용자 계정으로 이 명령을 호출하면 실행 슬롯을 공유합니다. 에이전트에는 무거운 **로컬** 작업을 이 명령으로 실행하도록 사용자 전역 지침을 설정하세요. 원격 명령은 작업이 실행되는 호스트의 자원 정책을 따릅니다.

300초는 시작을 기다리는 기본 시간입니다. 먼저 공용 슬롯 밖에서 메모리 압력이 정상이 될 때까지 기다리고, 슬롯을 획득한 뒤 압력을 다시 확인합니다. 시간이 지나면 표준 오류에 공용 슬롯 또는 메모리 상태 등 기다린 이유와 실제 대기 시간이 표시되고, 작업을 시작하지 않은 채 종료 코드 75를 반환합니다. 실행 후의 메모리 사용량은 작업 자체와 워커 수 설정에 달려 있습니다. SIGINT, SIGTERM, SIGHUP은 대기를 중단합니다. 슬롯을 요청한 뒤 취소하면 해당 실행의 프로세스 그룹을 종료합니다.

## 실행 이력

```sh
resource history
resource history --days 7 --json
```

기본값은 오늘을 포함한 최근 UTC 30일입니다. 요약 조회에는 상태 파일 쓰기나 이력 잠금이 필요하지 않습니다.

실행 요청 결과는 `~/Library/Caches/resource-runner/`의 날짜별 `history.v1.*.jsonl` 파일에 한 줄씩 기록합니다. 슬롯·메모리 대기 시간, 관측한 압력, 시작 여부, 실행 시간과 종료 코드를 담습니다. 명령 이름과 인자, 작업 경로, 환경 변수와 입출력은 저장하지 않습니다. 기록할 때 UTC 기준 최근 30일만 보관하고, 전체 이력이 1GB를 넘기 전에 오래된 파일부터 정리합니다. 이력 쓰기에 실패하면 표준 오류에 표시하며 원래 작업 결과는 반환합니다.

다른 언어로 구현할 때 따라야 할 CLI, 공용 슬롯, 이력 형식은 [설계 문서](DESIGN.md)에 있습니다.

## 테스트 및 비교

릴리스 실행 파일을 먼저 빌드해야 Python과 Rust 사이의 교차 검사가 실행됩니다. 통합 검사는 Python 3.10 이상과 GNU Parallel이 필요합니다. 각 검사는 임시 홈에서 실행하며 메모리 압력이 정상이 아닐 때 실제 실행을 요구하는 교차 검사를 건너뜁니다.

```sh
cargo fmt --check
cargo clippy --locked --all-targets -j 2 -- -D warnings
cargo test --locked -j 2 -- --test-threads=2
basedpyright --warnings bin/resource
python3 -m unittest discover -s tests -v
```

[비교 도구](benchmarks/compare.py)는 설치된 Hyperfine을 이용합니다. 실제 공용 슬롯 안에서 두 버전에 각각 임시 홈을 부여하고 동일한 1,000건의 테스트 이력을 넣습니다. 두 번의 측정에서 순서를 바꾸며 매번 예열 1회를 제외하고 중앙값과 95번째 백분위를 출력합니다. 운영 이력에는 바깥쪽 실행 한 건만 추가됩니다.

```sh
resource status --fast --json
resource run --wait-timeout 300 -- python3 benchmarks/compare.py
```

[Python과 Rust의 실측 결과](benchmarks/RESULTS.md)에서 측정 환경과 항목별 중앙값, p95, 최대 상주 메모리를 확인할 수 있습니다.

## 라이선스

[MIT License](LICENSE)
