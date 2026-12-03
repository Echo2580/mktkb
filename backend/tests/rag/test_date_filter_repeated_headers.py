from types import SimpleNamespace

from mktkb.rag import chunking
from mktkb.retrieval.service import _drop_out_of_window


def test_date_filter_reuses_header_classification_and_keeps_closed_interval(monkeypatch):
    original = chunking.normalize_field
    calls = 0

    def counted(value):
        nonlocal calls
        calls += 1
        return original(value)

    monkeypatch.setattr(chunking, 'normalize_field', counted)
    units = [SimpleNamespace(fields={'生效日期': '2026-11-05', '失效日期': '2026-11-05', '商品名称': str(i)}) for i in range(30)]
    assert len(_drop_out_of_window(units, '2026-11-05')) == 30
    assert _drop_out_of_window(units, '2026-11-06') == []
    assert calls < 1000
