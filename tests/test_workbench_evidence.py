"""Local workbench proof: exact job, answer version, reviewed support and stored source."""
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.records import Record
from research_crawler.core.store import Store
from research_crawler.intelligence.evidence_coverage import build_evidence_coverage
from research_crawler.service import create_app


QUOTE = '🧭 Café e\u0301 <b>正文</b> — support text.'
PREFIX = '🦊' * 251 + QUOTE + '\nThe second occurrence follows: '
SUFFIX = '尾' * 260
STAMP = '2026-12-11T11:12:13.123+00:00'
HIDDEN = 'not-for-workbench-secret-1337'
URL = 'https://capture.invalid/test?token=' + HIDDEN


def span(start, end):
    return {'start': start, 'end': end, 'unit': 'unicode_code_points', 'end_exclusive': True}


def make_answer(source):
    start = len(PREFIX)
    end = start + len(QUOTE)
    text = source.payload['markdown']
    evidence = {
        'citation': 1, 'record_key': source.key, 'content_hash': source.content_hash,
        'reference': f'record:{source.key}@{source.content_hash}', 'url': source.url,
        'observed_at': source.observed_at, 'source_date': source.source_date,
        'source_date_field': source.source_date_field,
        'excerpt_field': 'markdown', 'excerpt_range': span(20, len(text)-15), 'excerpt': text[20:-15],
    }
    support = {'citation': 1, 'quote': QUOTE, 'quote_range_in_source': span(start, end),
               'quote_range_in_excerpt': span(start-20, end-20)}
    claim = {'text': 'The reviewed observation.', 'citations': [1], 'supports': [support]}
    check = {'claim': 0, 'verdict': 'supported', 'context_conflict': False,
             'assertion_checks': [{'assertion': 0, 'verdict': 'supported', 'support_ids': [0]}]}
    answer = {
        'answer_backend': 'codex', 'answer_status': 'grounded_output',
        'answer': claim['text'] + ' [1]', 'claims': [claim], 'evidence': [evidence],
        'citation_ids_validated': True, 'exact_support_quotes_validated': True,
        'support_review': {'accepted': [deepcopy(claim)], 'checks': [check]},
        'draft_output': HIDDEN,
    }
    answer['evidence_coverage'] = build_evidence_coverage(answer)
    return answer


@pytest.fixture
def fixture(tmp_path):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    job = store.create_job('research.answer', {'query': 'fixture'})['id']
    store.transition(job, 'running')
    page = Record('web', 'page', 'same', URL, {
        'markdown': PREFIX + QUOTE + SUFFIX, 'html': HIDDEN, 'headers': {'private': HIDDEN},
        'artifacts': {'raw': HIDDEN}}, observed_at=STAMP, source_date='2026-12-01', source_date_field='date')
    newer = Record('web', 'page', 'same', URL, {'markdown': 'New page, not the source.'})
    answer = Record('local_model', 'research_answer', job, '', make_answer(page))
    other = Record('local_model', 'research_answer', job, '', {'claims': [], 'answer': 'Later result'})
    store.commit_page(job, 'fixture', [page, newer, answer, other], next_cursor=None, exhausted=True)
    store.transition(job, 'partial')
    current = store.job_progress(job)['records_revision']
    with TestClient(create_app(tmp_path, runner_override=JobRunner(store, paths)), base_url="http://127.0.0.1") as client:
        headers = {'x-research-token': (tmp_path / 'state/api-token').read_text()}
        path = f'/api/jobs/{job}/evidence/{answer.key}'
        params = {'content_hash': answer.content_hash, 'records_revision': current}
        yield client, headers, path, params, store, job, page, answer


def test_only_selected_unicode_quote_from_exact_old_page_and_answer(fixture):
    client, headers, path, params, _, _, page, _ = fixture
    route = path + '/0/0'
    assert client.get(route, params=params).status_code == 401
    result = client.get(route, params=params, headers=headers)
    assert result.status_code == 200
    assert result.headers['cache-control'] == 'no-store'
    assert result.json() == {
        'citation': 1, 'reference': f'record:{page.key}@{page.content_hash}',
        'field': 'markdown', 'range': span(len(PREFIX), len(PREFIX) + len(QUOTE)),
        'record_key': page.key, 'content_hash': page.content_hash, 'observed_at': STAMP,
        'before': PREFIX[-200:], 'quote': QUOTE, 'after': SUFFIX[:200],
        'truncated_before': True, 'truncated_after': True,
        'records_revision': params['records_revision'],
    }
    assert HIDDEN not in result.text and 'capture.invalid' not in result.text


def test_malformed_missing_unobserved_or_stale_requests_never_get_a_fallback(fixture):
    client, headers, path, params, store, job, page, _ = fixture
    def fetch(suffix='/0/0', query=params, base=path):
        return client.get(base+suffix, headers=headers, params=query)
    assert fetch(query={}).status_code == 422
    assert fetch('/-1/0').status_code == 422
    assert fetch('/0/-1').status_code == 422
    assert fetch(query={**params, 'content_hash': 'bad'}).status_code == 422
    assert fetch('/0/5').status_code == 404
    assert fetch('/1/0').status_code == 404
    assert fetch(query={**params, 'content_hash': '0'*64}).status_code == 404
    assert fetch(query={**params, 'records_revision': '0'}).status_code == 409
    other = store.create_job('research.answer', {'query': 'other'})['id']
    assert fetch(base=path.replace(job, other), query={**params, 'records_revision': '0'}).status_code == 404
    with store.connection() as db:
        db.execute('DELETE FROM observations WHERE job_id=? AND record_key=? AND content_hash=?',
                   (job, page.key, page.content_hash))
    result = fetch()
    assert result.status_code == 404 and HIDDEN not in result.text


@pytest.mark.parametrize('kind', ['wrong_time', 'bad_payload', 'bad_answer_hash', 'invalid_field',
                                  'unreviewed', 'unsupported', 'bad_locator', 'shifted', 'bad_relative',
                                  'unverified', 'legacy', 'wrong_date', 'duplicate_citation',
                                  'unselected_duplicate'])
def test_tampered_or_unreviewed_proof_fails_closed(fixture, kind):
    client, headers, path, params, store, job, page, answer = fixture
    data = deepcopy(answer.payload)
    source = data['evidence'][0]
    if kind in {'bad_payload', 'bad_answer_hash'}:
        target = page if kind == 'bad_payload' else answer
        with store.connection() as db:
            db.execute("UPDATE record_versions SET payload_json=json_set(payload_json, '$.extra', ?) "
                       "WHERE record_key=? AND content_hash=?", (HIDDEN, target.key, target.content_hash))
    else:
        if kind == 'wrong_time':
            source['observed_at'] = '2025-01-01T00:00:00+00:00'
        elif kind == 'wrong_date':
            source['source_date'] = '2026-12-11'
        elif kind == 'invalid_field':
            source['excerpt_field'] = 'html'
        elif kind == 'unreviewed':
            data['support_review']['accepted'][0]['text'] = 'Not aligned'
        elif kind == 'unsupported':
            data['support_review']['checks'][0]['context_conflict'] = True
        elif kind == 'bad_locator':
            data['evidence_coverage']['published_assertions']['items'][0]['locators'][0]['range']['start'] += 1
        elif kind in {'shifted', 'bad_relative'}:
            key = 'quote_range_in_source' if kind == 'shifted' else 'quote_range_in_excerpt'
            for claim in (data['claims'][0], data['support_review']['accepted'][0]):
                claim['supports'][0][key]['start'] += 1
        elif kind == 'unverified':
            data['exact_support_quotes_validated'] = False
        elif kind == 'legacy':
            del data['evidence_coverage']
        elif kind == 'duplicate_citation':
            data['evidence'].append(deepcopy(source))
        elif kind == 'unselected_duplicate':
            for claim in (data['claims'][0], data['support_review']['accepted'][0]):
                claim['supports'].append(deepcopy(claim['supports'][0]))
        replacement = Record('local_model', 'research_answer', job, '', data)
        store.resume_job(job)
        store.transition(job, 'running')
        store.commit_page(job, 'variant', [replacement], next_cursor=None, exhausted=True)
        store.transition(job, 'partial')
        params = {'content_hash': replacement.content_hash,
                  'records_revision': store.job_progress(job)['records_revision']}
    suffix = '/0/1' if kind == 'unselected_duplicate' else '/0/0'
    result = client.get(path+suffix, headers=headers, params=params)
    assert result.status_code == 404
    assert HIDDEN not in result.text
