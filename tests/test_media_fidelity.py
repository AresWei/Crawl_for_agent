import asyncio
import hashlib
import io
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
from PIL import Image

from research_crawler.media.manager import download
from research_crawler.platforms.xiaohongshu import normalize_note
from research_crawler.platforms.xiaohongshu_media import build_media_items, extract_video_urls
from test_media import runtime as media_runtime, asset
from research_crawler.core.jobs import JobRunner


def runtime(tmp_path):
    paths, store, _ = media_runtime(tmp_path)
    return paths, store, JobRunner(store, paths)


def png(width=32, height=24):
    out=io.BytesIO(); Image.new('RGB',(width,height),'green').save(out,format='PNG'); return out.getvalue()


def reps():
    return [
        {'url':'https://fixture.test/low','width':16,'height':12,'representation_kind':'platform_version'},
        {'url':'https://fixture.test/high','backup_urls':['https://fixture.test/high-copy'],
         'width':32,'height':24,'representation_kind':'platform_version','source_field':'image.info_list[1].url'},
    ]


def test_xhs_only_returned_urls_and_keeps_representation_metadata():
    note={'note_id':'fixture','type':'video','video':{'consumer':{'origin_video_key':'private-key-not-a-url'},
        'media':{'stream':{'h264':[
            {'master_url':'https://fixture.test/low','height':720,'width':1280,'avg_bitrate':100},
            {'master_url':'https://fixture.test/high','height':1080,'avg_bitrate':200,
             'backup_urls':['https://fixture.test/high-copy','//fixture.test/not-absolute']}]}}}}
    record=normalize_note(note)
    main=record.payload['media'][0]
    assert main['url']=='https://fixture.test/high'
    assert main['representations'][0]['backup_urls']==['https://fixture.test/high-copy']
    assert main['representations'][1]['url']=='https://fixture.test/low'
    assert main['representations'][0]['height']==1080
    assert all('private-key' not in url for url in extract_video_urls(note))
    assert extract_video_urls({'type':'video','video':{'consumer':{'origin_video_key':'only-key'}}})==[]
    image=build_media_items({'type':'normal','image_list':[{'url_pre':'https://fixture.test/preview',
        'width':4000,'height':3000,'url_default':'https://fixture.test/default'}]})[0]
    assert image['url'].endswith('/default')
    assert not image['representations'][0].get('width')  # parent sizes do not prove delivered size
    assert image['representations'][1]['representation_kind']=='preview'


@pytest.mark.asyncio
@pytest.mark.parametrize('lower_allowed',[False,True])
async def test_quality_policy_no_silent_downgrade_and_same_variant_backup(tmp_path,lower_allowed):
    calls=[]
    def respond(request):
        calls.append(request.url.path)
        if request.url.path.startswith('/high'):return httpx.Response(404)
        return httpx.Response(200,stream=httpx.ByteStream(png(16,12)),headers={'content-type':'image/png'})
    paths,store,runner=runtime(tmp_path)
    runner.register('media.download',lambda ctx:download(ctx,transport=httpx.MockTransport(respond)))
    job=store.create_job('media.download',{'urls':[{'url':reps()[0]['url'],'kind':'image','representations':reps()}],
        'allow_lower_quality':lower_allowed,'retries':0})
    result=await runner.run(job['id'])
    data=asset(store,job['id']); choice=data['quality_selection']
    assert calls[:2]==['/high','/high-copy']
    assert len(calls)==(3 if lower_allowed else 2)
    assert result['status']==('complete' if lower_allowed else 'partial'),result
    assert choice['downgraded'] is lower_allowed
    assert choice['offered'][0]['width']==32
    assert data['canonical_source_version']
    if lower_allowed:
        assert data['files'][0]['verification']['width']==16
        assert choice['selection_reason']=='explicit_lower_quality_fallback'
    else:assert choice['lower_quality_not_attempted']


@pytest.mark.asyncio
@pytest.mark.parametrize('body,reason',[(b'not-an-image','image_decode_failed'),(png(8,8),'source_dimensions_mismatch')])
async def test_bad_or_wrong_dimensions_retains_bytes_but_is_partial(tmp_path,body,reason):
    paths,store,runner=runtime(tmp_path)
    runner.register('media.download',lambda ctx:download(ctx,transport=httpx.MockTransport(
        lambda request:httpx.Response(200,stream=httpx.ByteStream(body),headers={'content-type':'image/png'}))))
    job=store.create_job('media.download',{'urls':[{'kind':'image','url':'https://fixture.test/image','width':32,'height':24}]})
    assert (await runner.run(job['id']))['status']=='partial'
    data=asset(store,job['id']);file=data['files'][0]
    assert data['reason']==reason and file['verification']['status']=='failed'
    assert Path(file['path']).read_bytes()==body and file['sha256']==hashlib.sha256(body).hexdigest()
    assert file['transport_complete'] is True


@pytest.mark.asyncio
async def test_valid_image_highest_variant_same_quality_backup(tmp_path):
    calls=[]
    def respond(request):
        calls.append(request.url.path)
        return httpx.Response(404) if request.url.path=='/high' else httpx.Response(200,stream=httpx.ByteStream(png()),headers={'content-type':'image/png'})
    _,store,runner=runtime(tmp_path)
    runner.register('media.download',lambda ctx:download(ctx,transport=httpx.MockTransport(respond)))
    job=store.create_job('media.download',{'urls':[{'url':reps()[0]['url'],'kind':'image','representations':reps()}],'retries':0})
    assert (await runner.run(job['id']))['status']=='complete'
    data=asset(store,job['id'])
    assert calls==['/high','/high-copy'] and data['quality_selection']['downgraded'] is False
    assert data['files'][0]['verification']['decode_verified'] is True


@pytest.mark.asyncio
async def test_video_real_probe_tracks_duration_and_missing_audio(tmp_path):
    executable=shutil.which('ffmpeg')
    if not executable or not shutil.which('ffprobe'):pytest.skip('Requires existing local ffmpeg/ffprobe')
    paths,store,runner=runtime(tmp_path)
    video=paths.root/'temp'/'fixture.mp4'
    subprocess.run([executable,'-v','error','-y','-f','lavfi','-i','color=c=blue:s=64x64:r=10:d=1',
        '-an','-c:v','mpeg4',str(video)],check=True,capture_output=True,env=paths.child_environment())
    body=video.read_bytes()
    runner.register('media.download',lambda ctx:download(ctx,transport=httpx.MockTransport(
        lambda request:httpx.Response(200,stream=httpx.ByteStream(body),headers={'content-type':'video/mp4'}))))
    for audio_expected in (False,True):
        job=store.create_job('media.download',{'urls':[{'kind':'video','url':'https://fixture.test/video',
            'width':64,'height':64,'duration_seconds':1,'audio_expected':audio_expected}]})
        result=await runner.run(job['id']);data=asset(store,job['id'])
        assert result['status']==('partial' if audio_expected else 'complete'),result
        if audio_expected:assert data['reason']=='expected_audio_track_missing'
        else:
            verification=data['files'][0]['verification']
            assert verification['packet_probe_verified'] and verification['duration_seconds']==pytest.approx(1)
            assert verification['tracks'][0]['packets']==10 and verification['decode_verified'] is False


@pytest.mark.asyncio
@pytest.mark.parametrize('status',[401,403,429])
async def test_access_restriction_never_retries_or_downgrades(tmp_path,status):
    from research_crawler.core.crawl_safety import CrawlAccessPaused
    from research_crawler.core.jobs import JobContext
    from contextlib import AsyncExitStack
    calls=[]
    def respond(request):
        calls.append(request.url.path);return httpx.Response(status,headers={'retry-after':'1'})
    paths,store,_=runtime(tmp_path)
    job=store.create_job('media.download',{'urls':[{'kind':'image','url':reps()[0]['url'],'representations':reps()}],
        'allow_lower_quality':True,'retries':4})
    store.transition(job['id'], 'running')
    async with AsyncExitStack() as stack:
        ctx=JobContext(job['id'],job['params'],store,paths,stack)
        with pytest.raises(CrawlAccessPaused):await download(ctx,transport=httpx.MockTransport(respond))
    assert calls==['/high']


@pytest.mark.asyncio
async def test_same_variant_decode_failure_keeps_rejected_bytes_then_uses_backup(tmp_path):
    calls=[]
    def respond(request):
        calls.append(request.url.path)
        body=b'invalid-image' if request.url.path=='/high' else png()
        return httpx.Response(200,stream=httpx.ByteStream(body),headers={'content-type':'image/png'})
    _,store,runner=runtime(tmp_path)
    runner.register('media.download',lambda ctx:download(ctx,transport=httpx.MockTransport(respond)))
    job=store.create_job('media.download',{'urls':[{'kind':'image','url':reps()[0]['url'],'representations':reps()}]})
    assert (await runner.run(job['id']))['status']=='complete'
    data=asset(store,job['id'])
    assert calls==['/high','/high-copy'] and not data['quality_selection']['downgraded']
    assert len(data['files'])==2 and data['files'][0]['role']=='rejected_representation'
    assert Path(data['files'][0]['path']).read_bytes()==b'invalid-image'
    assert data['files'][1]['verification']['decode_verified']


@pytest.mark.asyncio
async def test_legacy_frozen_manifest_upgrades_without_recollecting_source(tmp_path):
    import json
    paths,store,runner=runtime(tmp_path)
    calls=[]
    def respond(request):
        calls.append(request.url.path)
        return httpx.Response(200,stream=httpx.ByteStream(png()),headers={'content-type':'image/png'})
    runner.register('media.download',lambda ctx:download(ctx,transport=httpx.MockTransport(respond)))
    job=store.create_job('media.download',{'urls':[{'kind':'image','url':'https://fixture.test/image'}]})
    folder=paths.run(job['id'])/'media';folder.mkdir(parents=True,exist_ok=True)
    manifest={'version':2,'assets':[{'id':'legacy-fixture','candidate':{'kind':'image','url':'https://fixture.test/image','backup_urls':[]},
        'provenance':{'selection':'explicit_url','platform':'web'}}]}
    (folder/'manifest.json').write_text(json.dumps(manifest),encoding='utf-8')
    assert (await runner.run(job['id']))['status']=='complete'
    updated=json.loads((folder/'manifest.json').read_text(encoding='utf-8'))
    assert updated['version']==3 and updated['fidelity_policy']=={'allow_lower_quality':False}
    assert asset(store,job['id'])['canonical_source_version']
    assert calls==['/image']
