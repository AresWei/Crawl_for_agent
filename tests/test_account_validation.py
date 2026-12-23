from account_fixtures import save_collection_account, managed_login_params
import asyncio
import json
import pytest

from test_sessions import runtime,cookie
from research_crawler.core.accounts import AccountStore
from research_crawler.adapters.accounts import check_session


@pytest.mark.asyncio
async def test_remote_result_and_indeterminate_preserve_selected_state_without_secrets(tmp_path):
    paths,store,runner=runtime(tmp_path);accounts=AccountStore(paths)
    save_collection_account(paths,'bili','collector',{'cookies':[cookie('private-session-value')],'origins':[]})
    outcome={'state':'valid','reason_code':'remote_login_indicator','method':'source_remote_auth_probe',
             'private_response':{'username':'must-not-be-recorded'}}
    async def probe(context,platform,account):return outcome
    runner.register('fixture.check',lambda ctx:check_session(ctx,validator=probe))
    for state,status in [('valid','complete'),('indeterminate','partial'),('auth_required','auth_required')]:
        outcome['state']=state
        job=store.create_job('fixture.check',{'platform':'bili','account':'collector'})
        result=await runner.run(job['id'])
        assert result['status']==status,result
        info=accounts.info('bili','collector')
        assert info['validation']['state']==state
        assert accounts.state('bili','collector')['cookies'][0]['value']=='private-session-value'
        for value in [info,result,store.checkpoint(job['id'],'account_validation')]:
            serialized=json.dumps(value)
            assert 'private-session-value' not in serialized and 'must-not-be-recorded' not in serialized
    accounts.save('bili','collector',{'cookies':[cookie('new-session')],'origins':[]})
    assert accounts.info('bili','collector')['status']=='saved_unverified'
    assert 'validation' not in accounts.info('bili','collector')


@pytest.mark.asyncio
@pytest.mark.parametrize('mutation',['revoke','replace'])
async def test_late_validation_cannot_certify_revoked_or_replaced_credentials(tmp_path,mutation):
    paths,store,runner=runtime(tmp_path);accounts=AccountStore(paths)
    save_collection_account(paths,'bili','collector',{'cookies':[cookie('before')],'origins':[]})
    started=asyncio.Event();release=asyncio.Event()
    async def probe(context,platform,account):
        started.set();await release.wait()
        return {'state':'valid','reason_code':'remote_login_indicator','method':'source_remote_auth_probe'}
    runner.register('fixture.check',lambda ctx:check_session(ctx,validator=probe))
    job=store.create_job('fixture.check',{'platform':'bili','account':'collector'})
    task=asyncio.create_task(runner.run(job['id']))
    try:
        await asyncio.wait_for(started.wait(),5)
        if mutation=='revoke':accounts.revoke('bili','collector')
        else:accounts.save('bili','collector',{'cookies':[cookie('replacement')],'origins':[]})
        release.set();result=await asyncio.wait_for(task,5)
    finally:
        if not task.done():task.cancel()
        await asyncio.gather(task,return_exceptions=True)
    assert result['status']=='partial' and result['summary']['reason']=='session_changed_during_check'
    assert accounts.info('bili','collector')['status']==('revoked' if mutation=='revoke' else 'saved_unverified')
    assert 'validation' not in accounts.info('bili','collector')


@pytest.mark.asyncio
async def test_empty_saved_account_requires_login_without_probe(tmp_path):
    paths,store,runner=runtime(tmp_path);accounts=AccountStore(paths);accounts.create('bili','collector')
    async def forbidden(*args):raise AssertionError('No network when saved state is missing')
    runner.register('fixture.check',lambda ctx:check_session(ctx,validator=forbidden))
    result=await runner.run(store.create_job('fixture.check',{'platform':'bili','account':'collector'})['id'])
    assert result['status']=='partial' and result['summary']['reason']=='collection_session_not_approved',result
    assert 'validation' not in accounts.info('bili','collector')


@pytest.mark.asyncio
async def test_normal_login_saves_then_validates_only_after_user_confirmation(tmp_path,monkeypatch):
    from types import SimpleNamespace
    import research_crawler.adapters.accounts as module
    import research_crawler.platforms.session_validation as probes
    paths,store,runner=runtime(tmp_path);opened=asyncio.Event();seen=[]
    async def goto(url,**kwargs):opened.set()
    async def storage_state():return {'cookies':[cookie('confirmed-only')],'origins':[]}
    async def open_browser(*args,**kwargs):
        assert kwargs['headless'] is False
        return SimpleNamespace(page=SimpleNamespace(goto=goto),context=SimpleNamespace(storage_state=storage_state))
    async def validate(context,platform,account):
        assert AccountStore(paths).state(platform,account)['cookies'][0]['value']=='confirmed-only'
        seen.append((platform,account))
        return {'state':'valid','reason_code':'remote_login_indicator','method':'source_remote_auth_probe'}
    monkeypatch.setattr(module,'open_browser',open_browser);monkeypatch.setattr(probes,'validate_session',validate)
    module.register(runner)
    job=store.create_job('account.login',managed_login_params('bili'))
    task=asyncio.create_task(runner.run(job['id']))
    try:
        await asyncio.wait_for(opened.wait(),5)
        assert seen==[] and AccountStore(paths).info('bili','collector')['status']=='not_logged_in'
        runner.login_manager.confirm(job['id'])
        result=await asyncio.wait_for(task,5)
    finally:
        if not task.done():task.cancel()
        await asyncio.gather(task,return_exceptions=True)
    assert result['status']=='complete' and seen==[('bili','collector')]
    assert AccountStore(paths).info('bili','collector')['status']=='verified'
    assert job['id'] not in runner.login_manager.waiting


@pytest.mark.asyncio
async def test_collection_reauthentication_updates_previously_verified_account(tmp_path,monkeypatch):
    import research_crawler.adapters.platforms as module
    from research_crawler.core.jobs import NeedsLogin
    paths,store,runner=runtime(tmp_path);accounts=AccountStore(paths)
    save_collection_account(paths,'bili','collector',{'cookies':[cookie('previously-valid')],'origins':[]})
    accounts.record_validation('bili','collector',{'state':'valid','reason_code':'remote_login_indicator'},
        expected_revision=accounts.validation_revision('bili','collector'))
    async def rejected(context):raise NeedsLogin('bili','collector')
    monkeypatch.setattr(module,'collect',rejected);module.register(runner)
    job=store.create_job('platform.collect',{'platform':'bili','account':'collector'})
    result=await runner.run(job['id'])
    assert result['status']=='auth_required'
    assert accounts.info('bili','collector')['status']=='auth_required'
    assert accounts.info('bili','collector')['validation']['method']=='collection_response'
