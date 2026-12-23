import json

import pytest

from research_crawler.core.paths import AppPaths
from research_crawler.core.store import Store


def test_new_answer_defaults_are_pinned_without_rewriting_legacy_or_explicit_choices(tmp_path):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    supplied = {'query':'test'}
    research = store.create_job('research.answer', supplied)
    assert supplied == {'query':'test'}
    assert research['params'] == {**supplied, '_collection_identity_version': 1,
                                  'answer_backend': 'codex', 'evidence_selection': 'context'}
    assert store.create_job('answer.model', supplied)['params']['answer_backend'] == 'codex'
    explicit = {**supplied,'answer_backend':'local','evidence_selection':'lexical'}
    with pytest.raises(ValueError, match='local model was removed'):
        store.create_job('research.answer', explicit)
    assert store.create_job('web.search', supplied)['params'] == {**supplied, '_collection_identity_version': 1}
    # Represent a job persisted by the old version, then use the real resume API.
    with store.connection() as db:
        db.execute("UPDATE jobs SET params_json=?,status='partial' WHERE id=?",
                   (json.dumps(supplied), research['id']))
    assert store.resume_job(research['id'])['params'] == supplied


@pytest.mark.asyncio
async def test_budget_after_completed_answer_is_partial_and_keeps_reviewed_claims(tmp_path, monkeypatch):
    from test_model_answers import runtime
    from research_crawler.adapters import analysis
    from research_crawler.core.jobs import BudgetExceeded
    store, runner, _ = runtime(tmp_path, [])
    async def completed(model, question, evidence, *, progress, **kwargs):
        progress.update(status='complete',answer='A supported answer [1]',claims=[{'text':'A supported answer','citations':[1]}],
                        insufficient=False,citation_ids_validated=True)
        raise BudgetExceeded('deadline')
    monkeypatch.setattr(analysis, 'generate_grounded_answer', completed)
    result = await runner.run(store.create_job('answer.model', {'query':'telescope'})['id'])
    assert result['status'] == 'partial' and result['summary']['insufficient']
    assert result['summary']['answer'] == 'A supported answer [1]'
    assert result['summary']['claims'] and '已核对' in result['summary']['limits']
    assert not store.checkpoint(result['id'], 'model_answer')['exhausted']
