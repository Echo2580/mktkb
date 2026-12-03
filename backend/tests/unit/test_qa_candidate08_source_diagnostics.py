from mktkb.conversations import service
from mktkb.providers.types import CompletionOutput, ModelOutputInvalid
from mktkb.providers.types import CompletionInput, DialogueContext, ModelEvidence
from mktkb.providers.deepseek import completion_message_bytes
from types import SimpleNamespace
import pytest


@pytest.mark.parametrize(('ids', 'reason'), [
    ((), 'missing'),
    (('ranked-but-truncated',), 'outside_sent'),
    (('sent',), 'inside_sent'),
])
def test_source_diagnostic_distinguishes_no_id_and_not_sent(ids, reason):
    output = CompletionOutput(text='依据资料', source_ids=ids)
    sent = {'sent'}
    assert service._source_validation_reason(output, sent) == reason
    if reason == 'inside_sent':
        assert service._validate_answer(output, sent, [])[1] == ['sent']
    else:
        with pytest.raises(ModelOutputInvalid):
            service._validate_answer(output, sent, [])


def test_ranked_candidates_are_trimmed_to_sent_allowlist_before_validation():
    from dataclasses import replace
    evidence = tuple(ModelEvidence(source_id=f'unit-{i}', text='证据' * 100, fields={}) for i in range(3))
    payload = CompletionInput(purpose='answer', question='问题', context=DialogueContext(), evidence=evidence)
    limit = completion_message_bytes(replace(payload, evidence=evidence[:1]))
    sent_payload = service._fit_model_input(SimpleNamespace(input_byte_limit=limit), payload)
    ranked_ids = [item.source_id for item in payload.evidence]
    sent_ids = {item.source_id for item in sent_payload.evidence}
    assert ranked_ids == ['unit-0', 'unit-1', 'unit-2']
    assert sent_ids == {'unit-0'}
    for returned, reason in [((), 'missing'), (('unit-1',), 'outside_sent'), (('unit-0',), 'inside_sent')]:
        output = CompletionOutput(text='依据资料', source_ids=returned)
        assert service._source_validation_reason(output, sent_ids) == reason
        if reason != 'inside_sent':
            with pytest.raises(ModelOutputInvalid):
                service._validate_answer(output, sent_ids, [])
