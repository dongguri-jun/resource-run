# AGENTS.md

이 저장소에서 작업하는 AI 에이전트와 기여자는 아래 아키텍처 경계, 도메인 보호 규칙, 검증 게이트를 반드시 준수해야 합니다.

## 1. 배포 및 런타임 원칙

- **기본 구현은 Rust**. macOS용 원본은 [src/main.rs](src/main.rs)와 같은 디렉터리의 모듈이다. Cargo.lock을 유지하고 기본 배포물은 `cargo build --locked --release -j 2`로 생성한 단일 실행 파일 `target/release/resource`이다. 설치 권한과 자원 정책을 지킨다.
- [bin/resource](bin/resource)는 비교 및 롤백을 위한 Python 기준본이다. 아래 Python 배포 규칙과 4계층 설명은 이 기준본에 적용한다.

- **단일 실행 파일 유지**: [bin/resource](bin/resource)는 `install -m 755 bin/resource "$HOME/.local/bin/resource"`로 즉시 배포되는 단일 실행 파일이어야 하며 실행 비트(`0755`)를 유지해야 합니다.
- **Python 3.10+ 표준 라이브러리 전용**: 외부 패키지(PyPI) 런타임 의존성을 추가하지 않습니다. `enum.StrEnum`, `typing.Self`, `typing.NotRequired` 등 Python 3.11+ 전용 문법·API를 사용하지 마세요.

## 2. 내부 4계층 경계 및 의존성 방향

Rust는 도메인 규칙(`domain.rs`), 환경과의 경계(`AdmissionPort`), 실행 흐름(`runner.rs`), 시스템 연동 및 표현(`clock`, `metrics`, `state`, `history`, `events`, `slot`, `legacy`, `main`)을 분리한다. 보호 영역은 두 구현 모두에 적용한다. 아래 Python 이름은 해당 계약의 기준이다.

`bin/resource` 내부는 주석 배너로 구분된 4계층 구조를 따릅니다. 의존성은 항상 바깥에서 안쪽(Domain & Ports)으로만 향해야 합니다.

- **Section 1 — Domain Contracts & Pure Business Rules**:
  - 상수, `ExitCode`, `TypedDict`, 불변 `@dataclass(frozen=True)` 값 객체, 순수 도메인 함수를 둡니다.
  - OS 호출, 파일/서브프로세스 I/O, 전역 상태 변경, `stdout`/`stderr` 출력을 절대 넣지 마세요.
- **Section 2 — Ports (`typing.Protocol`)**:
  - `ClockPort`, `MetricsPort`, `StateStorePort`, `RunningProcessPort`, `ProcessPort`, `SlotRunnerPort` 인터페이스를 정의합니다.
- **Section 3 — Application Use Cases**:
  - `get_status_snapshot`, `get_history_summary`, `execute_guarded_command`, `finalize_run`, `run_heavy_command`는 Section 1과 Section 2의 Port에만 의존합니다.
  - Use Case 내부에서 `print()`를 호출하지 마세요. 진단 정보는 결과 객체(`GuardOutcome`, `RunOutcome`)로 반환합니다.
- **Section 4 — Infrastructure Adapters & Presentation (CLI)**:
  - `SystemClock`, `MacOSSysctlMetrics`, `FileStateStore`, `SystemProcessAdapter`, `GnuSemSlotRunner`와 CLI 파싱·포맷터·Composition Root를 둡니다.

## 3. Protected Domain & Contract 영역

다음 요소는 [DESIGN.md](DESIGN.md)에 정의된 호환 계약 및 핵심 도메인 규칙입니다.

1. **Admission 규칙**: `is_memory_pressure_allowed`, `decide_admission` (메모리 압력 `"normal"` 여부와 공용 슬롯 점유 상태 판단), 슬롯 요청 전 메모리 대기와 슬롯 획득 후 재확인
2. **종료 코드 규약 (`ExitCode`)**: `0` (`OK`), `64` (`USAGE`), `69` (`UNAVAILABLE`), `70` (`RUNNER_ERROR`), `75` (`TIMEOUT`), `126` (`CANNOT_EXECUTE`), `127` (`NOT_FOUND`), 시그널 종료 `128 + signal`, `CANCEL_SIGNALS`의 SIGINT·SIGTERM·SIGHUP 취소
3. **환경변수 및 워커 제한**: `WORKER_LIMITS`, `INTERNAL_ENV_KEYS`, `compute_worker_env`
4. **공용 슬롯 및 활성 상태 메타데이터**: `SEMAPHORE_ID`, `PARALLEL_HOME`, `active.json` (`0o600` 권한, `pid`/`executable`/`state`/`started_at`/`run_id`)
5. **실행기-가드 간 프로토콜**: `GuardInvocation`, `GuardProgress` wire 직렬화(`RESOURCE_RESULT_VERSION=1` 구조화 JSON 및 구버전 정수 종료 코드 양방향 호환)
6. **실행 이력 v1 및 프라이버시**: `HistoryEvent`, `history.v1.YYYY-MM-DD.NNNNNN.jsonl`, `history.v1.lock`, `plan_history_retention` (UTC 30일·세그먼트 16MiB·총량 1GB 제한, 레거시 이력 마이그레이션, `0o600` 권한, **명령 이름·인자·경로·환경변수·입출력 비저장**)

7. **읽기 전용 이력 조회**: `parse_history_event_line`, `summarize_history_events`, `get_history_summary`는 v1 형식과 UTC 조회 범위를 유지하며, 조회에서 파일 쓰기나 잠금을 하지 않습니다.
8. **임시 파일 정리**: `select_stale_temp_paths`와 `sweep_stale_temp_files`는 활성 작업을 보호하며 지정된 이름의 오래된 임시 파일만 정리합니다.

### 보호 영역 변경 시 필수 행동 규칙

- Protected Domain & Contract 영역을 수정해야 할 때는 **무엇을, 왜 변경하는지, 기존 호환성·안전성에 어떤 영향이 있는지**를 사용자에게 명확히 리포트하고(필요 시 사전 승인을 받고) 진행하세요.
- 계약이나 동작이 바뀌면 [DESIGN.md](DESIGN.md) 및 [tests/test_resource.py](tests/test_resource.py)를 반드시 함께 업데이트하세요.
- 새 테스트는 가능한 한 Fake Adapter 주입을 사용해 전역 상태(`STATE_DIR`, `ACTIVE_FILE`) 몽키패치를 피하세요.

## 4. 필수 검증 게이트

Rust 변경 후 `cargo fmt --check`, `cargo clippy --locked --all-targets -j 2 -- -D warnings`, `cargo test --locked -j 2 -- --test-threads=2`, `cargo build --locked --release -j 2`를 확인한다. 무거운 검사는 각각 전역 자원 정책을 적용한다. 릴리스 빌드 뒤 아래 두 검증을 모두 실행한다. Rust 교차 검증이 건너뛰어졌다면 사유를 확인하고 통과로 간주하지 않는다.

1. **정적 타입 검사 (빌드 타임 계약 검증)**
   ```sh
   basedpyright --warnings bin/resource
   ```
   - `0 errors, 0 warnings, 0 notes`여야 합니다.
   - `Any` 타입 도입이나 `# type: ignore` / `# pyright: ignore` 주석으로 경고를 우회하지 마세요.

2. **전체 테스트 스위트 실행**
   - 로컬 Mac 자원 제어 정책에 따라 먼저 `resource status --fast --json`으로 허용 여부를 확인한 뒤 실행하세요:
   ```sh
   resource run --wait-timeout 300 -- python3 -m unittest discover -s tests -v
   ```
   - `resource`가 아직 PATH에 없다면 `~/.local/bin/resource`를 사용하거나 단위/통합 테스트 환경을 확인하세요.
