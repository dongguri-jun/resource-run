# resource-run

여러 프로젝트에서 동시에 빌드와 테스트를 실행할 때, 같은 macOS 사용자 계정의 무거운 작업을 한 번에 하나씩 시작하는 명령줄 도구입니다. GNU Parallel의 `sem`으로 슬롯을 공유하고 macOS의 메모리 압력이 정상으로 돌아올 때까지 기다립니다.

## 실행

macOS, Python 3.10 이상, GNU Parallel이 필요합니다. 먼저 `python3 --version`과 `command -v sem`으로 확인하세요. Homebrew에서는 `brew install parallel`로 GNU Parallel을 설치할 수 있습니다. 저장소에서 바로 실행할 수 있습니다.

```sh
./bin/resource status --json
./bin/resource status --fast --json
./bin/resource run --wait-timeout 300 -- /usr/bin/true
```

`status --fast`는 350ms 스왑 활동 표본 수집을 건너뜁니다. 메모리 압력과 공용 슬롯으로 실행 가능 여부를 판단하는 방식은 같고, JSON의 `memory.swap_activity`는 `null`입니다.

사용자 명령으로 설치하려면 아래 명령을 실행하세요. 셸의 PATH에 ~/.local/bin이 포함돼 있어야 합니다. 이미 같은 이름의 명령을 관리하고 있다면 설치 위치를 먼저 확인하세요.

```sh
mkdir -p "$HOME/.local/bin"
install -m 755 bin/resource "$HOME/.local/bin/resource"
```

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

## 테스트

```sh
python3 -m unittest discover -s tests -v
```

메모리 압력 판단, 워커 수 제한, 디렉터리 간 직렬 실행, 대기·실행 중 취소와 종료 코드 전달을 검사합니다.

정적 타입 검사(런타임 외부 의존성 없음, 개발·기여 시 필수 검증)는 `basedpyright`로 실행할 수 있습니다.

```sh
basedpyright --warnings bin/resource
```

## 라이선스

[MIT License](LICENSE)
