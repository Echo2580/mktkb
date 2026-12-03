import uuid
from pathlib import Path

import pytest
from sqlalchemy import delete, select

from mktkb.documents.models import SourceUnit
from mktkb.retrieval.models import RetrievalUnitIndex
from support import b0
from support.netguard import t09_network_guard  # noqa: F401

pytestmark = pytest.mark.usefixtures('t09_network_guard')
ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize('question', [
    pytest.param('城东店的宣传海报放在哪里？', id='original'),
    pytest.param('城东店的宣传海报在店里哪个货架？', id='store-shelf'),
    pytest.param('城东店的宣传海报放在店里什么位置？', id='store-position'),
])
def test_poster_location_answers_from_d01_row_8(tmp_path, question):
    harness = b0.new_harness(tmp_path / 'store')
    try:
        admin, employee = harness.admin(), harness.employee()
        path = ROOT / 'fixtures/acceptance/normal/D01_物品位置表.xlsx'
        uploaded = admin.upload(path=path)
        assert uploaded.status_code == 202, uploaded.text
        record = uploaded.json()
        assert harness.run_job().state == 'succeeded'
        detail = harness.detail(record['document']['id'])
        b0._publish(admin, record['document']['id'], record['version']['id'],
                    expected_active=None, expected_revision=detail['revision'])

        response = b0.ask(employee, b0.new_conversation(employee), question)
        assert response.status_code == 200, response.text
        answer = response.json()
        assert answer['kind'] == 'answer', answer
        assert 'B区1号货架第二层' in answer['text'], answer
        assert answer['sources'] and all(
            source['document_name'] == path.name and source['locator'].get('row') == 8
            for source in answer['sources']
        ), answer
        print(question, answer['text'], [(s['document_name'], s['locator']) for s in answer['sources']])
    finally:
        harness.close()


@pytest.mark.parametrize('publish,damage', [(False, False), (True, True)])
def test_unpublished_or_damaged_index_never_answers_from_source(tmp_path, publish, damage):
    harness = b0.new_harness(tmp_path / 'store')
    try:
        admin, employee = harness.admin(), harness.employee()
        response = admin.upload(path=ROOT / 'fixtures/acceptance/normal/D01_物品位置表.xlsx')
        assert response.status_code == 202
        record = response.json()
        assert harness.run_job().state == 'succeeded'
        if publish:
            detail = harness.detail(record['document']['id'])
            b0._publish(admin, record['document']['id'], record['version']['id'], expected_active=None, expected_revision=detail['revision'])
        if damage:
            with harness.session() as db:
                unit = db.scalar(select(SourceUnit).where(SourceUnit.version_id == uuid.UUID(record['version']['id'])))
                db.execute(delete(RetrievalUnitIndex).where(RetrievalUnitIndex.unit_id == unit.id))
                db.commit()
        response = b0.ask(employee, b0.new_conversation(employee), '宣传海报放在哪里？')
        assert response.status_code == 200
        body = response.json()
        if damage:
            assert body['kind'] == 'service_error' and body['error_code'] == 'INDEX_NOT_READY', body
        else:
            assert body['kind'] != 'answer' and not body['sources'], body
    finally:
        harness.close()
