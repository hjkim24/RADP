# AGENTS.md — RADP/KV-CARE 에이전트 컨텍스트

RADP는 저장소·코드의 내부 이름이고, 논문에서 제안 시스템은 **KV-CARE**로 표기한다. 이종 Jetson 엣지 fleet의 분산 LLM 추론이 대상이며 fault tolerance가 중심이다. 제출 타깃은 **IEEE Transactions on Mobile Computing (TMC)** 이다(2026-11-10부터).

**사실마다 원본은 한 곳이다.** 다른 문서에는 값을 옮겨 적지 말고 원본을 링크한다. 특히 측정값은 이 파일과 `STATUS.md`에 적지 않는다.

## 무엇을 어디서 보나

| 알고 싶은 것 | 원본 | 주의 |
|---|---|---|
| 지금 뭘 하고 있고 뭐가 막혔나 | `STATUS.md` | 끝난 일은 `PHASES.md`로 옮기고 지운다 |
| 어떤 측정값을 쓰나 | `experiments/results/RESULTS_MANIFEST.md` | "사용" 행만 쓴다. "보류"·"폐기"는 원고에 넣지 않는다 |
| 현재 원고 | `paper_v5/main.tex`과 이것이 input하는 `sections/*.tex` | `paper/`는 v4이고 Overleaf와 연결돼 있다. v5로 교체하기 전에는 고치지 않는다 |
| 원고 작업 문서 (수치 변경, 수정 대응, 실험 계획) | `STATUS.md`의 "작업 문서" | |
| 무엇을 언제 했나 | `PHASES.md`의 뒤쪽 섹션 | 공개 저장소의 사본은 2026-09까지이고, 이후 기록은 비공개 쪽에서만 이어 쓴다. 각 섹션은 당시 기록이다. 옛 섹션의 "현재"를 지금으로 읽지 말 것 |
| fleet 설정 (배치, backup, heartbeat) | `deploy/group_vars/all.yml`, 실제 적용값은 ax-1의 `/etc/radp/cluster.yaml` | 비밀값이 있으므로 인용·커밋 금지 |
| 코드 구조 | `ARCHITECTURE.md` | |
| 선행연구 | `paper/refs/PAPERS.md` | |

`experiments/REPORT.md`(9월까지의 측정)와 `plan.md`(5월 연구 계획)는 과거 기록이다. 8월 측정은 클럭 고정 전이고 backup 배치도 달라 12월 측정과 섞지 않는다.

## 논문 이름 ↔ 코드 식별자

| 논문/덱/figure 이름 | 코드 식별자 (`recovery_mode` 등) | 내용 |
|---|---|---|
| **KV-CARE** (우리 방식) | `parity` (k=1), 드라이버·결과에서 `raid6` (k=2, `RADP_PARITY_K=2`) | cross-stage GF 패리티. 구현 범위는 k=1, 2 |
| **Recompute** | `full_replay` | 전체 재계산 |
| **Petals** | `surgical` | 실패한 stage의 입력 재생 |
| **Modified DejaVu** (표에서는 Mod. DejaVu) | `replicate` | 전체 KV 복제, 복제본은 coordinator에 보관 |
| **Reconfigure** | `reactive_replacement` | re-solve + cold restart |

- 표시 이름의 원본은 `figures/_names.py`의 `NAME`이다.
- **코드 식별자는 rename 금지**: `recovery_mode` 값, `RADP_PARITY_K`, 결과 JSON의 `t["mode"]`, `ReplicaCache`/`ParityCache`.
- **Reconfigure ≠ SpotServe**: Reconfigure는 re-solve + cold reload + position 0 재생이다. SpotServe(ASPLOS'24)는 cold restart를 일부러 피한다. "왜 서빙이 naive reconfiguration을 피하나"의 근거로만 인용한다.

## 상시 규칙

- 새 feature/phase 완료 시 `PHASES.md`에 섹션을 추가하고 `STATUS.md`를 갱신한다.
- 문서를 고친 뒤 `scripts/check_docs.py`를 돌린다(커밋할 때도 자동으로 돌며, 경고만 하고 막지는 않는다).
- `paper/refs`에 PDF 추가 시 `paper/refs/PAPERS.md`에 항목 + 파일명 `{System}_{Title-With-Dashes}.pdf`.
- Overleaf 반영은 저장소 루트의 `./sync-overleaf "커밋 메시지"`로만 한다. 이 스크립트는 **`paper/`만** 보낸다(`paper_v5/`는 보내지 않음).
- `hjkim24/RADP`는 **공개 저장소**다. `.git/info/exclude`에 적힌 비공개 파일은 공개 쪽에 커밋하지 않고, 공개 파일에 그 내용이나 이름을 적지도 않는다. 비공개 파일과 `experiments/results/`는 제자리에 두고, 고친 뒤 `./sync-private "메시지"`로 비공개 저장소에 올린다(이력은 `.private-git`).
- 지도교수 방침: FT를 중심축으로(2026-07-16). network overhead는 논문에서 제외(2026-07-30).
