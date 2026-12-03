"""P0-D2：结算拒绝必须映射为独立稳定错误码，不能落进 ``MODEL_CALL_FAILED``。

产品此前把“本笔调用已发出、但用量超出单请求结算上界”的账务结论显示成
“模型调用失败且原因未能归类”，把账务问题误报为供应商故障。
"""
from __future__ import annotations

import asyncio

import pytest

from mktkb import copy as copy_module
from mktkb.conversations import service as service_module
from mktkb.providers.types import CompletionInput, CompletionOutput, ModelError
from mktkb.rag.budget import SettlementBoundaryAnomaly, SettlementNotReleasable


class _SettlementGateway:
    def __init__(self, exc: BaseException) -> None:
        self.exc = exc
        self.calls = 0

    async def complete(self, request, *, timeout_seconds):
        self.calls += 1
        raise self.exc


class _BoomGateway:
    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, request, *, timeout_seconds):
        self.calls += 1
        raise RuntimeError("unexpected local failure")


def _payload() -> CompletionInput:
    return CompletionInput(purpose="answer", question="E111 复现问题")


def _call(gateway) -> RuntimeError | ModelError:
    with pytest.raises(ModelError) as excinfo:
        asyncio.run(
            service_module._call_model(gateway, _payload(), monotonic_deadline())
        )
    return excinfo.value


def monotonic_deadline() -> float:
    from time import monotonic

    return monotonic() + 30.0


def _settlement_error() -> SettlementNotReleasable:
    return SettlementNotReleasable(
        "结算证据不合格（over_cap_total），保持全额占用并停止",
        reservation_id="0" * 32,
        reason="over_cap_total",
        conservative_charge_cny=0.05,
    )


def test_over_cap_settlement_maps_to_dedicated_code():
    error = _call(_SettlementGateway(_settlement_error()))
    assert isinstance(error, service_module.ModelSettlementRejected)
    assert error.code == "MODEL_SETTLEMENT_REJECTED"
    assert error.retryable is False
    assert service_module._classify_model_error(error) == ("MODEL_SETTLEMENT_REJECTED", False)


def test_settlement_code_survives_wrapper_cause_chain():
    """供应商适配层常把结算异常再包一层；映射必须沿 cause 链仍能归因。"""

    class _Wrapped(Exception):
        code = "CHAT_ERROR"

    try:
        try:
            raise _settlement_error()
        except SettlementNotReleasable as inner:
            raise _Wrapped("rerank settle failed") from inner
    except _Wrapped as wrapper:
        assert service_module._settlement_rejection_code(wrapper) == "SETTLEMENT_NOT_RELEASABLE"
        error = _call(_SettlementGateway(wrapper))
        assert error.code == "MODEL_SETTLEMENT_REJECTED"


def test_boundary_anomaly_also_uses_dedicated_code():
    exc = SettlementBoundaryAnomaly(
        "重算金额高于预留",
        reservation_id="1" * 32,
        recomputed_charge_cny=0.09,
        reserve_cny=0.05,
    )
    error = _call(_SettlementGateway(exc))
    assert error.code == "MODEL_SETTLEMENT_REJECTED"
    assert error.retryable is False


def test_unclassified_failure_still_reports_model_call_failed():
    error = _call(_BoomGateway())
    assert error.code == "MODEL_CALL_FAILED"
    assert error.retryable is True


def test_copy_and_registry_registers_settlement_rejected():
    assert "MODEL_SETTLEMENT_REJECTED" in copy_module.SERVICE_ERROR_CODES
    text = copy_module.service_error_text("MODEL_SETTLEMENT_REJECTED", retryable=False)
    assert "单请求结算上界" in text
    # 不能复用“模型调用失败”的文案，否则等于没区分。
    assert "原因未能归类" not in text
