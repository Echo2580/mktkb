"""Document questions should preserve evidence containing the requested field."""
from types import SimpleNamespace

from mktkb.conversations.service import _rank_document_units
from mktkb.conversations.intent import document_terms
from mktkb.retrieval import service as retrieval_service
from mktkb.retrieval.types import QueryIntent


def unit(text, ordinal):
    return SimpleNamespace(text=text, ordinal=ordinal)


def test_specific_field_outranks_generic_date_rows():
    rows = [unit("申请日期:2026-09-01 | 活动编号:123 | 物料:海报", n) for n in range(8)]
    target = unit("活动申请表\n申请部门:市场部\n活动日期:2026-11-05", 9)
    assert target in _rank_document_units("扫描的活动申请中，活动日期是什么？", rows + [target])


def test_primary_form_page_outranks_repeated_appendices():
    rows = [unit(f"活动申请表 第{n}页\n申请部门:市场部\n附件说明:示例", n) for n in range(8)]
    target = unit("活动申请表\n申请部门:市场部\n活动日期:2026-11-05", 9)
    assert target in _rank_document_units("扫描的活动申请中，申请部门是什么？", rows + [target])


def test_document_candidates_are_not_all_from_one_large_document(monkeypatch):
    rows = [SimpleNamespace(id=f"row-{n}", document_id="large", ordinal=n, fields={}) for n in range(105)]
    target = SimpleNamespace(id="body", document_id="guide", ordinal=0, fields={})
    monkeypatch.setattr(retrieval_service, "_fts_unit_ids", lambda db, expr: {x.id for x in rows + [target]})
    monkeypatch.setattr(retrieval_service, "_visible_units", lambda db, ids: rows + [target])
    result = retrieval_service._retrieve_documents(None, QueryIntent(mode="document", terms=("促销活动",)), 1, 20)
    assert target in result.units
    assert result.total_candidates == 106
    assert result.truncated


def test_collection_synonym_and_procedure_paragraph_reach_model_window():
    assert "领用" in document_terms("领取活动物料需要哪些步骤？")
    rows = [SimpleNamespace(text="申请日期:2026-09-01 | 活动编号:123 | 领用物料:海报", ordinal=n, kind="table_row") for n in range(8)]
    target = SimpleNamespace(text="第八条 门店凭领用单领料，领用单须由店长签字。", ordinal=9, kind="paragraph")
    assert target in _rank_document_units("领取活动物料需要哪些步骤？", rows + [target])


def test_repeated_procedure_term_beats_unrelated_paragraphs():
    rows = [SimpleNamespace(text="本次活动的物料需要提前准备和核对。", ordinal=n, kind="paragraph") for n in range(8)]
    target = SimpleNamespace(text="门店凭领用单领料，领用单须由店长签字。", ordinal=9, kind="paragraph")
    assert target in _rank_document_units("领取活动物料需要哪些步骤？", rows + [target])
