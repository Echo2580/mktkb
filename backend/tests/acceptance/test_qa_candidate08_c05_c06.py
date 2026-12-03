"""Offline OCR fallback and source-scope checks through the administrator pipeline."""
import uuid
from pathlib import Path

import pytest

from mktkb.providers.types import OCRPageResult, CompletionOutput
from support import b0
from support.netguard import t09_network_guard  # noqa: F401

pytestmark = pytest.mark.usefixtures('t09_network_guard')
ROOT = Path(__file__).resolve().parents[3]
SCAN = ROOT / 'corpus/enterprise-20261101/scan'
OCR_FIXTURES = {
    'C05': (
        SCAN / 'C05_夏季主推海报设计稿.png',
        OCRPageResult(
            text='启沣柠檬茶500ml\n档期特价2.99元/瓶\n每人限购4瓶',
            table_rows=(('档期特价',),),
            confidence=0.99,
        ),
    ),
    'C06': (
        SCAN / 'C06_门店价格标签实拍样张.jpg',
        OCRPageResult(
            text='品名:启沣柠檬茶500ml\n会员价:3.20元/瓶\n生效:2026-10-01至2026-10-21',
            table_rows=(),
            confidence=0.99,
        ),
    ),
}


@pytest.mark.parametrize(('code', 'question', 'expected', 'check_invalid_sources'), [
    pytest.param('C05', '海报设计稿上写的档期特价和限购是多少？', ('2.99', '限购4瓶'), True, id='E138'),
    pytest.param('C05', '请问，海报设计稿上写的档期特价和限购是多少？', ('2.99', '限购4瓶'), False, id='E138-polite'),
    pytest.param('C05', '宣传海报设计稿上写的档期特价和限购是多少？', ('2.99', '限购4瓶'), False, id='E138-promo'),
    pytest.param('C06', '价签样张上的会员价和生效区间是什么？', ('3.20', '2026-10-01', '2026-10-21'), False, id='E139'),
])
def test_unreliable_ocr_is_processed_published_and_indexed_as_unstructured_text(
    tmp_path, code, question, expected, check_invalid_sources,
):
    harness = b0.new_harness(tmp_path / 'store')
    try:
        admin = harness.admin()
        employee = harness.employee()
        for existing in (
            'fixtures/acceptance/normal/D01_物品位置表.xlsx',
            'corpus/enterprise-20261101/excel/E03_2026年Q4渠道价目表.xlsx',
        ):
            uploaded = admin.upload(path=ROOT / existing)
            assert uploaded.status_code == 202, uploaded.text
            record = uploaded.json()
            assert harness.run_job().state == 'succeeded'
            detail = harness.detail(record['document']['id'])
            b0._publish(admin, record['document']['id'], record['version']['id'],
                        expected_active=None, expected_revision=detail['revision'])
        path, ocr_result = OCR_FIXTURES[code]
        previous_path = next(path.parent.glob('C04*' if code == 'C05' else 'C03*'))
        prior_upload = admin.upload(path=previous_path, name=path.name)
        assert prior_upload.status_code == 202, prior_upload.text
        prior = prior_upload.json()
        canceled = admin.client.post(
            f"/api/v1/documents/{prior['document']['id']}/versions/{prior['version']['id']}/cancel",
            headers=admin.headers,
        )
        assert canceled.status_code == 204, canceled.text
        uploaded = admin.upload(path=path, document_id=prior['document']['id'])
        assert uploaded.status_code == 202, uploaded.text
        record = uploaded.json()
        class FixtureOCR:
            def recognize(self, page, *, mode):
                assert page.page == 1 and mode == 'table'
                return ocr_result
        harness.ocr = FixtureOCR()
        result = harness.run_job()
        assert result.state == 'succeeded', result
        detail = harness.detail(record['document']['id'])
        version = next(v for v in detail['versions'] if v['id'] == record['version']['id'])
        assert version['state'] == 'review_required'
        assert version['processing_report']['pages'][0]['warning'] == 'OCR_TABLE_UNRELIABLE_TEXT_FALLBACK'
        b0._publish(admin, record['document']['id'], record['version']['id'], expected_active=None, expected_revision=detail['revision'])
        with harness.session() as db:
            from mktkb.documents.models import SourceUnit
            from mktkb.retrieval.models import RetrievalUnitIndex
            from sqlalchemy import select
            version_id = uuid.UUID(record['version']['id'])
            units = list(db.scalars(select(SourceUnit).where(SourceUnit.version_id == version_id)))
            assert units and all(unit.kind == 'image_text' and not unit.fields for unit in units)
            text = ''.join(unit.text for unit in units)
            assert all(value in text for value in expected)
            indexed = list(db.scalars(select(RetrievalUnitIndex).where(RetrievalUnitIndex.version_id == version_id)))
            assert {row.unit_id for row in indexed} == {unit.id for unit in units}
        class GroundedModel:
            async def complete(self, request, *, timeout_seconds):
                marker = '会员价:3.20' if code == 'C06' else '档期特价2.99'
                selected = next((item for item in request.evidence if marker in item.text), None)
                if selected is None:
                    return CompletionOutput(text='未找到目标资料', source_ids=())
                return CompletionOutput(text=selected.text, source_ids=(selected.source_id,))
        harness.app.state.model_gateway = GroundedModel()
        conversation = b0.new_conversation(employee)
        response = b0.ask(employee, conversation, question)
        assert response.status_code == 200, response.text
        answer = response.json()
        assert answer['kind'] == 'answer', answer
        assert all(value in answer['text'] for value in expected)
        assert answer['sources'] and all(
            source['document_name'] == path.name and source['status'] == 'active'
            and source['version_number'] == 2 and source['locator'].get('page') == 1
            for source in answer['sources']
        ), answer
        print(code, question, answer['text'], [(s['document_name'], s['version_number'], s['locator']) for s in answer['sources']])
        if check_invalid_sources:
            from mktkb.observability.evaluation_capture import CaptureSink, capture_scope
            from mktkb.conversations.service import _source_validation_reason
            for returned, cause in [((), 'missing'), (('not-sent',), 'outside_sent')]:
                class InvalidModel:
                    async def complete(self, request, *, timeout_seconds):
                        return CompletionOutput(text='根据资料', source_ids=returned)
                harness.app.state.model_gateway = InvalidModel()
                sink = CaptureSink()
                with capture_scope(sink):
                    response = b0.ask(employee, b0.new_conversation(employee), question)
                assert response.json()['error_code'] == 'MODEL_OUTPUT_INVALID'
                assert not sink.failed, sink.errors
                ranked = next(e['payload'] for e in sink.events if e['kind'] == 'retrieval_observed' and e['payload']['scope'] == 'legacy_ranked_for_model')
                sent = next(e['payload'] for e in sink.events if e['kind'] == 'model_input' and e['payload']['purpose'] == 'answer')
                output = next(e['payload'] for e in sink.events if e['kind'] == 'model_output' and e['payload']['purpose'] == 'answer')
                sent_ids = {item['source_id'] for item in sent['evidence']}
                assert sent_ids and sent_ids <= set(ranked['unit_ids'])
                assert output['source_ids'] == list(returned)
                assert _source_validation_reason(CompletionOutput(text='根据资料', source_ids=returned), sent_ids) == cause
    finally:
        harness.close()


def test_missing_price_label_does_not_answer_with_a_different_price_list(tmp_path):
    harness = b0.new_harness(tmp_path / 'store')
    try:
        admin = harness.admin()
        employee = harness.employee()
        path = ROOT / 'corpus/enterprise-20261101/excel/E03_2026年Q4渠道价目表.xlsx'
        response = admin.upload(path=path)
        assert response.status_code == 202
        record = response.json()
        assert harness.run_job().state == 'succeeded'
        detail = harness.detail(record['document']['id'])
        b0._publish(admin, record['document']['id'], record['version']['id'], expected_active=None, expected_revision=detail['revision'])
        conversation = b0.new_conversation(employee)
        response = b0.ask(employee, conversation, '价签样张上的会员价和生效区间是什么？')
        assert response.status_code == 200
        answer = response.json()
        assert answer['kind'] == 'not_found' and not answer['sources'], answer
        print('E139 without C06:', answer['kind'], answer['sources'])
    finally:
        harness.close()
