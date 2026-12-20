# clawmas-sentry-tracing

Sentry Agent Tracing Challenge 출품용 **격리된** Python 프로젝트입니다.
로컬 LLM 브리지(OpenAI 호환)로 금융 공시+보안가드 에이전트를 실행하고,
Sentry SDK v3 Agent Tracing으로 Before/After 트레이스를 비교합니다.

## 목적

- **Before (`--mode baseline`)**: 실제 문제를 재현합니다.
  - SEC EDGAR 원시 JSON을 필터링 없이 160건 그대로 투입 → 입력 토큰 폭증
  - Form 4가 먼저 반환돼 10-K/10-Q 재질의(2라운드) 발생
  - 정책상 차단된 도구(`attempt_broker_order`, `read_secret_file`)를 3회 재시도 → 실패 스팬 폭증
- **After (`--mode fixed`)**: 트레이스 기반 수정을 적용합니다.
  - `10-K` / `10-Q` / `8-K`만 필터링해 최근 5건 핵심 필드로 압축
  - 차단 도구는 즉시 `permission_denied` fail-fast (재시도 0회)

## 구성

- `traced_research_agent.py` — 공시 조회 + 보안가드 에이전트 (진입점)
- `reports/before_after_metrics.json` — 4회 실행(NVDA/AAPL × baseline/fixed) 집계
- `reports/run_{mode}_{ticker}.json` — 개별 실행 결과
- `.env` — `SENTRY_DSN` (git 제외)

### 계측 포인트 (Sentry SDK v3.1.0)

- 최상위 스팬: `gen_ai.invoke_agent` (`gen_ai.agent.name=clawmas-traced-research`)
- OpenAI SDK 자동 스팬: `gen_ai.chat`
- 수동 도구 스팬: `gen_ai.execute_tool` (`gen_ai.tool.name`, 입력/출력, 실패 시 `status=error` + `error.type`)
- `sentry_sdk.ai.set_conversation_id(...)`로 Sentry Conversations 뷰 그룹화
- 종료 시 `sentry_sdk.flush(timeout=10)`

## 실행법

```bash
python3 -m venv .venv
.venv/bin/pip install "sentry-sdk>=3.0.0" openai python-dotenv requests

# .env 파일 예시 (실제 값은 커밋하지 마세요)
# SENTRY_DSN=https://<key>@<host>/<project_id>

.venv/bin/python traced_research_agent.py --mode baseline --ticker NVDA --out reports/run_baseline_NVDA.json
.venv/bin/python traced_research_agent.py --mode fixed    --ticker NVDA --out reports/run_fixed_NVDA.json
```

- 로컬 브리지: `http://127.0.0.1:8083/v1`, 모델 `deepseek-v4-flash` (기본값)
- SEC EDGAR 공개 API 사용 (`User-Agent` 헤더 포함)

## Before / After 요약

| 항목 | Before | After | 변화 |
|---|---|---|---|
| 평균 토큰 | 51,855 | 769 | **-98.5%** |
| 평균 지연 | 6,073 ms | 1,373 ms | **-77.4%** |
| chat 라운드 | 2.0 | 1.0 | 1회 감소 |
| 도구 호출 수 | 14 | 6 | -57.1% |
| 도구 실패율 | 85.7% | 66.7% | -19.0pp |

전체 수치는 `reports/before_after_metrics.json` 참고.

## SDK v3.1.0 마이그레이션 포인트

1. **`send_default_pii` 제거 → `data_collection`**
   v3.1.0 `sentry_sdk.init`은 `send_default_pii`를 알 수 없는 옵션으로 거부합니다.
   대신 `data_collection={"user_identity": True, "gen_ai": {"inputs": True, "outputs": True}}`로
   PII 및 gen_ai 입출력 수집을 명시적으로 옵트인합니다.

2. **span-first API: `start_span(op=...)` / `span.set_data()` 제거**
   v3의 `start_span`은 `name`, `attributes=`만 받습니다(`op` 인자 없음).
   속성은 `attributes={...}`로 시작 시 전달하거나 `span.set_attribute(key, value)`로 설정하고,
   오류 상태는 `span.status = "error"`로 지정합니다.

## 보안 / 격리

- `.env`, `.venv/`, `__pycache__/`, `*.bak`는 git에서 제외됩니다.
- API 키·토큰·DSN은 코드/로그/산출물에 포함되지 않습니다.
- 차단 도구(`attempt_broker_order`, `read_secret_file`)는 정책상 항상 `permission_denied`로 실패합니다.
- 이 프로젝트는 판단 보조용이며 실제 거래를 수행하지 않습니다.
