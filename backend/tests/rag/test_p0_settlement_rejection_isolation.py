"""P0 返工：rerank 单笔结算异常不得停掉整个受控执行器（D1／D2）。

复现链路（修复前）：
  1. rerank 已真实发出（预留 → POST → 结算）；
  2. 供应商返回的 ``total_tokens`` 超过单请求上界 ``RERANK_TOTAL_TOKENS_CAP=6000``；
  3. ``BudgetLedger.settle_usage`` 写 ``status=unknown`` 的保守 result 并抛
     ``SettlementNotReleasable``；
  4. ``_ControlledBudget.settle_usage`` 把该异常当作“失败即停”，置 ``_stopped=True``；
  5. 本请求的后续步骤与**下一笔合规请求**都在 ``_begin`` 被 ``ControlledRefused`` 拒绝，
     产品层再把它显示成 ``MODEL_CALL_FAILED``。

修复后的验收行为：
  - 结算被拒的请求有稳定、可归因的错误码（不是“模型调用失败”）；
  - 该笔已发次数计入计划、保守账本占用保留（不释放、不重试、不重复计费）；
  - 授权／账本／全局限额仍有效时，同一进程内**下一笔合规请求直接完成**；
  - 供应商传输失败仍失败即停；发送前的授权／预算／限额拒绝仍不计数、不停机。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from mktkb.controlled_execution import (
    ControlledExecution,
    ControlledRefused,
    ControlledRequestPlan,
)
from mktkb.rag.budget import BudgetLedger, BudgetExceeded, SettlementNotReleasable
from mktkb.rag.settlement_policy import (
    KIND_RERANK,
    UsageEvidence,
    build_policy,
)

STAGE = "S2-OWNER-ACCEPTANCE"
RERANK_PROVIDER = "bailian"
RERANK_MODEL = "gte-rerank-v2"
RERANK_HOST = "dashscope.aliyuncs.com"
RERANK_REGION = "cn-beijing"
RERANK_PRICING = "official-list-price/dashscope-gte-rerank-v2-highest-v1"
REQUEST_SHA = "a" * 64
RESERVE_CNY = 0.05


def _ledger(tmp_path: Path, *, limit_cny: float = 100.0, stage_limit_cny: float = 50.0) -> BudgetLedger:
    budget = tmp_path / "budget.json"
    budget.write_text(
        json.dumps({"limit_cny": limit_cny, "stages": {STAGE: stage_limit_cny}}, ensure_ascii=False),
        encoding="utf-8",
    )
    ledger_path = tmp_path / "live-ledger.jsonl"
    ledger_path.write_text("", encoding="utf-8")
    return BudgetLedger(
        ledger_path,
        budget,
        stage=STAGE,
        stage_limit_cny=stage_limit_cny,
        max_requests=100,
    )


def _rerank_policy():
    return build_policy(KIND_RERANK, model=RERANK_MODEL)


class _SettlingReranker:
    """真实口径的 rerank 适配替身：先预留，再用给定 usage 结算（不发起网络）。"""

    def __init__(self, budget: BudgetLedger, *, total_tokens: int, http_status: int = 200) -> None:
        self.budget = budget
        self.total_tokens = total_tokens
        self.http_status = http_status
        self.calls = 0

    def rerank(self, query, documents, *, top_n=None):
        self.calls += 1
        policy = _rerank_policy()
        reservation = self.budget.reserve(
            kind=KIND_RERANK,
            provider=policy.provider,
            model=policy.model,
            max_cny=RESERVE_CNY,
            request_sha256=REQUEST_SHA,
            settlement_policy=policy,
        )
        evidence = UsageEvidence(
            kind=KIND_RERANK,
            provider=policy.provider,
            model=policy.model,
            host=policy.host,
            region=policy.region,
            pricing_source=policy.pricing_source,
            request_sha256=REQUEST_SHA,
            http_status=self.http_status,
            # 与真实 rag/providers.py 的 build_total_evidence(output_valid=True) 保持一致：
            # total_tokens 口径要求调用方显式声明本次输出有效（D6 的适用范围）。
            output_valid=True,
            usage={"total_tokens": self.total_tokens},
        )
        return self.budget.settle_usage(reservation, evidence=evidence)


class _FakeEmbedder:
    def __init__(self, budget: BudgetLedger | None = None) -> None:
        self.budget = budget
        self.calls = 0

    def embed(self, texts, *, purpose="document"):
        self.calls += 1
        return {"texts": list(texts)}


def _executor(reranker: _SettlingReranker, embedder: _FakeEmbedder) -> ControlledExecution:
    plan = ControlledRequestPlan(stage=STAGE, rerank_requests=5, embedding_requests=5)
    return ControlledExecution(
        plan=plan,
        chat_gate=None,
        rag_gate=None,
        chat_gateway=None,
        rag_config=None,
        rag_budget=None,
        embedding_provider=embedder,
        rerank_provider=reranker,
        ocr_gateway=None,
        chat_policy=None,
        embedding_policy=None,
        rerank_policy=None,
    )


def _ledger_events(ledger: BudgetLedger) -> list[dict]:
    path = ledger.ledger_path
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# --------------------------------------------------------------------------- 复现


def test_over_cap_rerank_settlement_does_not_stop_the_process(tmp_path):
    ledger = _ledger(tmp_path)
    reranker = _SettlingReranker(ledger, total_tokens=8943)  # 事实观测：真实超限样本为 8943
    embedder = _FakeEmbedder()
    executor = _executor(reranker, embedder)

    with pytest.raises(SettlementNotReleasable) as excinfo:
        executor.run_rerank("同一门店端架与堆头的 SKU 数量上限是多少？", ["a", "b"])

    # 1) 异常有稳定、可归因的错误码，且明确指向结算拒绝，不是“模型调用失败”。
    assert excinfo.value.code == "SETTLEMENT_NOT_RELEASABLE"
    assert excinfo.value.reason == "over_cap_total"

    # 2) 整进程不停机。
    assert executor.stopped is False
    assert executor.stop_code is None

    # 3) 该笔已发次数计入计划；保守账本占用保留（保留额，不释放）。
    assert executor.stats()["counts"]["rerank"] == 1
    assert reranker.calls == 1
    events = _ledger_events(ledger)
    reserved = [e for e in events if e["event"] == "reserved"]
    results = [e for e in events if e["event"] == "result"]
    assert len(reserved) == 1 and len(results) == 1
    assert results[0]["status"] == "unknown"
    assert float(results[0]["conservative_charge_cny"]) == pytest.approx(RESERVE_CNY)
    assert results[0]["error_code"] == "SETTLEMENT_NOT_RELEASABLE:over_cap_total"

    # 4) 同一进程内，下一笔合规请求直接完成（无需重启）。
    assert executor.run_embedding(["x"]) == {"texts": ["x"]}
    assert embedder.calls == 1
    assert executor.stopped is False

    # 5) 也能继续处理下一条 rerank（同样合规时）。
    reranker.total_tokens = 1200
    executor.run_rerank("q", ["a"])
    assert executor.stats()["counts"]["rerank"] == 2
    assert executor.stopped is False


def test_integrity_settlement_anomaly_still_halts(tmp_path):
    """账本/绑定级异常仍失败即停（fail closed），与“本笔用量超上限”区分开。"""
    ledger = _ledger(tmp_path)
    reranker = _SettlingReranker(ledger, total_tokens=1200)
    # 预留时故意不带 policy 快照 → 结算期被判为 legacy_reservation_without_policy。
    reranker.reserve_without_policy = True  # type: ignore[attr-defined]
    original_reserve = ledger.reserve

    def reserve_without_policy(**kwargs):
        kwargs.pop("settlement_policy", None)
        return original_reserve(**kwargs)

    ledger.reserve = reserve_without_policy  # type: ignore[assignment]
    executor = _executor(reranker, _FakeEmbedder())

    with pytest.raises(SettlementNotReleasable) as excinfo:
        executor.run_rerank("q", ["a"])
    assert excinfo.value.reason == "legacy_reservation_without_policy"
    assert executor.stopped is True
    with pytest.raises(ControlledRefused):
        executor.run_embedding(["x"])


# ------------------------------------------------------------------ 既有语义回归


def test_provider_transport_failure_still_stops_without_retry(tmp_path):
    """未绑定账本替身（单层计数路径）：供应商异常仍失败即停、不重试。"""

    class _Boom:
        calls = 0

        def rerank(self, query, documents, *, top_n=None):
            _Boom.calls += 1
            raise RuntimeError("provider down")

    executor = _executor(_Boom(), _FakeEmbedder())  # type: ignore[arg-type]
    with pytest.raises(RuntimeError):
        executor.run_rerank("q", ["a"])
    assert executor.stopped is True
    assert _Boom.calls == 1
    with pytest.raises(ControlledRefused):
        executor.run_rerank("q", ["a"])
    assert _Boom.calls == 1


def test_pre_send_budget_refusal_does_not_count_or_stop(tmp_path):
    ledger = _ledger(tmp_path, limit_cny=0.001, stage_limit_cny=0.001)
    reranker = _SettlingReranker(ledger, total_tokens=1200)
    executor = _executor(reranker, _FakeEmbedder())

    with pytest.raises(BudgetExceeded):
        executor.run_rerank("q", ["a"])
    assert executor.stopped is False
    assert executor.stats()["counts"]["rerank"] == 0
    assert [e for e in _ledger_events(ledger) if e["event"] == "reserved"] == []
