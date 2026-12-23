import json

import httpx
import pytest

from research_crawler.media.manager import download
from research_crawler.platforms.xiaohongshu import normalize_note
from test_media_fidelity import png, runtime


def source_job(store, note):
    record = normalize_note({"note_id": "fixture", **note})
    source = store.create_job('source', {})
    store.transition(source['id'], 'running')
    store.commit_page(source['id'], 'items', [record], next_cursor=None, exhausted=True)
    store.transition(source['id'], 'complete')
    return source, record


@pytest.mark.asyncio
async def test_cover_and_still_cannot_hide_missing_motion_and_resume_reuses_files(tmp_path):
    notes = [
        {'type': 'video', 'cover': {'url_default': 'https://fixture.test/still'}},
        {'type': 'normal', 'image_list': [{'url_default': 'https://fixture.test/still', 'live_photo': True}]},
    ]
    for index, note in enumerate(notes):
        paths, store, runner = runtime(tmp_path / str(index))
        calls = []
        def respond(request):
            calls.append(str(request.url))
            return httpx.Response(200, stream=httpx.ByteStream(png()), headers={'content-type': 'image/png'})
        runner.register('media.download', lambda ctx: download(ctx, transport=httpx.MockTransport(respond)))
        source, note_record = source_job(store, note)
        coverage = note_record.coverage['media']
        assert coverage['media_expected_count'] == 2 and coverage['media_missing_count'] == 1
        assert not coverage['media_complete']
        job = store.create_job('media.download', {'source_job_id': source['id']})
        result = await runner.run(job['id'])
        assert result['status'] == 'partial', result
        assert result['summary']['assets_complete'] == 1 and result['summary']['media_missing_count'] == 1
        rows = store.observations(job['id'])
        missing = next(row['payload'] for row in rows if row['payload'].get('availability') == 'missing')
        assert missing['files'] == [] and not missing['media_complete']
        assert missing['reason'] == coverage['media_missing'][0]['reason']
        manifest_path = paths.run(job['id']) / 'media' / 'manifest.json'
        identities = [asset['id'] for asset in json.loads(manifest_path.read_text(encoding='utf-8'))['assets']]
        store.resume_job(job['id'])
        assert (await runner.run(job['id']))['status'] == 'partial'
        assert len(calls) == 1
        assert identities == [asset['id'] for asset in json.loads(manifest_path.read_text(encoding='utf-8'))['assets']]


@pytest.mark.asyncio
async def test_only_missing_media_produces_manifest_and_partial_without_http(tmp_path):
    paths, store, runner = runtime(tmp_path)
    def unexpected(request):
        pytest.fail('Missing media must never issue a request')
    runner.register('media.download', lambda ctx: download(ctx, transport=httpx.MockTransport(unexpected)))
    source, note_record = source_job(store, {'type': 'video'})
    media = note_record.payload['media']
    assert len(media) == 1 and 'url' not in media[0]
    job = store.create_job('media.download', {'source_job_id': source['id']})
    result = await runner.run(job['id'])
    assert result['status'] == 'partial', result
    assert result['summary']['files'] == 0 and result['summary']['media_missing_count'] == 1
    assert result['summary']['results'][0]['reason'] == 'video_url_unavailable'
    assert (paths.run(job['id']) / 'media' / 'manifest.json').is_file()
    assert store.observations(job['id'])[0]['url'] == note_record.url
    assert not store.checkpoint(job['id'], 'media')['exhausted']
