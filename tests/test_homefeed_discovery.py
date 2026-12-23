"""Synthetic protocol regression fixtures; live evidence is recorded separately."""
import json

import httpx
import pytest

from research_crawler.adapters import platform_discovery
from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.store import Store
from account_fixtures import save_collection_account


def setup(tmp_path, respond, params, *, login=False):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    if login:
        save_collection_account(paths, 'xhs', 'fixture', {'cookies': [
            {'name': 'a1', 'value': 'fixture-cookie-secret', 'domain': '.xiaohongshu.com', 'path': '/', 'expires': -1}], 'origins': []})
        params = dict(params, account='fixture')
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    runner.register('platform.discover', lambda ctx: platform_discovery.collect(ctx,
        transport=httpx.MockTransport(respond), interval=0))
    job = store.create_job('platform.discover', params)
    return runner, store, job['id']


def nav():
    return httpx.Response(200, json={'code': -101, 'data': {'wbi_img': {
        'img_url': 'https://i0.hdslb.com/bfs/wbi/' + 'a' * 32 + '.png',
        'sub_url': 'https://i0.hdslb.com/bfs/wbi/' + 'b' * 32 + '.png'}}})


@pytest.mark.asyncio
async def test_bili_trending_snapshot_resume_no_refetch_topic_not_video(tmp_path):
    calls = []
    def respond(request):
        calls.append(request.url.path)
        if request.url.path.endswith('/nav'):
            return nav()
        assert 'w_rid' in request.url.params
        return httpx.Response(200, json={'code': 0, 'data': {'trending': {'list': [
            {'keyword': word, 'show_name': word, 'heat_score': 100 + i, 'uri': ''}
            for i, word in enumerate(('甲话题', '乙话题'))]}}})
    runner, store, job = setup(tmp_path, respond, {'platform': 'bili', 'mode': 'trending', 'max_items': 1})
    first = await runner.run(job)
    assert first['status'] == 'partial' and len(calls) == 2
    store.resume_job(job, max_items=2)
    resumed = await runner.run(job)
    assert resumed['status'] == 'complete' and len(calls) == 2
    rows = sorted(store.observations(job), key=lambda r: r['coverage']['rank_at_observation'])
    assert [r['kind'] for r in rows] == ['topic', 'topic']
    assert [r['source_date'] for r in rows] == [None, None]
    assert rows[1]['payload']['raw_topic']['heat_score'] == 101
    assert 'w_rid' not in json.dumps(rows) and not resumed['summary']['network_pages_this_run']


def video(identity):
    return {'id': identity, 'goto': 'av', 'bvid': f'BV{identity}', 'title': f'视频{identity}',
            'uri': f'https://www.bilibili.com/video/BV{identity}', 'pubdate': 1700000000,
            'owner': {}, 'stat': {'view': 10}}


@pytest.mark.asyncio
async def test_bili_homepage_pages_preserve_caps_and_never_infer_end(tmp_path):
    calls = []
    def respond(request):
        if request.url.path.endswith('/nav'):
            return nav()
        values = dict(request.url.params)
        calls.append(values)
        return httpx.Response(200, json={'code': 0, 'data': {'item': [video(1), video(2)] if values['fresh_idx'] == '0' else [video(2), video(3)]}})
    runner, store, job = setup(tmp_path, respond, {'platform': 'bili', 'mode': 'homefeed', 'max_items': 1, 'max_pages': 1})
    assert (await runner.run(job))['status'] == 'partial'
    store.resume_job(job, max_items=3)
    result = await runner.run(job)
    assert result['status'] == 'partial' and len(calls) == 2
    assert calls[0]['fresh_type'] == '0' and calls[1]['fresh_type'] == '4'
    assert calls[1]['last_showlist'] == 'av_n_1,av_n_2'
    assert len(store.observations(job)) == 3
    assert result['summary']['coverage'][0]['reason'] == 'record_limit'
    assert all(r['source_date_field'] == 'data.item[].pubdate' for r in store.observations(job))
    store.transition(job, 'pending')
    assert (await runner.run(job))['status'] == 'partial' and len(calls) == 2


@pytest.fixture
def signer(monkeypatch):
    import xhshow
    class FixtureSigner:
        def sign_headers_post(self, **kwargs):
            return {'x-s': 'fixture-signature-secret', 'x-t': '1'}
    monkeypatch.setattr(xhshow, 'Xhshow', FixtureSigner)


def note(identity):
    return {'id': str(identity), 'model_type': 'note', 'xsec_token': 'public-card-token',
        'note_card': {'display_title': f'原始标题{identity}', 'type': 'normal',
            'user': {'user_id': 'fixture-author', 'nickname': '作者名'},
            'interact_info': {'liked_count': '1.2万'}, 'cover': {'url_default': 'https://example.com/cover.jpg'}}}


@pytest.mark.asyncio
async def test_xhs_cursor_resume_masks_auth_and_does_not_invent_detail_fields(tmp_path, signer):
    calls = []
    def respond(request):
        body = json.loads(request.content)
        calls.append(body)
        assert request.headers['x-s'] == 'fixture-signature-secret'
        first = not body['cursor_score']
        return httpx.Response(200, json={'success': True, 'data': {
            'items': [note(1), note(2)] if first else [note(2), note(3)], 'cursor_score': 'next'}})
    runner, store, job = setup(tmp_path, respond, {'platform': 'xhs', 'mode': 'homefeed', 'max_items': 1, 'max_pages': 3}, login=True)
    assert (await runner.run(job))['status'] == 'partial'
    store.resume_job(job, max_items=5)
    result = await runner.run(job)
    assert result['status'] == 'partial' and len(calls) == 2
    assert result['summary']['coverage'][0]['reason'] == 'repeated_cursor'
    assert calls[1]['refresh_type'] == 3 and calls[1]['note_index'] == 2 and calls[1]['cursor_score'] == 'next'
    rows = store.observations(job)
    assert len(rows) == 3
    for row in rows:
        assert row['payload']['liked_count'] == '1.2万'
        assert row['payload']['comment_count'] is None and row['payload']['desc'] == ''
        assert row['source_date'] is None and row['source_date_field'] is None
        assert not row['coverage']['detail_collected']
    serialized = json.dumps(store.checkpoint(job, 'discovery:xhs:homefeed:snapshots:v1'))
    assert 'fixture-cookie-secret' not in serialized and 'fixture-signature-secret' not in serialized
    assert 'fixture-author' not in serialized


@pytest.mark.asyncio
async def test_xhs_missing_session_is_auth_required_without_network(tmp_path):
    def respond(request):
        pytest.fail('No session must not trigger network')
    runner, store, job = setup(tmp_path, respond, {'platform': 'xhs', 'mode': 'homefeed'})
    assert (await runner.run(job))['status'] == 'auth_required'
    assert not store.observations(job)


@pytest.mark.asyncio
@pytest.mark.parametrize('status,body,reason', [(403, {}, 'access_denied'), (200, {'code': 0, 'data': {}}, 'invalid_source_schema')])
async def test_bili_blocked_and_shell_not_empty_success(tmp_path, status, body, reason):
    calls = []
    def respond(request):
        calls.append(request.url.path)
        return nav() if request.url.path.endswith('/nav') else httpx.Response(status, json=body)
    runner, store, job = setup(tmp_path, respond, {'platform': 'bili', 'mode': 'homefeed'})
    result = await runner.run(job)
    assert result['status'] == 'partial'
    if status == 403:
        assert result['summary']['reason'] == reason
        assert result['summary']['access_pause']['http_status'] == status
        assert result['summary']['coverage_complete'] is False
    else:
        assert result['summary']['coverage'][0]['reason'] == reason
    assert len(calls) == 2 and not store.observations(job)
