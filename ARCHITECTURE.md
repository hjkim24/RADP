# RADP 아키텍처 가이드

이종 Jetson 엣지 fleet에서 LLM을 파이프라인으로 나눠 추론하고, 추론 도중 장치가 죽으면 KV cache를 복원해 이어 가는 시스템이다. 두 부분이 중심이다.

- **스케줄러**: 레이어 배치(Ψ)와 backup 지정(R)을 함께 푼다.
- **KV-CARE**: 여러 stage의 KV를 묶은 패리티로, 죽은 stage의 KV를 재계산 없이 복원한다.

이 문서는 **코드 구조와 데이터 흐름**만 다룬다. 2026-12-28에 `radp/` 코드와 대조했다. 코드와 다르면 코드가 맞다. 구현 기록은 [PHASES.md](PHASES.md), 측정값의 위치와 논문 용어는 [AGENTS.md](AGENTS.md)를 본다. 9월 16일 기준 그림은 `docs/architecture/radp-runtime.html`에 있다.

---

## 1. 전체 그림

```
                    ┌──────────────── coordinator ────────────────┐
 client ─Generate─▶ │ gateway: 토큰화 → embed → 첫 워커 호출       │
        ◀─tokens──  │ 캐시: 입력 activation, KV 패리티(또는 복제본) │
                    │ failure detector · scheduler · web API       │
                    └──┬───────────────────────────────▲──────────┘
              RunStage │              MirrorActivation, │ Heartbeat
                       │              MirrorKV          │ (모든 워커)
                       ▼                                │
                  ┌─────────┐ RunStage ┌─────────┐ RunStage ┌──────────────┐
                  │ 워커 1  │─────────▶│ 워커 2  │───…─────▶│ 워커 N (tail) │
                  │ (head)  │◀─────────│         │◀──…──────│ lm_head+argmax│
                  └─────────┘   응답   └─────────┘   응답   └──────────────┘
```

- coordinator는 **첫 워커만** 호출한다. 이후 activation은 워커끼리 직접 넘긴다(체인).
- 마지막 워커(tail)가 토큰을 뽑고, 그 결과가 중첩된 gRPC 응답을 따라 coordinator로 돌아온다.
- 각 워커는 자기 stage(primary) 외에 다른 stage의 가중치(backup)를 미리 올려 둘 수 있다.

| 용어 | 뜻 |
|---|---|
| stage | 한 장치가 맡는 연속된 레이어 구간. 1부터 세고 양 끝을 포함 |
| Ψ (placement) | stage의 순서 있는 목록 |
| R (recovery table) | `R[j] = k`: 장치 j가 죽으면 k가 이어받음 |
| head stage | 레이어 1부터 시작하는 첫 stage. 나머지는 non-head stage |
| position | 생성 단계 번호. 0은 prefill, 1부터 decode |
| slot | KV cache 안의 토큰 자리. prefill 한 번이 프롬프트 길이만큼의 slot을 만들므로 position과 다름 |

---

## 2. 디렉터리 구조

```
RADP/
├── radp/                 메인 패키지 (3장)
│   ├── common/           공통 타입, 모델 로드, gRPC 정의
│   ├── coordinator/      스케줄링, 추론 구동, 장애 복구
│   ├── worker/           stage 실행, KV 보관
│   ├── profiler/         레이어 시간·메모리 측정
│   └── cli/              실행 명령 3개
├── experiments/          측정 드라이버와 오프라인 분석
├── deploy/               Ansible 배포 (inventory.ini, group_vars/all.yml은 비밀값이 있어 gitignored)
├── tests/                pytest. 모델을 받는 테스트는 slow 마커
├── scripts/
│   ├── gen_proto.sh          gRPC stub 생성
│   ├── extract_head_bundle.py  coordinator용 임베딩·head 묶음 추출
│   ├── check_docs.py         문서 점검
│   ├── git-hooks/            commit-msg(커밋 제목 형식), pre-commit(문서 점검, 경고만)
│   └── claude_hooks/         커밋 후 자동 push용 Claude Code 훅 스크립트
├── docs/                 설계 문서와 구조 그림 (과거 기록)
├── AGENTS.md             문서 지도와 작업 규칙
├── PHASES.md             구현 기록 (공개본은 2026-09까지)
├── plan.md               5월 연구 계획 (과거 기록)
└── README.md             빠른 시작
```

---

## 3. 모듈별 책임

### 3.1 `common/`

| 파일 | 책임 |
|---|---|
| [types.py](radp/common/types.py) | `ClusterSpec`, `Stage`, `Placement`, `RecoveryTable`, `DPResult`, `AlternatingResult`, 프로파일 dataclass와 예외 |
| [architectures.py](radp/common/architectures.py) | 모델 패밀리별 차이(block 클래스, 가중치 키, embed/head, RoPE)를 감싸는 어댑터. OPT, LLaMA, Mistral |
| [model_utils.py](radp/common/model_utils.py) | `load_stage_blocks`(필요한 레이어만 로드), `load_head_modules`(임베딩·최종 norm·lm_head만 로드), 크기 추정. safetensors와 bin, 단일 파일과 shard 모두 처리 |
| [tensor_io.py](radp/common/tensor_io.py) | activation 직렬화 (`torch.save`를 메모리 버퍼에 적용) |
| [protocol.py](radp/common/protocol.py) | `WorkerClient`, `CoordinatorClient` (동기 gRPC 클라이언트) |
| [proto/radp.proto](radp/common/proto/radp.proto) | RPC 정의 (아래 표) |
| [logging_utils.py](radp/common/logging_utils.py) | 로거 설정 |

| 서비스 | RPC | 용도 |
|---|---|---|
| Worker | `LoadStage`, `LoadBackup`, `LoadHead`, `SetNextHop` | 배포와 체인 연결 |
| Worker | `RunStage`, `EvictRequest` | 추론, 요청 종료 후 KV 삭제 |
| Worker | `PromoteBackup`, `FetchKV`, `LoadKV` | 복구 |
| Worker | `Ping`, `MeasurePeer`, `ProfileLayers` | 프로파일링 |
| Coordinator | `Generate` | 사용자 요청. 토큰 스트리밍 |
| Coordinator | `Heartbeat` | 생존 신호, 여유 메모리, 장치 종류 |
| Coordinator | `MirrorActivation`, `MirrorKV` | 복구에 쓸 데이터를 평소에 전송 |
| Coordinator | `ResultReady` | async 체인에서 tail이 결과를 직접 반환 |

### 3.2 `coordinator/`

| 파일 | 책임 |
|---|---|
| [server.py](radp/coordinator/server.py) | YAML 파싱, 부팅 순서, 배포, 체인 연결, gRPC 서비스, 생존 장치로 재배치 |
| [gateway.py](radp/coordinator/gateway.py) | **추론과 복구의 중심.** 토큰화, embed, 체인 호출, 장애 판별, 방식별 복구 |
| [scheduler.py](radp/coordinator/scheduler.py) | 배치 DP, R-Ψ 교대 최적화, 장치 부분집합·순서 탐색 |
| [recovery_table.py](radp/coordinator/recovery_table.py) | R 결정. 호스트당 backup 수 제한 지원 |
| [memory_check.py](radp/coordinator/memory_check.py) | 자기 stage + 맡은 backup이 여유 메모리에 들어가는지 검사 |
| [recovery_plan.py](radp/coordinator/recovery_plan.py) | `build_execution_plan`: 죽은 장치 자리에 `R[j]`를 넣은 실행 계획 |
| [profile_orchestrator.py](radp/coordinator/profile_orchestrator.py) | auto 모드에서 워커를 기다리고 레이어·네트워크 프로파일을 수집 |
| [placement_cache.py](radp/coordinator/placement_cache.py) | auto 모드의 배치 결과를 디스크에 저장해 재사용 |
| [failure_detector.py](radp/coordinator/failure_detector.py) | heartbeat 시간 초과 감지와 콜백 |
| [activation_cache.py](radp/coordinator/activation_cache.py) | 요청·stage·position별 입력 activation |
| [parity_cache.py](radp/coordinator/parity_cache.py) | KV-CARE의 패리티 P (k=2면 Q도) |
| [gf256.py](radp/coordinator/gf256.py) | k=2에 필요한 GF(2^8) 연산과 2개 소실 해법 |
| [replica_cache.py](radp/coordinator/replica_cache.py) | Modified DejaVu의 stage별 KV 원본 |
| [sampling.py](radp/coordinator/sampling.py) | greedy, temperature, top-k, top-p |
| [web_api.py](radp/coordinator/web_api.py) | 대시보드와 제어 API (아래 참고) |

`web_api.py`는 **읽기 전용이 아니다**(파일 첫 줄의 설명은 옛 내용). 조회 외에 추론 실행(`/api/generate`), 장애 표시와 해제(`/api/inject_failure`, `/api/revive_device`, `/api/clear_all_failures`), 재배치(`/api/reconfigure`)를 할 수 있고 인증이 없다. `/api/inject_failure`는 라우팅만 바꾸며 워커 프로세스를 죽이지 않는다.

### 3.3 `worker/`

| 파일 | 책임 |
|---|---|
| [stage_runner.py](radp/worker/stage_runner.py) | primary와 backup stage 보유, `(request, stage)`별 `DynamicCache`, block 실행, tail 샘플링, KV 추출·설치 |
| [server.py](radp/worker/server.py) | gRPC 서비스, 다음 워커로 전달, 미러 전송, 실패 위치 표시, 시험용 장애 주입 |
| [heartbeat_sender.py](radp/worker/heartbeat_sender.py) | 주기적 heartbeat |
| [peer_measurer.py](radp/worker/peer_measurer.py) | 다른 워커까지의 대역폭과 지연 측정 |
| [weight_loader.py](radp/worker/weight_loader.py) | 미구현 껍데기. 쓰는 곳 없음 |

`load_primary`가 불리면 이전 계획의 stage, backup, KV를 먼저 버린다. 구간이 같은 stage는 다시 읽지 않고 재사용한다.

### 3.4 `profiler/`와 `cli/`

- [layer_profiler.py](radp/profiler/layer_profiler.py): block을 **하나씩** 올려 합성 입력으로 시간을 재고 내린다. 모델 전체를 올리지 않으므로 8 GB 보드에서도 7B급을 잴 수 있다. 레이어 메모리는 가중치 + KV cache 추정치다.
- [network_profiler.py](radp/profiler/network_profiler.py): 네트워크 프로파일의 JSON 입출력. 실제 측정은 `peer_measurer.py`가 한다.

| 명령 | 동작 |
|---|---|
| `radp-coordinator --config X.yaml` | coordinator 실행 |
| `radp-worker --device-id D --bind H:P [--coord H:P]` | 워커 실행. `--coord`가 있어야 heartbeat와 미러 전송을 함 |
| `radp-profile --model-id M --device-id D --output J` | 이 장치의 레이어 프로파일을 JSON으로 저장 |

---

## 4. 부팅과 배포

`CoordinatorServer.serve()`가 YAML의 `coordinator.schedule_mode`에 따라 순서를 정한다.

| 모드 | 순서 |
|---|---|
| `manual` (기본값) | YAML의 `placement`, `recovery`로 배포 → 장애 감지기와 gRPC 시작 → gateway 생성 |
| `auto` | 감지기와 gRPC 시작 → 모든 워커의 첫 heartbeat 대기 → 레이어·네트워크 프로파일 → 배치 계산 → 배포 → gateway 생성 |

auto 모드의 프로파일부터는 별도 스레드에서 돈다. gateway가 생기기 전의 `Generate`는 `UNAVAILABLE`로 거절된다.

**배치 캐시.** auto 모드는 장치 ID·종류, 모델, 스케줄러 설정이 같으면 저장된 배치를 재사용한다. 측정된 속도와 메모리는 비교하지 않으므로, 보드의 전원 모드만 바뀌면 옛 배치가 그대로 쓰인다. 새로 풀게 하려면 `RADP_PLACEMENT_CACHE`를 빈 값으로 둔다. 캐시가 맞아도 프로파일링은 한다.

**배포 (`deploy()`)**

1. 각 워커에 `LoadStage`
2. 각 워커에 `SetNextHop`으로 다음 워커의 주소와 구간을 알림
3. tail에 `LoadHead`를 보내고 next hop을 비움
4. `R`에 따라 backup 워커에 `LoadBackup`. `eager_backup: false`면 건너뛰는데, 장애 때 가중치를 읽는 기능이 아직 없어 이 설정으로는 복구할 수 없음

**gateway 생성.** coordinator는 임베딩, 최종 norm, lm_head만 올린다. transformer block은 올리지 않는다. 디스크가 작으면 `RADP_HEAD_BUNDLE`로 `extract_head_bundle.py`가 만든 작은 파일을 읽는다.

**in-process 실행.** 한 컴퓨터 안에서 돌릴 때는 `experiments/_harness.py`의 `deploy()`가 stage 배포와 체인 연결을 함께 한다. tail에 head는 올리지 않아 coordinator가 직접 토큰을 뽑는다. `WorkerClient.load_stage`를 직접 부르는 코드는 `wire_chain()`도 불러야 하며, 빠뜨리면 첫 stage만 실행된다.

---

## 5. 정상 추론

```
Generate(prompt, max_tokens, ...)
 └ gateway.generate_streaming
    ├ prefill (position 0): 토큰화 → embed → 4D causal mask ┐
    └ decode (position 1, 2, …): 직전 토큰만 embed           ┤
                                                            ▼
       첫 워커에 보낼 입력을 ActivationCache에 저장 → 첫 워커 RunStage
                                                            ▼
       각 워커의 RunStage
         1. non-head면 받은 입력을 MirrorActivation으로 전송 (응답을 기다리지 않음)
         2. 자기 block 실행, DynamicCache에 KV 추가
         3. RADP_PARITY가 켜진 non-head면 새 slot의 KV를 MirrorKV로 전송 (기다리지 않음)
         4. 다음 워커로 RunStage. tail이면 lm_head + argmax로 토큰 결정
    끝나면 모든 캐시와 워커의 KV 삭제 (EvictRequest)
```

**샘플링은 사실상 greedy다.** `deploy()`가 tail에 항상 head를 올리고 tail은 argmax만 하므로, `Generate`의 `temperature`, `top_k`, `top_p`, `seed`는 무시된다. 이 값들은 tail에 head가 없어 coordinator가 직접 토큰을 뽑을 때만 적용된다.

**입력 미러는 복구 방식과 상관없이 항상 보낸다.** KV 미러는 KV-CARE와 Modified DejaVu에만 필요하고, 워커의 `RADP_PARITY`로 켠다.

**체인 모드** (`coordinator.chain_mode`)

| 모드 | 동작 |
|---|---|
| `sync` (기본값) | 각 워커가 뒤쪽 응답을 기다림. 뒤쪽 실패가 앞으로 전달됨 |
| `async` | 워커가 넘기고 바로 끝냄. tail이 `ResultReady`로 coordinator를 깨움. 뒤쪽 실패는 시간 초과나 heartbeat로만 알 수 있음 |

---

## 6. 장애 복구

### 6.1 감지

| 경로 | 언제 | 하는 일 |
|---|---|---|
| RPC 실패 | 요청 처리 중 | 실패한 워커의 바로 앞 워커가 실패한 구간을 gRPC trailer(`radp-failed-start`, `radp-failed-end`)에 적음. 더 앞의 워커는 그대로 전달. gateway가 그 구간의 원래 주인을 죽은 장치로 표시하고 6.2의 복구를 시작 |
| heartbeat 시간 초과 | 요청이 없을 때도 | 실행 계획을 바꾸고 backup에 `PromoteBackup`. 체인 재연결과 KV 복원은 하지 않으며, 다음 RPC가 실패할 때 이어서 처리 |

trailer가 없으면 직접 호출한 첫 워커를 원인으로 본다. 두 hop 이상 뒤의 워커가 오류 없이 **멈추면** hop마다 시간 제한이 같아 원인을 잘못 지목할 수 있다.

### 6.2 복구 방식

공통 뼈대는 `죽은 장치 표시 → backup 승격 → 체인 재연결(SetNextHop) → KV 복원 → 실패한 position 실행`이다. KV를 되살리는 방법은 coordinator의 `RADP_RECOVERY_MODE`가 정한다.

| 설정 | 논문 이름 | KV를 되살리는 방법 | [gateway.py](radp/coordinator/gateway.py) |
|---|---|---|---|
| `full_replay` (기본값) | Recompute | 모든 워커의 KV를 지우고 처음부터 전체 체인을 재생 | `_recover_from_chain_failure` |
| `surgical` | Petals | 죽은 stage의 입력만 backup에 차례로 재생 | `_recover_surgical` |
| `replicate` | Modified DejaVu | coordinator에 있는 그 stage의 KV를 backup에 설치 | `_recover_replicate` |
| `parity` | KV-CARE, k=1 | 생존 stage의 KV와 P로 계산해 설치 | `_recover_parity` |
| `parity` + `RADP_PARITY_K=2` | KV-CARE, k=2 | P와 Q로 두 stage를 계산해 설치 | `_recover_parity_double` |

Recompute 외의 방식은 살아 있는 워커의 KV를 그대로 둔다. 마지막에는 죽은 stage가 받았던 입력을 backup에 넣어 실패한 position 하나만 실제로 실행한다.

**Reconfigure**(`reactive_replacement`)는 이 설정값이 아니다. `experiments/b1_ft_fleet.py`가 `/api/reconfigure`를 호출하면, coordinator가 생존 장치로 프로파일과 배치를 다시 하고(이때 backup은 두지 않음) 새로 배포한다.

### 6.3 KV-CARE의 동작

**평소: 패리티 쌓기**

각 non-head 워커가 slot마다 자기 KV 열(레이어별 K, V)을 보낸다. coordinator는 slot마다 이를 합친다. 길이가 짧은 stage는 뒤를 0으로 채운다.

```
P[slot] = C₀ ⊕ C₁ ⊕ …                    Cᵢ: i번째 non-head stage의 KV 열
Q[slot] = g⁰·C₀ ⊕ g¹·C₁ ⊕ …  (k=2만)     GF(2^8), 다항식 0x11d, g = 2
```

저장량은 stage 수와 상관없이 가장 큰 열의 k배다. 복제는 모든 열의 합이다. 어떤 stage가 기여했는지도 slot마다 기록해, **모두 도착한 slot만** 복구에 쓴다.

**장애: 한 stage 복원**

1. 살아 있는 non-head stage에서 `FetchKV`로 KV를 하나씩 받아 바로 XOR하고 버린다.
2. 공통 slot 수 N을 정한다. 죽은 stage보다 앞쪽은 실패한 position까지 끝내 slot이 하나 많을 수 있으므로 최솟값을 쓴다.
3. 패리티가 모두 도착했는지, 실패한 position의 입력이 있는지 확인한다.
4. backup을 승격하고 체인을 다시 연결한다.
5. P를 XOR해 죽은 stage의 KV를 얻고 `LoadKV`로 backup에 설치한다.
6. 실패한 position을 backup부터 실행한다.

k=2에서는 1단계에서 응답하지 않는 생존 stage를 **두 번째 장애**로 보고, P와 Q로 두 stage를 함께 복원한다. 이때는 두 stage 중 앞쪽의 backup부터 실행한다.

**확신이 없으면 느린 방식으로 물러난다.** 1~3단계의 검사에 실패하면 Petals 방식으로, 그 방식에 필요한 입력이 모자라면 Recompute로 바꾼다. 검사는 backup 승격 전에 끝나므로 중간 상태가 남지 않는다. Modified DejaVu도 같은 순서로 물러난다.

### 6.4 범위와 한계

- **head stage**는 패리티에 들어가지 않는다. 죽으면 KV-CARE와 Modified DejaVu도 Petals 방식으로 복구한다.
- **마지막 stage(tail)** 가 죽으면 KV-CARE는 Petals 방식으로 물러난다. 뒤에 살아 있는 stage가 없어 공통 slot 수를 확정할 수 없기 때문이다. k=2에서도 두 장애 중 앞쪽 stage보다 뒤에 생존 stage가 있어야 한다.
- **coordinator** 장애는 복구하지 않는다. 패리티와 입력 기록이 모두 coordinator 메모리에 있다.
- **prefill 중 장애**는 복원할 KV가 없어 죽은 stage부터 prefill을 다시 실행한다.
- 패리티와 복제는 `float32`, `float16`만 지원한다.
- backup은 stage당 하나다. 죽은 장치의 backup도 죽어 있으면 `NoRecoveryError`가 난다.
- 세 캐시의 기본 한도는 각각 256 MiB다. 넘으면 오래된 **요청 단위**로 버린다. 패리티와 복제 캐시는 마지막 남은 요청을 버리지 않지만 입력 캐시는 버릴 수 있다.

---

## 7. 배치 알고리즘

바깥에서 안쪽 순서로 세 겹이다. 모두 [scheduler.py](radp/coordinator/scheduler.py)에 있다.

### 7.1 장치 선택: `solve_alternating_best_order`

auto 모드가 부르는 진입점이다. 장치 2개 이상의 **모든 부분집합과 순서**에 대해 7.2를 풀고 가장 좋은 것을 고른다. 느린 장치를 빼는 편이 나으면 뺀다. 동점이면 빠른 장치에 레이어를 더 준 배치를 고른다. 장치가 `max_search_devices`(기본 8)보다 많으면 탐색 없이 주어진 순서로 한 번만 푼다.

### 7.2 R과 Ψ를 번갈아 풀기: `solve_alternating`

```
Ψ = 균등 배치 (이 배치로 R을 만들 수 없으면 backup을 무시한 DP 결과로 대체)
최대 10번 반복:
    R  = determine_recovery_table(Ψ)
    Ψ' = DP(R, backup 크기는 Ψ 기준)
    Ψ'가 자기 backup 부담까지 메모리에 들어가면 최선 후보로 기록
    R과 Ψ가 그대로고 메모리 조건도 맞으면 종료
수렴하지 않으면 기록해 둔 최선 후보를 반환
```

### 7.3 레이어 나누기: `_forward`

장치 순서가 정해진 상태에서, 레이어 1..y를 앞의 n개 장치에 나누는 최적값을 DP로 구한다. 칸마다 stage 시간의 (합, 최댓값)을 저장하고 `optimization_mode`로 비교한다.

| 모드 | 최소화하는 값 | SLO(TBT) |
|---|---|---|
| `throughput` (기본값) | 가장 느린 stage의 시간 | stage마다 강제 |
| `latency` | 모든 stage 시간의 합 | 결과에 대해 경고만 |
| `blended` | 합 + `blend_alpha` × 최댓값 | 결과에 대해 경고만 |

```
stage 비용 = Σ 레이어 시간 × 동시성 배수 + 앞 장치에서 오는 통신 시간
통신 시간  = activation_bytes / 대역폭 + 지연 + hop_overhead_seconds
메모리 조건 = 자기 stage + 맡은 backup ≤ heartbeat로 받은 여유 메모리
```

첫 stage에는 통신 시간이 없다. `target_concurrency`가 1이면 동시성 배수도 1이다.

### 7.4 backup 정하기: `determine_recovery_table`

장치 j의 backup은 메모리가 되는 장치 중 `가중치 전송 시간 + 그 stage를 한 번 실행하는 시간`이 가장 짧은 k다.

| `max_backups_per_host` | 방법 |
|---|---|
| 없음 또는 0 (기본값) | j를 차례로 보며 가장 싼 k를 고름. 한 장치에 여러 backup이 몰릴 수 있음 |
| 1 이상 | 후보가 적은 stage부터 되돌아가며 탐색(backtracking). 처음 찾은 완전한 배정을 쓰므로 비용이 최소라는 보장은 없음 |

`backup_placement: false`면 R을 비운다.

---

## 8. 설정

fleet의 설정 파일은 [deploy/](deploy/README.md)의 Ansible 템플릿이 만든다. YAML 키 전체와 기본값은 `server.py`의 `CoordinatorConfig`에 있다. `ClusterSpec`의 `backup_hosts`와 `stage_count_penalty_seconds`는 YAML로 바꿀 수 없고 분석 코드에서만 쓴다.

| 환경 변수 | 대상 | 뜻 |
|---|---|---|
| `RADP_RECOVERY_MODE` | coordinator | 복구 방식 (6.2) |
| `RADP_PARITY_K` | coordinator | 1(기본값) 또는 2 |
| `RADP_HEAD_BUNDLE` | coordinator | 임베딩·head 묶음 파일 |
| `RADP_PLACEMENT_CACHE` | coordinator | 배치 캐시 경로. 빈 값이면 끔 |
| `RADP_CONFIG`, `RADP_WEB_PORT` | coordinator | 명령행 인자의 기본값. 포트가 0이면 web API를 켜지 않음 |
| `RADP_PARITY` | 워커 | KV 미러 전송. **KV-CARE와 Modified DejaVu 모두 필요** |
| `RADP_DEVICE_ID`, `RADP_BIND`, `RADP_COORD`, `RADP_HEARTBEAT_INTERVAL_S`, `RADP_TORCH_DEVICE`, `RADP_DTYPE`, `RADP_DEVICE_CLASS` | 워커 | 명령행 인자의 기본값 |
| `RADP_FAULT_INJECTION`, `RADP_FAULT_SPEC` | 워커 | 시험용 장애 주입. 평소에는 꺼 둠 |

`RADP_PARITY` 없이 `parity`나 `replicate`를 쓰면 복구가 Petals 방식으로 물러난다. 토큰은 맞게 나오므로 출력만으로는 알 수 없다. coordinator는 decode까지 간 요청이 끝날 때 KV를 한 번도 보내지 않은 워커를 `no KV ever arrived from [...]` 경고로 알린다. 측정할 때는 `PARITY reconstruct:` 같은 복원 로그도 확인한다(`b1_ft_fleet.py`는 자동으로 확인).

---

## 9. 동시 요청

- coordinator와 워커의 gRPC 서버는 각각 스레드 16개를 쓴다.
- 요청마다 ID가 다르고, 워커의 KV는 `(request, stage)`로 나뉜다. 실행 계획과 캐시는 lock으로 보호한다.
- async 체인에서는 같은 요청의 단계가 겹치지 않도록 요청별 lock을 추가로 쓴다.

---

## 10. 확장하기

| 하고 싶은 일 | 고칠 곳 |
|---|---|
| 모델 패밀리 추가 | [architectures.py](radp/common/architectures.py)의 `ModelArchitecture`를 구현하고 `_REGISTRY`에 등록. `make_head_modules`도 필요 |
| 샘플링 방식 추가 | [sampling.py](radp/coordinator/sampling.py). 실제 배포에 적용하려면 tail의 argmax(`run_tail_and_sample`)도 고쳐야 함 |
| 복구 방식 추가 | gateway에 `_recover_*`를 만들고 `recovery_mode` 검사와 `_recover_from_chain_failure`의 분기에 추가. KV를 새로 저장하면 `record_kv`도 수정 |
| 비교용 배치 추가 | `experiments/_harness.py`의 `greedy_placement` 옆 |
| RPC 변경 | `radp.proto`를 고치고 `uv run bash scripts/gen_proto.sh` 실행 |

non-head stage의 KV를 읽을 때는 `cache.get_seq_length(layer_idx=start-1)`처럼 자기 첫 레이어를 지정해야 한다. 기본값인 레이어 0은 비어 있어 위치가 조용히 틀어진다.

---

## 11. 실행과 테스트

```bash
uv sync --extra dev
uv run bash scripts/gen_proto.sh
git config core.hooksPath scripts/git-hooks

uv run pytest -q            # 기본: slow 제외
uv run pytest -m slow       # 작은 모델을 내려받는 통합 테스트
uv run ruff check radp tests experiments
uv run mypy radp
```

| 용도 | 스크립트 |
|---|---|
| fleet 복구 지연 | `experiments/b1_ft_fleet.py` |
| fleet 보호 비용 (정상 상태 속도) | `experiments/b1_steady_7b.py` |
| 무인 측정 | `experiments/campaign_20261205.sh` |
| 배치 가능성·최적성 분석 (보드 불필요) | `experiments/d29_*.py`, `experiments/placement_*.py` |
| 한 컴퓨터 안에서 복구 방식 비교 | `experiments/b1_ft_baselines.py` |
| 한 컴퓨터 안에서 기본 동작 확인 | `experiments/run_normal.py`, `experiments/run_failure.py`, `experiments/run_concurrent.py` |
| 배치 알고리즘만 비교 (서버 없음) | `experiments/run_algorithm.py` |

---

## 12. 지원 범위

| 항목 | 상태 |
|---|---|
| 모델 | OPT, LLaMA, Mistral 어댑터. fleet에서는 OPT-6.7B, OPT-350M을 측정 |
| 정밀도 | float32, float16, bfloat16. KV 복원은 float32, float16만. int4는 구현되지 않음 |
| 라이브러리 | transformers 4.40 이상 4.51 미만. Jetson용 torch와 맞추기 위한 제한 |
| 장치 | CPU, CUDA(Jetson). MPS는 검증하지 않음 |
| 장애 | non-head stage 1개, `RADP_PARITY_K=2`면 2개까지 재계산 없이 복원. tail 등 예외는 6.4 |
