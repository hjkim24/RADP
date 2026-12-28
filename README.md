# RADP / KV-CARE

이종 Jetson 엣지 fleet에서 LLM을 파이프라인으로 나눠 추론하고, 추론 도중 장치가 죽어도 KV cache를 복원해 이어 가는 시스템. RADP는 저장소·코드 이름, KV-CARE는 논문에서 쓰는 이름이다.

- 문서 안내와 규칙: [AGENTS.md](AGENTS.md)
- 코드 구조: [ARCHITECTURE.md](ARCHITECTURE.md)
- 구현·실험 기록 (2026-09까지): [PHASES.md](PHASES.md)
- Fleet 배포: [deploy/README.md](deploy/README.md)

## 개발 환경

```bash
uv sync --extra dev
uv run bash scripts/gen_proto.sh             # gRPC 스텁 생성
git config core.hooksPath scripts/git-hooks  # 커밋 메시지 검증

uv run ruff check radp tests
uv run mypy radp
uv run pytest -q                             # 단위 테스트
uv run pytest -m slow                        # 통합 테스트 (HF 모델 다운로드)
```

## 실행

Fleet에서는 Ansible이 설정(`/etc/radp/cluster.yaml`)과 systemd 서비스를 만든다. 설정 형식은 `deploy/roles/radp-coordinator/templates/cluster.yaml.j2`를 본다.

```bash
uv run radp-coordinator --config <cluster.yaml>
uv run radp-worker --coord <host:port> --bind <host:port> --device-id <id>
```

## 디렉터리

```
radp/          # common · coordinator · worker · profiler · cli
experiments/   # 측정 드라이버와 분석 (결과는 experiments/results/, git 제외)
tests/         # pytest
deploy/        # Ansible playbook
paper/         # 원고 v4 (Overleaf 연결)
docs/          # 설계 문서와 모의 심사 기록
```
