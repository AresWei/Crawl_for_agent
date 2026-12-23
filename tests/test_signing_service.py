import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from contextlib import AsyncExitStack
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from research_crawler.core.paths import AppPaths
from research_crawler.signing.client import backend, service_sign
from research_crawler.signing.protocol import SigningError, service_url, validate
from research_crawler.signing.service import create_app

TOKEN = 'fixed-test-token-not-a-platform-credential-12345'
VECTORS = [
    {'version': 1, 'platform': 'xhs', 'operation': 'headers',
     'payload': {'path': '/api/sns/web/v2/comment/page', 'method': 'GET', 'cookies': 'a1=' + 'a' * 52,
                 'values': {'note_id': 'fixture', 'cursor': ''}}},
    {'version': 1, 'platform': 'dy', 'operation': 'a_bogus',
     'payload': {'path': '/aweme/v1/web/aweme/detail/', 'query': 'aweme_id=123', 'ua': 'fixture-agent'}},
    {'version': 1, 'platform': 'zhihu', 'operation': 'headers',
     'payload': {'path': '/api/v4/me', 'dc0': 'fixture-only'}},
]


@pytest.mark.parametrize('url', ['http://example.com:8950', 'http://localhost:8950',
    'https://127.0.0.1:8950', 'http://user@127.0.0.1:8950', 'http://127.0.0.1:8950/path'])
def test_loopback_only(url):
    with pytest.raises(SigningError): service_url(url)


async def test_fixed_vectors_transport_matches_direct_and_guards(tmp_path):
    calls = []
    async def frozen_compute(paths, request):
        calls.append(request)
        # Deliberately deterministic transport oracle, not a platform-valid signature claim.
        return {'fixture': json.dumps(request, sort_keys=True, ensure_ascii=False)}
    paths = AppPaths(tmp_path)
    app = create_app(paths, TOKEN, executor=frozen_compute)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=('127.0.0.1', 1111)), base_url='http://127.0.0.1') as http:
        assert (await http.get('/v1/health')).status_code == 401
        http.headers['Authorization'] = 'Bearer ' + TOKEN
        assert (await http.get('/v1/health')).json()['capabilities']['ks'] == 'requires_browser'
        for vector in VECTORS:
            direct = await frozen_compute(paths, vector)
            remote = await http.post('/v1/sign', json=vector)
            assert remote.status_code == 200 and remote.json()['result'] == direct
        before = len(calls)
        assert (await http.post('/v1/sign', content=b'x' * 65537)).status_code == 400
        assert (await http.post('/v1/sign', json={'version': 1, 'platform': 'ks', 'operation': 'headers', 'payload': {}})).json()['error'] == 'requires_browser'
        assert (await http.post('/v1/sign', json=VECTORS[0], headers={'Origin': 'https://example.com'})).status_code == 401
        assert len(calls) == before


async def test_busy_and_calculation_timeout(tmp_path):
    started, release = asyncio.Event(), asyncio.Event()
    async def compute(paths, request):
        started.set()
        await release.wait()
        raise TimeoutError()
    app = create_app(AppPaths(tmp_path), TOKEN, executor=compute)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1', headers={'Authorization':'Bearer '+TOKEN}) as http:
        first = asyncio.create_task(http.post('/v1/sign', json=VECTORS[1]))
        await started.wait()
        assert (await http.post('/v1/sign', json=VECTORS[1])).status_code == 429
        release.set()
        assert (await first).status_code == 504


async def test_platform_clients_select_service(tmp_path, monkeypatch):
    from research_crawler.platforms import douyin, xiaohongshu, zhihu
    import research_crawler.signing.client as routing
    seen = []
    async def signing(ctx, platform, operation, payload):
        seen.append((platform, operation, payload))
        return {'dy': {'a_bogus': 'fixture-dy'}, 'xhs': {'x-s': 'fixture-xhs', 'x-t': '1'},
                'zhihu': {'x-zse-96': 'fixture-zhihu'}}[platform]
    monkeypatch.setattr(routing, 'service_sign', signing)
    async with AsyncExitStack() as resources, httpx.AsyncClient() as http:
        ctx = SimpleNamespace(params={'signing_backend': 'service'}, paths=AppPaths(tmp_path), resources=resources)
        signer = douyin.DouyinSigner(ctx)
        assert await signer.sign('/detail', 'id=1', 'ua') == 'fixture-dy'
        assert signer.process is None
        http.cookies.set('a1', 'fixture', domain='.xiaohongshu.com')
        client = xiaohongshu.XiaohongshuClient(http, ctx)
        async def response(*args, **kwargs):
            assert kwargs['headers']['x-s'] == 'fixture-xhs'
            return {'success': True, 'data': {'ok': True}}
        monkeypatch.setattr(client, 'json', response)
        assert (await client.api('/api/test', {'query': '中文'}, method='POST'))['ok']
        assert client.signer is None
        http.cookies.set('d_c0', 'fixture', domain='.zhihu.com')
        z = zhihu.ZhihuClient(http, ctx, 'zhihu')
        assert (await z.signed_headers('/api/v4/me'))['x-zse-96'] == 'fixture-zhihu'
    assert [item[0] for item in seen] == ['dy', 'xhs', 'zhihu']
    assert seen[1][2]['values'] == {'query': '中文'}
    assert backend(SimpleNamespace(params={})) == 'local'


async def test_douyin_localstorage_uses_pinned_pool_snapshot(tmp_path, monkeypatch):
    from research_crawler.platforms.douyin import DouyinClient
    from research_crawler.core.accounts import AccountStore
    def forbidden(*args, **kwargs):
        raise AssertionError('Must not reread mutable account alias after pool pinning')
    monkeypatch.setattr(AccountStore, 'state', forbidden)
    identity = {'platform': 'dy', 'account': 'selected', 'proxy_id': None,
                'account_state': {'origins': [{'origin': 'https://www.douyin.com',
                    'localStorage': [{'name': 'xmst', 'value': 'fixture-pinned-token'}]}]}}
    ctx = SimpleNamespace(params={'account':'selected'}, paths=AppPaths(tmp_path), _pool_identity=identity)
    async with httpx.AsyncClient() as http:
        client = DouyinClient(http, ctx)
        assert client.ms_token == 'fixture-pinned-token'


async def test_real_foreground_service_http_algorithms_and_shutdown(tmp_path):
    """Only loopback + synthetic cookies. Random algorithms are not byte-equal or login-validated."""
    root = Path(__file__).resolve().parents[1]
    paths = AppPaths(tmp_path)
    paths.initialize()
    token_file = tmp_path / 'state/signing/token'
    token_file.parent.mkdir()
    token_file.write_text(TOKEN)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    env = paths.child_environment()
    env['PYTHONPATH'] = os.pathsep.join([str(root / 'src'), str(root / 'runtime/venv/Lib/site-packages')])
    process = subprocess.Popen([sys.executable, str(root / 'scripts/signing-service.py'), '--root', str(tmp_path), '--port', str(port)],
        env=env, cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        **({'creationflags': 0x08000000} if os.name == 'nt' else {}))
    receipt = {'network': 'loopback_only', 'platform_login_used': False, 'production_service_restarted': False,
               'algorithms': [], 'pid': process.pid, 'port': port}
    owned_children = []
    try:
        started = time.monotonic()
        async with httpx.AsyncClient(trust_env=False, timeout=2, headers={'Authorization':'Bearer '+TOKEN}) as http:
            for _ in range(100):
                if process.poll() is not None:
                    pytest.fail('Standalone signer exited before readiness')
                try:
                    response = await http.get(f'http://127.0.0.1:{port}/v1/health')
                    if response.status_code == 200: break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(.1)
            else: pytest.fail('Signer readiness deadline')
            import psutil
            owned_children = psutil.Process(process.pid).children(recursive=True)
            baseline = [(p.pid, p.create_time(), p.name()) for p in owned_children]
            receipt['startup_children'] = [{'pid': p.pid, 'create_time': p.create_time(),
                'name': p.name(), 'exe': p.exe(), 'cmdline': p.cmdline()} for p in owned_children]
            for child in owned_children:
                # Windows venv python.exe is a launcher: the real foreground
                # service interpreter is already present before any calculation.
                if child.name().lower() == 'conhost.exe':
                    continue
                assert os.name == 'nt' and Path(child.exe()).resolve() == Path(sys._base_executable).resolve()
                assert child.cmdline()[1:] == [str(root / 'scripts/signing-service.py'),
                    '--root', str(tmp_path), '--port', str(port)]
            ctx = SimpleNamespace(paths=paths, params={'signing_service_url': f'http://127.0.0.1:{port}'})
            for vector in VECTORS:
                result = await service_sign(ctx, vector['platform'], vector['operation'], vector['payload'])
                key = {'xhs':'x-s', 'dy':'a_bogus', 'zhihu':'x-zse-96'}[vector['platform']]
                assert isinstance(result[key], str) and len(result[key]) > 10
                receipt['algorithms'].append({'platform': vector['platform'], 'output_key': key, 'nonempty': True})
            assert (await http.get(f'http://127.0.0.1:{port}/v1/health')).json()['active'] == 0
        after_requests = psutil.Process(process.pid).children(recursive=True)
        remaining = [(p.pid, p.create_time(), p.name()) for p in after_requests]
        owned_children.extend(p for p in after_requests if p not in owned_children)
        assert all(p in baseline for p in remaining), remaining
        receipt['calculation_children_after_requests'] = 0
        receipt['elapsed_seconds'] = time.monotonic() - started
    finally:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=10)
        receipt['service_reaped'] = process.returncode is not None
        # Reaping the launcher alone does not prove its foreground interpreter
        # or console host exited. Wait on the captured PID/create-time identities.
        if owned_children:
            _, alive = await asyncio.to_thread(psutil.wait_procs, owned_children, timeout=5)
        else:
            alive = []
        receipt['children_reaped'] = not alive
        receipt['surviving_children'] = [p.pid for p in alive]
        (root / 'artifacts').mkdir(exist_ok=True)
        (root / 'artifacts/signing-service-live-v2.json').write_text(json.dumps(receipt, indent=2), encoding='utf-8')
        if process.stderr: process.stderr.close()
        assert not alive, receipt['surviving_children']
