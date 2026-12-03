"""Offline replay of the independently reproduced price-label source boundary."""
from pathlib import Path

import pytest

from mktkb.providers.types import CompletionOutput, OCRPageResult
from support import b0
from support.netguard import t09_network_guard  # noqa: F401

pytestmark = pytest.mark.usefixtures("t09_network_guard")
SCAN = Path(__file__).resolve().parents[3] / "corpus/enterprise-20261101/scan"
C06 = SCAN / "C06_门店价格标签实拍样张.jpg"
HAS_WRITTEN = "价签样张上有没有写会员价和生效区间？"
WHETHER = "价签样张上是否注明了会员价和生效区间？"


class OfflineOCR:
    def __init__(self, price):
        self.price = price

    def recognize(self, page, *, mode):
        return OCRPageResult(
            text=(
                "品名:启沣柠檬茶500ml\n"
                f"会员价:{self.price}元/瓶\n"
                "活动价格生效区间:2026-10-01至2026-10-21"
            ),
            table_rows=(),
            confidence=0.99,
        )


class GroundedModel:
    async def complete(self, request, *, timeout_seconds):
        # Prefer the distractor whenever it reaches the model.
        for price in ("8.80", "3.20"):
            row = next((item for item in request.evidence if price in item.text), None)
            if row is not None:
                return CompletionOutput(text=row.text, source_ids=(row.source_id,))
        return CompletionOutput(text="未找到目标资料", source_ids=())


def _publish_upload(harness, admin, uploaded, price):
    assert uploaded.status_code == 202, uploaded.text
    record = uploaded.json()
    harness.ocr = OfflineOCR(price)
    assert harness.run_job().state == "succeeded"
    document_id = record["document"]["id"]
    detail = harness.detail(document_id)
    b0._publish(
        admin, document_id, record["version"]["id"],
        expected_active=None, expected_revision=detail["revision"],
    )


@pytest.mark.parametrize(("question", "with_c06"), [
    pytest.param("价签样张上的会员价和生效区间是什么？", False, id="original-list-only"),
    pytest.param(HAS_WRITTEN, False, id="has-written-list-only"),
    pytest.param(WHETHER, False, id="whether-list-only"),
    pytest.param(HAS_WRITTEN, True, id="has-written-with-c06"),
    pytest.param(WHETHER, True, id="whether-with-c06"),
])
def test_named_price_label_cannot_use_other_document(tmp_path, question, with_c06):
    harness = b0.new_harness(tmp_path / "store")
    try:
        admin, employee = harness.admin(), harness.employee()
        # The independent replay uses C06 bytes under a different name. When
        # both documents are uploaded, use distinct bytes for the distractor.
        distractor = SCAN / "C08_月度盘点差异表.jpg" if with_c06 else C06
        uploaded = admin.upload(path=distractor, name="渠道价目清单.jpg")
        _publish_upload(harness, admin, uploaded, "8.80")
        if with_c06:
            previous = admin.upload(path=SCAN / "C03_端架陈列确认单.jpg", name=C06.name)
            assert previous.status_code == 202, previous.text
            prior = previous.json()
            document_id = prior["document"]["id"]
            version_id = prior["version"]["id"]
            canceled = admin.client.post(
                f"/api/v1/documents/{document_id}/versions/{version_id}/cancel",
                headers=admin.headers,
            )
            assert canceled.status_code == 204, canceled.text
            uploaded = admin.upload(path=C06, document_id=document_id)
            _publish_upload(harness, admin, uploaded, "3.20")

        harness.app.state.model_gateway = GroundedModel()
        response = b0.ask(employee, b0.new_conversation(employee), question)
        assert response.status_code == 200, response.text
        answer = response.json()
        sources = [
            (source["document_name"], source["version_number"], source["locator"].get("page"))
            for source in answer["sources"]
        ]
        print(question, f"C06={with_c06}", answer["kind"], sources, answer["text"])
        if with_c06:
            assert answer["kind"] == "answer", answer
            assert sources == [(C06.name, 2, 1)], answer
            assert all(value in answer["text"] for value in ("3.20", "2026-10-01", "2026-10-21")), answer
            assert "8.80" not in answer["text"], answer
        else:
            assert answer["kind"] == "not_found" and not sources, answer
    finally:
        harness.close()
