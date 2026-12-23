"""Offline account-free SQLite → authenticated export → reviewable ZIP contract."""
from copy import deepcopy
import io
import json
import zipfile

from fastapi.testclient import TestClient
import pytest

from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.records import Record
from research_crawler.core.store import Store
from research_crawler.intelligence.answer_review import assertion_units
from research_crawler.intelligence.evidence_coverage import build_evidence_coverage
from research_crawler.intelligence.grounded_answer import prepare_claims
from research_crawler.service import create_app


HIDDEN = 'never-in-export-98c120'
PREFIX = '🔭' + HIDDEN + ' 引文之前：'
QUOTES = ['First capture reports 12 seats.', 'Later capture reports 18 seats.']
UNICODE = '🪐 原文 Cafe\u0301 与 <b>示例</b> 必须忠实呈现。'


@pytest.fixture
def app(tmp_path):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    with TestClient(create_app(tmp_path, runner_override=JobRunner(store, paths)), base_url="http://127.0.0.1") as client:
        client.headers['x-research-token'] = (tmp_path / 'state/api-token').read_text().strip()
        yield store, client


def publish(store, *, quotes=QUOTES, same_page=False, claim=None, gap=False,
            mutate=None, status='complete', public_source=False, question=HIDDEN):
    job = store.create_job('research.answer', {'question': question, 'answer_backend': 'codex'})['id']
    store.transition(job, 'running')
    pages, evidence = [], []
    for i, quote in enumerate(quotes, 1):
        stamp = f'2026-12-{i:02d}T12:34:56.789+00:00'
        native = 'same' if same_page else f'document-{i}'
        url = ('https://www.w3.org/' + native if public_source else
               'https://private.invalid/' + native + '?token=' + HIDDEN)
        page = Record('web', 'page', native, url, {'markdown': PREFIX + quote + HIDDEN,
                      'html': HIDDEN, 'headers': {'Cookie': HIDDEN}, 'private_note': HIDDEN},
                      observed_at=stamp, source_date='2026-11-12', source_date_field='published')
        pages.append(page)
        evidence.append({'record_key': page.key, 'content_hash': page.content_hash,
                         'reference': f'record:{page.key}@{page.content_hash}', 'citation': i,
                         'title': HIDDEN, 'url': url, 'observed_at': stamp, 'source_date': page.source_date,
                         'source_date_field': page.source_date_field, 'excerpt_field': 'markdown',
                         'excerpt_range': {'start': len(PREFIX), 'end': len(PREFIX)+len(quote),
                                           'unit': 'unicode_code_points', 'end_exclusive': True},
                         'excerpt': quote})
    groups = [list(range(1, len(quotes)+1))] if claim else [[i] for i in range(1, len(quotes)+1)]
    claims = [{'text': claim or quotes[group[0]-1], 'citations': group,
               'supports': [{'citation': i, 'quote': quotes[i-1]} for i in group]} for group in groups]
    data, rejected = prepare_claims(json.dumps({'claims': claims, 'limits': HIDDEN, 'insufficient': gap}), evidence)
    assert not rejected
    checks = [{'claim': i, 'context_conflict': False, 'verdict': 'supported', 'reason': HIDDEN,
               'assertion_checks': [{'assertion': atom['assertion'], 'verdict': 'supported',
                                     'support_ids': list(range(len(c['supports']))), 'reason': HIDDEN}
                                    for atom in assertion_units(c['text'])]}
              for i, c in enumerate(data['claims'])]
    data.update(answer_backend='codex', answer_status='grounded_output', evidence=evidence,
                citation_ids_validated=True, exact_support_quotes_validated=True, draft_output=HIDDEN,
                answer='\n\n'.join(c['text']+' '+''.join(f'[{i}]' for i in c['citations']) for c in claims),
                support_review={'accepted': deepcopy(data['claims']), 'checks': checks},
                unresolved_subquestions=[{'text': HIDDEN}] if gap else [])
    if mutate:
        mutate(data)
    data['evidence_coverage'] = build_evidence_coverage(data)
    answer = Record('local_model', 'research_answer', job, '', data)
    other = Record('local_model', 'research_answer', job, '', {'answer': HIDDEN})
    store.commit_page(job, 'fixture', [*pages, answer, other], next_cursor=None, exhausted=True)
    if status != 'running':
        store.transition(job, status)
    params = {'answer_key': answer.key, 'content_hash': answer.content_hash,
              'records_revision': store.job_progress(job)['records_revision']}
    return f'/api/jobs/{job}/export/evidence.zip', params, pages


def test_exact_job_version_limits_auth_and_no_alternate_results(app):
    store, client = app
    path, params, pages = publish(store, same_page=True)
    assert pages[0].key == pages[1].key and pages[0].content_hash != pages[1].content_hash
    assert client.get(path, params=params, headers={'x-research-token': 'wrong'}).status_code == 401
    assert client.get(path, params=params, headers={'origin': 'https://other.invalid'}).status_code == 403
    assert client.get(path).status_code == 422
    duplicate = [*params.items(), ('answer_key', params['answer_key'])]
    assert client.get(path, params=duplicate).status_code == 422
    for key in params:
        assert client.get(path, params={**params, key: 'bad'}).status_code == 422
    assert client.get(path, params={**params, 'records_revision': '0'}).status_code == 409
    for key in ('answer_key', 'content_hash'):
        assert client.get(path, params={**params, key: '0'*64}).status_code == 404
    other, selection, _ = publish(store)
    assert client.get(other, params={**params, 'records_revision': selection['records_revision']}).status_code == 404
    with store.connection() as db:
        db.execute('DELETE FROM observations WHERE job_id=? AND record_key=? AND content_hash=?',
                   (path.split('/')[3], pages[0].key, pages[0].content_hash))
    denied = client.get(path, params=params)
    assert denied.status_code == 404 and QUOTES[1] not in denied.text and HIDDEN not in denied.text


@pytest.mark.parametrize('status', ['running', 'paused', 'interrupted', 'cancelled', 'failed'])
def test_unsettled_or_failed_task_never_downloads(app, status):
    store, client = app
    path, params, _ = publish(store, status=status)
    assert client.get(path, params=params).status_code == 404


@pytest.mark.parametrize('text', [
    'Authorization: Bearer not-a-real-access-value',
    'Cookie: session=example-value',
    '请不要导出这个 API_KEY="example-value"',
    '标注为内部资料，请勿对外分享。',
    'Confidential internal notes: example.',
    'Link: https://public.invalid/news',
    'URL https%3A%2F%2Fsecret.invalid/example',
    r'Local file C:\Users\example\notes.txt',
    'Copied from /home/example/private.txt',
    'Model copied a password: example-only',
])
def test_refuse_risky_values_even_inside_an_audited_quote_or_claim(app, text):
    store, client = app
    for args in ({'quotes': [QUOTES[0], text], 'claim': 'A neutral summary.'},
                 {'claim': text}):
        path, params, _ = publish(store, **args)
        result = client.get(path, params=params)
        assert result.status_code == 404 and text not in result.text and HIDDEN not in result.text


@pytest.mark.parametrize('case', [
    'unsupported_second', 'missing_proof', 'bad_range', 'bad_citations',
    'bad_timestamp', 'wrong_status', 'unreviewed_atom', 'no_gap_flag', 'long_claim',
])
def test_incomplete_or_corrupt_coverage_aborts_entire_projection(app, case):
    store, client = app

    def mutate(answer):
        c = answer['claims'][1]
        if case == 'unsupported_second':
            answer['support_review']['checks'][1]['context_conflict'] = True
        elif case == 'missing_proof':
            c['supports'].clear()
        elif case == 'bad_range':
            c['supports'][0]['quote_range_in_excerpt']['start'] += 1
        elif case == 'bad_citations':
            c['citations'].append(1)
        elif case == 'bad_timestamp':
            answer['evidence'][1]['observed_at'] = answer['evidence'][0]['observed_at']
        elif case == 'wrong_status':
            answer['answer_status'] = 'insufficient_evidence'
        elif case == 'unreviewed_atom':
            c['text'] += '\nUnreviewed extra assertion.'
            answer['support_review']['checks'][1]['assertion_checks'].append(
                {'assertion': 1, 'verdict': 'uncertain', 'support_ids': []})
        elif case == 'no_gap_flag':
            del answer['insufficient']
        elif case == 'long_claim':
            c['text'] = 'x'*8193
        answer['support_review']['accepted'] = deepcopy(answer['claims'])

    path, params, _ = publish(store, mutate=mutate)
    result = client.get(path, params=params)
    assert result.status_code == 404 and 'content-disposition' not in result.headers
    assert QUOTES[0] not in result.text and HIDDEN not in result.text


def test_same_support_reused_only_after_each_claim_passes_its_own_checks(app):
    from research_crawler.exports.evidence_projection import evidence_projection

    store, _ = app

    def share(answer):
        other = deepcopy(answer['claims'][0])
        other['text'] = 'There were twelve seats at the first capture.'
        answer['claims'][1] = other
        answer['support_review']['accepted'][1] = deepcopy(other)

    path, params, _ = publish(store, mutate=share)
    result = evidence_projection(store, path.split('/')[3], **params)
    assert len(result['supports']) == 1
    assert [c['support_ids'] for c in result['claims']] == [[0], [0]]
    assert HIDDEN not in json.dumps(result)


def test_three_independent_offline_exports_and_exact_allowlist(app):
    from research_crawler.exports.evidence_package import verify_package

    store, client = app
    for args in ({'same_page': True}, {'quotes': [QUOTES[0]], 'gap': True, 'status': 'partial'},
                 {'quotes': [UNICODE, QUOTES[1]], 'claim': '🪐 合并的来源含示例和座位数。'}):
        path, params, pages = publish(store, **args)
        response = client.get(path, params=params)
        assert response.status_code == 200
        assert response.headers['content-type'] == 'application/zip'
        assert response.headers['content-disposition'] == 'attachment; filename="research-evidence.zip"'
        assert response.headers['cache-control'] == 'no-store'
        projection = verify_package(response.content)
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            assert set(archive.namelist()) == {'manifest.json', 'report.html'}
            for name in archive.namelist():
                content = archive.read(name).decode()
                assert HIDDEN not in content and 'private.invalid' not in content
                assert '2026-11-12' not in content
        assert set(projection) == {'schema', 'records_revision', 'answer_status', 'insufficient',
                                   'limitations', 'claims', 'supports'}
        assert projection['schema'] == 'research-evidence-package-v1'
        assert projection['records_revision'] == params['records_revision']
        assert projection['insufficient'] is args.get('gap', False)
        assert projection['answer_status'] == 'grounded_output'
        if args.get('gap'):
            assert projection['limitations']
        quotes = args.get('quotes', QUOTES)
        if 'claim' in args:
            assert projection['claims'] == [{'index': 0, 'text': args['claim'], 'support_ids': [0, 1]}]
        else:
            assert projection['claims'] == [{'index': i, 'text': q, 'support_ids': [i]}
                                            for i, q in enumerate(quotes)]
        assert projection['supports'] == [
            {'id': i, 'citation': i+1, 'reference': f'record:{p.key}@{p.content_hash}',
             'field': 'markdown', 'start': len(PREFIX), 'end': len(PREFIX)+len(quotes[i]),
             'quote': quotes[i], 'captured_at': p.observed_at}
            for i, p in enumerate(pages)]


def test_reviewed_markdown_links_export_only_original_slices(app):
    from research_crawler.exports.evidence_package import verify_package

    store, client = app
    first = '🧭 [Success Criterion 2.5.8]'
    middle = ' requires a [pointer input]'
    end = ' of at least 24 CSS pixels.'
    link1 = '(https://w3.org/TR/WCAG22#target-size-minimum)'
    link2 = '(https://www.w3.org/WAI/WCAG22/Understanding/target-size-minimum.html#dfn-pointer-input)'
    quote = first + link1 + middle + link2 + end
    path, params, pages = publish(store, quotes=[quote, QUOTES[0]], claim='The cited criterion has a minimum.',
                                  public_source=True)
    response = client.get(path, params=params)
    assert response.status_code == 200
    result = verify_package(response.content)
    assert '分段' in result['limitations'] and '省略链接目标' in result['limitations']
    assert result['claims'][0]['support_ids'] == [0, 1, 2, 3]
    parts = result['supports']
    assert [p['citation'] for p in parts] == [1, 1, 1, 2]
    assert [p['quote'] for p in parts] == [first, middle, end, QUOTES[0]]
    for part in parts:
        page = pages[part['citation']-1]
        assert part['reference'] == f'record:{page.key}@{page.content_hash}'
        assert page.payload[part['field']][part['start']:part['end']] == part['quote']
    assert parts[0]['start'] == len(PREFIX)
    assert parts[1]['start'] - parts[0]['end'] == len(link1)
    assert parts[2]['start'] - parts[1]['end'] == len(link2)
    assert parts[2]['end'] == len(PREFIX) + len(quote)
    for value in (b'w3.org', b'https://', b'dfn-pointer-input', HIDDEN.encode()):
        assert value not in response.content


@pytest.mark.parametrize('quote', [
    'Read the [public page](https://www.w3.org/guide) and Cookie: session=fixture.',
    'Read the [public page](https://www.w3.org/guide) then see https://www.w3.org/secret.',
    'Read the [public page](https://www.w3.org/guide?token=fixture) for further context.',
    'Read the [public page](https://other.example.org/guide) for further context.',
    'Read the [public page](https://www.w3.org/guide for further context.',
    'Read the [API](https://www.w3.org/guide) key: never-share-this.',
])
def test_malformed_or_private_split_aborts_whole_package(app, quote):
    store, client = app
    path, params, _ = publish(store, quotes=[QUOTES[0], quote], claim='A neutral summary.', public_source=True)
    response = client.get(path, params=params)
    assert response.status_code == 404
    assert 'content-disposition' not in response.headers and b'w3.org' not in response.content


def test_link_split_cannot_salvage_invalid_reviewed_locator(app):
    store, client = app

    def corrupt(answer):
        answer['claims'][0]['supports'][0]['quote_range_in_source']['start'] += 1
        answer['support_review']['accepted'] = deepcopy(answer['claims'])

    path, params, _ = publish(store, quotes=['A [guide](https://www.w3.org/guide) explains the criterion.'],
                              public_source=True, claim='The criterion is explained.', mutate=corrupt)
    assert client.get(path, params=params).status_code == 404


def test_expansion_respects_the_total_support_limit(app, monkeypatch):
    from research_crawler.exports import evidence_projection as projection

    store, client = app
    quote = 'A [guide](https://www.w3.org/guide) explains the criterion.'
    path, params, _ = publish(store, quotes=[quote], claim='A criterion is explained.', public_source=True)
    assert client.get(path, params=params).status_code == 200
    monkeypatch.setattr(projection, 'MAX_SUPPORTS', 1)
    assert client.get(path, params=params).status_code == 404


@pytest.mark.parametrize('kind', ['bound', 'stale', 'different_job_question', 'credential', 'email', 'url', 'private_context'])
def test_gap_is_a_validated_public_fragment_not_free_form_output(app, kind):
    from research_crawler.exports.evidence_package import verify_package
    from research_crawler.intelligence.question_gaps import question_units, recorded_gaps

    store, client = app
    missing = 'How many installer downloads were recorded in 24 hours'
    if kind == 'credential':
        missing += ' with API key: example-only'
    if kind == 'email':
        missing += ' by name@example.xyz'
    if kind == 'url':
        missing += ' at https://private.invalid/hidden'
    question = 'When was the release? ' + missing + '?'

    if kind == 'private_context':
        question = 'Internal use only. ' + question

    def bind(answer):
        record = recorded_gaps(question_units(question), [2])
        if kind == 'stale':
            record['binding'] = 'f'*64
        answer.update(question=question, unresolved_question_refs={**record, 'text': HIDDEN})

    path, params, _ = publish(store, quotes=[QUOTES[0]], gap=True, status='partial', mutate=bind,
                              question=HIDDEN if kind == 'different_job_question' else question)
    response = client.get(path, params=params)
    assert response.status_code == 200
    projection = verify_package(response.content)
    assert projection['insufficient'] and '证据不足' in projection['limitations']
    assert ('待核实的原问题片段' in projection['limitations']) == (kind == 'bound')
    assert ('installer downloads' in projection['limitations']) == (kind == 'bound')
    assert 'When was the release' not in projection['limitations'] and HIDDEN.encode() not in response.content
    if kind == 'bound':
        assert '「' + missing + '」' in projection['limitations']
