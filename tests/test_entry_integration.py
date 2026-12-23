"""Cross-entry invariants: privacy before persistence, shared leases and evidence."""
import asyncio
import json
import os

import pytest
from fastapi.testclient import TestClient

from research_crawler.core.paths import AppPaths
from research_crawler.core.store import Store
from research_crawler.core.jobs import JobRunner
from research_crawler.service import create_app


def test_database_config_private_api_and_reject_credentials_before_job(tmp_path):
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    async def unused(context):
        raise AssertionError('Rejected input must never execute')
    runner.register('export.remote', unused)
    with TestClient(create_app(tmp_path, runner_override=runner), base_url="http://127.0.0.1") as client:
        headers = {'x-research-token': (tmp_path/'state/api-token').read_text()}
        secret = 'fixture-database-secret-never-in-history'
        config = {'name':'fixture', 'backend':'postgresql', 'dsn':f'postgresql://tester:{secret}@127.0.0.1/test'}
        assert client.post('/api/export-targets', json=config).status_code == 401
        saved = client.post('/api/export-targets', headers=headers, json=config)
        assert saved.status_code == 201, saved.text
        assert secret not in saved.text
        listing = client.get('/api/export-targets', headers=headers)
        assert secret not in listing.text and 'dsn' not in listing.text
        private_path = tmp_path/'state/export-targets/fixture.private'
        if os.name == 'nt':
            assert secret.encode() not in private_path.read_bytes()
        else:
            assert private_path.stat().st_mode & 0o077 == 0
        rejected = client.post('/api/jobs', headers=headers, json={'kind':'export.remote',
            'params':{'source_job_id':'source','target_name':'fixture','dsn':config['dsn']}})
        assert rejected.status_code == 422 and secret not in rejected.text
        assert store.jobs() == []
        assert client.delete('/api/export-targets/fixture', headers=headers).status_code == 200
        assert not (tmp_path/'state/export-targets/fixture.private').exists()


@pytest.mark.asyncio
async def test_platform_collection_and_discovery_share_cancellable_lease(tmp_path, monkeypatch):
    from research_crawler.adapters import platforms, platform_discovery
    paths = AppPaths.discover(tmp_path)
    paths.initialize()
    store = Store(paths.database)
    runner = JobRunner(store, paths)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def held(context):
        calls.append(context.job_id)
        entered.set()
        await release.wait()
        return {'status':'complete'}
    monkeypatch.setattr(platforms, 'collect', held)
    monkeypatch.setattr(platform_discovery, 'collect', held)
    platforms.register(runner)
    platform_discovery.register(runner)
    first = store.create_job('platform.collect', {'platform':'bili'})
    second = store.create_job('platform.discover', {'platform':'bili'})
    task1 = asyncio.create_task(runner.run(first['id']))
    await asyncio.wait_for(entered.wait(), 20)
    task2 = asyncio.create_task(runner.run(second['id']))
    async with asyncio.timeout(10):
        while (await asyncio.to_thread(store.job, second['id']))['status'] == 'pending':
            await asyncio.sleep(.01)
    assert calls == [first['id']]
    store.request_action(second['id'], 'cancel')
    assert (await asyncio.wait_for(task2, 3))['status'] == 'cancelled'
    release.set()
    assert (await task1)['status'] == 'complete'
    third = store.create_job('platform.discover', {'platform':'bili'})
    assert (await asyncio.wait_for(runner.run(third['id']), 3))['status'] == 'complete'
    assert calls == [first['id'], third['id']]
