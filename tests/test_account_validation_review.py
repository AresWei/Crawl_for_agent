"""Independent review of post-login validation's saved-session binding."""
from account_fixtures import save_collection_account, managed_login_params
from types import SimpleNamespace

import pytest

from test_sessions import runtime,cookie
from research_crawler.core.accounts import AccountStore
from research_crawler.adapters.accounts import LoginManager


@pytest.mark.asyncio
async def test_post_login_must_not_certify_a_concurrently_replaced_session(tmp_path,monkeypatch):
    paths,store,runner=runtime(tmp_path)
    manager=LoginManager()
    accounts=AccountStore(paths)
    original_save=AccountStore.save

    def save_then_replace(self,platform,account,state,**kwargs):
        saved=original_save(self,platform,account,state,**kwargs)
        # Another authorised login/CookieBridge import can replace the selected
        # account after this login's save but before its validation starts.
        if state['cookies'][0]['value']=='login-a':
            original_save(self,platform,account,{'cookies':[cookie('login-b')],'origins':[]})
        return saved

    async def open_fixture(context,**kwargs):
        async def navigate(*args,**kwargs):manager.confirm(context.job_id)
        async def state():return {'cookies':[cookie('login-a')],'origins':[]}
        return SimpleNamespace(page=SimpleNamespace(goto=navigate),context=SimpleNamespace(storage_state=state))

    async def probe(context,platform,account):
        pytest.fail('Replacement without a collection grant must never be probed')
        return {'state':'valid','reason_code':'remote_login_indicator','method':'source_remote_auth_probe'}

    monkeypatch.setattr(AccountStore,'save',save_then_replace)
    monkeypatch.setattr('research_crawler.adapters.accounts.open_browser',open_fixture)
    monkeypatch.setattr('research_crawler.platforms.session_validation.validate_session',probe)
    runner.register('account.login',manager.login)
    job=store.create_job('account.login',managed_login_params('bili'))
    result=await runner.run(job['id'])
    assert result['status']=='partial',result
    assert result['summary']['reason']=='collection_session_not_approved'
    # Replacement B has no collection grant and cannot inherit login A's approval.
    assert accounts.info('bili','collector')['collection_allowed'] is False
    assert accounts.info('bili','collector')['status']=='saved_unverified'
    assert accounts.state('bili','collector')['cookies'][0]['value']=='login-b'
