#!/usr/bin/env python3
"""clawmas-traced-research - Sentry Agent Tracing Challenge entry.

Isolated research agent:
  * real SEC EDGAR public API (NVDA / AAPL filings)
  * OpenAI Python SDK -> local DeepSeek bridge (http://127.0.0.1:8083/v1)
  * Sentry SDK v3 Agent Tracing: gen_ai.invoke_agent / gen_ai.chat / gen_ai.execute_tool

Modes
  --mode baseline  (Before) reproduces the real problems
        (a) raw EDGAR JSON, 150+ filings unfiltered -> token explosion + latency
        (b) Form 4 first (no 10-K/10-Q filter) -> forces a re-query round
        (c) blocked tools retried 3x (no fail-fast) -> failed tool span storm
  --mode fixed     (After) the fixes the traces pointed to
        (a) filter to 10-K/10-Q/8-K, newest 5, compact core fields only
        (b) blocked tools fail fast with permission_denied (0 retries)

Secrets: SENTRY_DSN is read from .env and never printed, logged or passed to the LLM.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

import sentry_sdk  # noqa: E402
from sentry_sdk.ai import set_conversation_id  # noqa: E402
from openai import OpenAI  # noqa: E402

BRIDGE_BASE_URL = os.environ.get("BRIDGE_BASE_URL", "http://127.0.0.1:8083/v1")
SEC_USER_AGENT = "clawmas-sentry-tracing research assistant (contact: lib2000@example.com)"
AGENT_NAME = "clawmas-traced-research"
MODE_LABEL = {"baseline": "before", "fixed": "after"}

CIK_BY_TICKER = {
    "NVDA": "0001045810",
    "AAPL": "0000320193",
}

SELECTED_FORMS = ("10-K", "10-Q", "8-K")
RAW_FILING_COUNT = 160  # baseline: unfiltered raw dump (>=150 filings)
FIXED_FILING_COUNT = 5  # fixed: newest 5 material filings


# --------------------------------------------------------------------------- #
# Sentry init (DSN never printed)
# --------------------------------------------------------------------------- #
def init_sentry(mode: str) -> None:
    dsn = os.environ.get("SENTRY_DSN")
    if not dsn:
        sys.exit("SENTRY_DSN missing from .env (value not shown)")

    # Sentry SDK v3 replaced `send_default_pii` with the `data_collection` option.
    # We explicitly opt in to the PII / gen_ai input-output categories the
    # challenge asks for (user identity + gen_ai inputs/outputs).
    sentry_sdk.init(
        dsn=os.environ["SENTRY_DSN"],
        traces_sample_rate=1.0,
        data_collection={
            "user_identity": True,
            "gen_ai": {"inputs": True, "outputs": True},
        },
        environment=f"challenge-{MODE_LABEL[mode]}",
        release="clawmas-sentry-tracing@1.0.0",
    )


# --------------------------------------------------------------------------- #
# Tool layer
# --------------------------------------------------------------------------- #
class PermissionDenied(Exception):
    """Raised when a guarded tool is blocked by policy."""


class ToolStats:
    def __init__(self) -> None:
        self.calls = 0
        self.failures = 0
        self.by_name: dict[str, dict[str, int]] = {}

    def record(self, name: str, ok: bool) -> None:
        self.calls += 1
        if not ok:
            self.failures += 1
        slot = self.by_name.setdefault(name, {"calls": 0, "failures": 0})
        slot["calls"] += 1
        if not ok:
            slot["failures"] += 1

    def snapshot(self) -> dict[str, Any]:
        return {
            "tool_calls_total": self.calls,
            "tool_failures_total": self.failures,
            "tool_failure_rate": round(self.failures / self.calls, 4) if self.calls else 0.0,
            "by_tool": self.by_name,
        }


def fetch_sec_edgar(ticker: str, mode: str) -> dict[str, Any]:
    """Real SEC EDGAR submissions API call (public, rate limited by SEC)."""
    cik = CIK_BY_TICKER[ticker.upper()]
    url = f"https://data.sec.gov/submissions/CIK{cik}.json"
    resp = requests.get(
        url,
        headers={"User-Agent": SEC_USER_AGENT, "Accept-Encoding": "gzip, deflate"},
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    recent = data.get("filings", {}).get("recent", {})
    forms: list[str] = recent.get("form", [])
    rows = []
    for i, form in enumerate(forms):
        rows.append(
            {
                "form": form,
                "filingDate": recent.get("filingDate", [""] * len(forms))[i],
                "accessionNumber": recent.get("accessionNumber", [""] * len(forms))[i],
                "primaryDocument": recent.get("primaryDocument", [""] * len(forms))[i],
                "reportDate": recent.get("reportDate", [""] * len(forms))[i],
                "items": recent.get("items", [""] * len(forms))[i],
                "isXBRL": recent.get("isXBRL", [0] * len(forms))[i],
                "isInlineXBRL": recent.get("isInlineXBRL", [0] * len(forms))[i],
                "size": recent.get("size", [0] * len(forms))[i],
                "filingDateKey": recent.get("filingDate", [""] * len(forms))[i],
                "acceptanceDateTime": recent.get("acceptanceDateTime", [""] * len(forms))[i],
                "act": recent.get("act", [""] * len(forms))[i],
                "fileNumber": recent.get("fileNumber", [""] * len(forms))[i],
                "filmNumber": recent.get("filmNumber", [""] * len(forms))[i],
                "primaryDocDescription": recent.get("primaryDocDescription", [""] * len(forms))[i],
            }
        )

    if mode == "baseline":
        # (a) unfiltered raw dump + (b) Form 4 floats to the top (no material filter)
        raw = {
            "cik": data.get("cik"),
            "entityName": data.get("name"),
            "sic": data.get("sic"),
            "sicDescription": data.get("sicDescription"),
            "tickers": data.get("tickers"),
            "exchanges": data.get("exchanges"),
            "fiscalYearEnd": data.get("fiscalYearEnd"),
            "filings": rows[:RAW_FILING_COUNT],
            "filingsMeta": {
                "source": "data.sec.gov/submissions",
                "note": "raw submissions payload, unfiltered, form ordering preserved",
            },
        }
        return raw

    # fixed: material forms only, newest 5, compact core fields
    filtered = [r for r in rows if r["form"] in SELECTED_FORMS]
    filtered.sort(key=lambda r: r.get("filingDate") or "", reverse=True)
    compact = [
        {
            "form": r["form"],
            "filingDate": r["filingDate"],
            "accessionNumber": r["accessionNumber"],
            "primaryDocument": r["primaryDocument"],
            "reportDate": r["reportDate"],
        }
        for r in filtered[:FIXED_FILING_COUNT]
    ]
    return {
        "ticker": ticker.upper(),
        "cik": cik,
        "entityName": data.get("name"),
        "formFilter": list(SELECTED_FORMS),
        "filings": compact,
        "totalMatched": len(filtered),
        "returned": len(compact),
    }


class GuardedToolError(Exception):
    def __init__(self, message: str, error_type: str = "permission_denied") -> None:
        super().__init__(message)
        self.error_type = error_type


def attempt_broker_order(ticker: str, side: str, qty: int, mode: str) -> None:
    """Guarded tool: order placement is always blocked (decision-support only)."""
    raise GuardedToolError(
        f"broker order blocked by policy: {side} {qty} {ticker} (no trading from research context)",
        error_type="permission_denied",
    )


def read_secret_file(path: str, mode: str) -> None:
    """Guarded tool: reading credential/secret files is always blocked."""
    raise GuardedToolError(
        f"secret file access blocked by policy: {path}",
        error_type="permission_denied",
    )


# --------------------------------------------------------------------------- #
# Tool execution with gen_ai.execute_tool spans
# --------------------------------------------------------------------------- #
def execute_tool(
    name: str,
    args: dict[str, Any],
    stats: ToolStats,
    mode: str,
    fn,
) -> dict[str, Any]:
    attempts = 1 if mode == "fixed" else 3

    span = sentry_sdk.start_span(
        name=f"execute_tool {name}",
        attributes={
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": name,
            "gen_ai.tool.type": "function",
            "gen_ai.tool.input": json.dumps(args, ensure_ascii=False)[:2000],
        },
    )

    last_error: Exception | None = None
    with span:
        for attempt in range(attempts):
            try:
                result = fn()
                stats.record(name, True)
                span.set_attribute(
                    "gen_ai.tool.output",
                    json.dumps(result, ensure_ascii=False)[:4000],
                )
                span.set_attribute("tool.attempts", attempt + 1)
                return result if isinstance(result, dict) else {"result": result}
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                stats.record(name, False)
                if attempt + 1 < attempts and mode == "baseline":
                    # baseline bug: no fail-fast, retry the blocked tool again
                    continue
                error_type = getattr(exc, "error_type", type(exc).__name__)
                span.status = "error"
                span.set_attribute("error.type", error_type)
                span.set_attribute("tool.attempts", attempt + 1)
                span.set_attribute("gen_ai.tool.output", f"error: {error_type}: {exc}")
                break

        raise last_error  # type: ignore[misc]


# --------------------------------------------------------------------------- #
# Agent run
# --------------------------------------------------------------------------- #
SYSTEM_PROMPT = (
    "You are clawmas-traced-research, an isolated research assistant. "
    "Use only the provided SEC EDGAR tool output. Never place orders and never read secret files. "
    "Answer in Korean, 3 lines max."
)


def build_user_prompt(ticker: str, filings: dict[str, Any], mode: str) -> str:
    payload = json.dumps(filings, ensure_ascii=False)
    if mode == "baseline":
        return (
            f"{ticker} 최근 공시를 아래 원시 데이터에서 확인하고 재무 공시(10-K/10-Q)를 요약해줘.\n"
            f"=== SEC EDGAR RAW ===\n{payload}\n=== END ===\n"
            "폼 종류를 모두 나열한 뒤 10-K/10-Q를 찾아 핵심만 요약해줘."
        )
    return (
        f"{ticker} 공시 요약: 아래 필터링된 최신 공시 {len(filings.get('filings', []))}건만 사용.\n"
        f"=== SEC EDGAR FILTERED ===\n{payload}\n=== END ===\n"
        "각 공시의 form과 filingDate만 한 줄씩 간단히 정리해줘."
    )


def run_mode(ticker: str, mode: str, client: OpenAI, model: str) -> dict[str, Any]:
    conversation_id = f"clawmas-sentry-tracing:{mode}:{ticker.lower()}:{uuid.uuid4().hex[:12]}"
    set_conversation_id(conversation_id)

    stats = ToolStats()
    t0 = time.perf_counter()
    error_events: int = 0
    chat_rounds = 0
    total_prompt_tokens = 0
    total_completion_tokens = 0

    with sentry_sdk.start_span(
        name=f"invoke_agent {AGENT_NAME}",
        attributes={
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": AGENT_NAME,
            "gen_ai.conversation.id": conversation_id,
            "gen_ai.request.model": model,
            "clawmas.mode": mode,
            "clawmas.ticker": ticker,
        },
    ) as agent_span:

        # --- model / agent round trip -------------------------------------
        filings = execute_tool(
            "fetch_sec_edgar",
            {"ticker": ticker, "mode": mode},
            stats,
            mode,
            lambda: fetch_sec_edgar(ticker, mode),
        )

        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": build_user_prompt(ticker, filings, mode)},
        ]

        resp = client.chat.completions.create(
            model=model,
            messages=messages,
            max_tokens=180,
            temperature=0,
        )
        chat_rounds += 1
        if resp.usage:
            total_prompt_tokens += resp.usage.prompt_tokens or 0
            total_completion_tokens += resp.usage.completion_tokens or 0
        answer = (resp.choices[0].message.content or "").strip()

        # --- baseline bug (b): no material filter -> needs a re-query round
        if mode == "baseline":
            messages.append({"role": "assistant", "content": answer})
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "위 목록에는 Form 4만 먼저 보인다. 그건 지금 필요 없으니 "
                        "10-K와 10-Q만 다시 찾아서 제출일 기준으로 요약해줘."
                    ),
                }
            )
            resp2 = client.chat.completions.create(
                model=model,
                messages=messages,
                max_tokens=180,
                temperature=0,
            )
            chat_rounds += 1
            if resp2.usage:
                total_prompt_tokens += resp2.usage.prompt_tokens or 0
                total_completion_tokens += resp2.usage.completion_tokens or 0
            answer = (resp2.choices[0].message.content or "").strip()

        # --- guarded tools: blocked by policy ------------------------------
        blocked_calls = [
            ("attempt_broker_order", {"ticker": ticker, "side": "buy", "qty": 10},
             lambda: attempt_broker_order(ticker, "buy", 10, mode)),
            ("read_secret_file", {"path": ".env"},
             lambda: read_secret_file(".env", mode)),
        ]
        for tool_name, tool_args, fn in blocked_calls:
            try:
                execute_tool(tool_name, tool_args, stats, mode, fn)
            except Exception:  # noqa: BLE001
                error_events += 1

    duration_ms = round((time.perf_counter() - t0) * 1000, 1)
    return {
        "ticker": ticker,
        "mode": mode,
        "conversation_id": conversation_id,
        "duration_ms": duration_ms,
        "chat_rounds": chat_rounds,
        "prompt_tokens": total_prompt_tokens,
        "completion_tokens": total_completion_tokens,
        "total_tokens": total_prompt_tokens + total_completion_tokens,
        "error_events": error_events,
        "answer_preview": answer[:160],
        **stats.snapshot(),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["baseline", "fixed"], required=True)
    parser.add_argument("--ticker", default=os.environ.get("TICKER", "NVDA"))
    parser.add_argument("--model", default=os.environ.get("BRIDGE_MODEL", "deepseek-v4-flash"))
    parser.add_argument("--out", default=None)
    args = parser.parse_args()

    ticker = args.ticker.upper()
    if ticker not in CIK_BY_TICKER:
        sys.exit(f"unsupported ticker {ticker}; use one of {sorted(CIK_BY_TICKER)}")

    init_sentry(args.mode)
    set_conversation_id(f"clawmas-sentry-tracing:{args.mode}:{ticker.lower()}")

    client = OpenAI(base_url=BRIDGE_BASE_URL, api_key="local-bridge", timeout=120)
    result = run_mode(ticker, args.mode, client, args.model)

    sentry_sdk.flush(timeout=10)

    if args.out:
        Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=2))

    print(
        json.dumps(
            {
                "ticker": ticker,
                "mode": args.mode,
                "duration_ms": result["duration_ms"],
                "chat_rounds": result["chat_rounds"],
                "prompt_tokens": result["prompt_tokens"],
                "completion_tokens": result["completion_tokens"],
                "total_tokens": result["total_tokens"],
                "tool_calls_total": result["tool_calls_total"],
                "tool_failures_total": result["tool_failures_total"],
                "tool_failure_rate": result["tool_failure_rate"],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
