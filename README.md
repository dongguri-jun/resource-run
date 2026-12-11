# resource-run

여러 프로젝트에서 동시에 빌드와 테스트를 실행할 때, 같은 macOS 사용자 계정의 무거운 작업을 한 번에 하나씩 시작하는 명령줄 도구입니다. GNU Parallel의 `sem`으로 슬롯을 공유하고 macOS의 메모리 압력이 정상으로 돌아올 때까지 기다립니다.

## 실행

macOS, Python 3.10 이상, GNU Parallel이 필요합니다. 먼저 `python3 --version`과 `command -v sem`으로 확인하세요. Homebrew에서는 `brew install parallel`로 GNU Parallel을 설치할 수 있습니다. 저장소에서 바로 실행할 수 있습니다.

```sh
./bin/resource status --json
./bin/resource run --wait-timeout 300 -- /usr/bin/true
```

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

300초는 시작을 기다리는 시간입니다. 대기 시간이 지나면 작업을 시작하지 않고 종료 코드 75를 반환합니다. 실행 후의 메모리 사용량은 작업 자체와 워커 수 설정에 달려 있습니다. 실행 중 취소하면 해당 작업의 프로세스 그룹을 종료합니다.

## 테스트

```sh
python3 -m unittest discover -s tests -v
```

메모리 압력 판단, 워커 수 제한, 디렉터리 간 직렬 실행, 대기·실행 중 취소와 종료 코드 전달을 검사합니다.
