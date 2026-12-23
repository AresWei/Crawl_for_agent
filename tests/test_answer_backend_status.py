"""Read-only status and UI payload checks; no real Codex, browser or model calls."""
import asyncio
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from types import SimpleNamespace
import httpx
import pytest
from research_crawler import service,cli
from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.store import Store
from research_crawler.intelligence import model_types as local_model


class LocalHealth:
    def __init__(self,*args,**kwargs):pass
    async def __aenter__(self):return self
    async def __aexit__(self,*args):pass
    async def health(self):return {'available':False,'configured':False,'status':'unavailable'}


@pytest.mark.asyncio
async def test_codex_status_caches_concurrent_and_negative_checks_separately_from_local(tmp_path,monkeypatch):
    calls=[];clock=[10.0]
    async def codex_health(root):
        calls.append(root)
        await asyncio.sleep(.01)
        return {'available':len(calls)==1,'provider':'codex_chatgpt','model_id':'codex-chatgpt-default',
                'account_quota_used':True,'api_key_used':False,'api_fallback':False}
    monkeypatch.setattr(service,'codex_model_health',codex_health)
    monkeypatch.setattr(service,'time',SimpleNamespace(monotonic=lambda:clock[0]))
    paths=AppPaths.discover(tmp_path);paths.initialize();store=Store(paths.database);runner=JobRunner(store,paths)
    async def unused(ctx):raise AssertionError('Status cannot execute an answer')
    runner.register('answer.model',unused)
    app=service.create_app(tmp_path,runner_override=runner)
    headers={'x-research-token':(tmp_path/'state/api-token').read_text()}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://127.0.0.1') as client:
        replies=await asyncio.gather(*[client.get('/api/status',headers=headers) for _ in range(4)])
        assert len(calls)==1
        for response in replies:
            assert response.status_code==200
            data=response.json()
            assert data['model'] == {'available': False, 'status': 'removed'}
            assert data['codex_model']['available'] is True and data['paid_api_enabled'] is False
        clock[0]=41.0
        assert (await client.get('/api/status',headers=headers)).json()['codex_model']['available'] is False
        assert (await client.get('/api/status',headers=headers)).json()['codex_model']['available'] is False
        assert len(calls)==2


def test_cli_status_reports_both_backends_without_completion(tmp_path,monkeypatch,capsys):
    calls=[]
    async def codex_health(root):
        calls.append(root)
        return {'available':True,'provider':'codex_chatgpt','model_id':'codex-chatgpt-default','account_quota_used':True}
    monkeypatch.setattr(service,'codex_model_health',codex_health)
    monkeypatch.setattr(service,'build_runner',lambda store,paths:(JobRunner(store,paths),{}))
    monkeypatch.setattr(sys,'argv',['research-crawler','--home',str(tmp_path),'status'])
    cli.main()
    data=json.loads(capsys.readouterr().out)
    assert data['model'] == {'available': False, 'status': 'removed'}
    assert data['codex_model']['available'] is True
    assert data['codex_model']['account_quota_used'] is True and calls==[tmp_path]


def test_ui_actual_backend_payload_helper_and_javascript_syntax():
    executable=shutil.which('node')
    if executable is None:pytest.skip('Node unavailable for non-browser JS fixture')
    source_path=Path(__file__).resolve().parents[1]/'src/research_crawler/ui/app.js'
    source=source_path.read_text(encoding='utf-8-sig')
    result=subprocess.run([executable,'--check',str(source_path)],capture_output=True,text=True,timeout=10)
    assert result.returncode==0,result.stderr
    helper=re.search(r'function answerBackendParams\(mode\)\{.*?\n\}',source,re.S).group()
    fixture="const assert=require('node:assert/strict');let backend='codex';const $=id=>({value:backend});\n"+helper+"""
assert.deepEqual(answerBackendParams('research'),{answer_backend:'codex',evidence_selection:'context'});
assert.deepEqual(answerBackendParams('model'),{answer_backend:'codex'});
assert.deepEqual(answerBackendParams('web-search'),{});
"""
    result=subprocess.run([executable,'-e',fixture],capture_output=True,text=True,timeout=10)
    assert result.returncode==0,result.stderr
    assert "answerBackend.value='codex'" in source
    assert 'Codex 账号（联网、使用现有额度）' in source


def test_unlogged_codex_enter_returns_unavailable_for_api_and_cli(tmp_path,monkeypatch,capsys):
    from fastapi.testclient import TestClient
    from research_crawler.intelligence import codex_model
    class Unlogged:
        def __init__(self,*args,**kwargs):pass
        async def __aenter__(self):raise local_model.LocalModelUnavailable('fixture: not logged in')
        async def __aexit__(self,*args):pass
        async def health(self):raise AssertionError('Failed entry cannot reach health or completion')
    monkeypatch.setattr(codex_model,'CodexModelClient',Unlogged)
    paths=AppPaths.discover(tmp_path);paths.initialize();store=Store(paths.database);runner=JobRunner(store,paths)
    async def unused(ctx):raise AssertionError('Status cannot execute answers')
    runner.register('answer.model',unused)
    with TestClient(service.create_app(tmp_path,runner_override=runner), base_url="http://127.0.0.1") as client:
        response=client.get('/api/status',headers={'x-research-token':(tmp_path/'state/api-token').read_text()})
        assert response.status_code==200
        assert response.json()['codex_model']['available'] is False
        assert response.json()['codex_model']['api_fallback'] is False
    monkeypatch.setattr(service,'build_runner',lambda store,paths:(runner,{}))
    monkeypatch.setattr(sys,'argv',['research-crawler','--home',str(tmp_path),'status'])
    cli.main()
    output=json.loads(capsys.readouterr().out)
    assert output['codex_model']['available'] is False and output['codex_model']['api_fallback'] is False
