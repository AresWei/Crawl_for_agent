from account_fixtures import save_collection_account, managed_login_params
from fastapi.testclient import TestClient
import pytest

from research_crawler.core.accounts import AccountStore, ProxyStore
from research_crawler.core.collection_identity import CollectionIdentityDenied
from research_crawler.core.jobs import JobRunner
from research_crawler.core.paths import AppPaths
from research_crawler.core.store import Store
from research_crawler.service import create_app


def test_pool_api_persists_pairs_masks_secrets_and_rejects_stale_edits(tmp_path):
    paths=AppPaths(tmp_path);paths.initialize()
    store=Store(paths.database);accounts=AccountStore(paths)
    accounts.create('xhs','sample')
    save_collection_account(paths,'xhs','sample',{'cookies':[{'name':'session','value':'fixture-secret',
        'domain':'.xiaohongshu.com','path':'/','expires':-1,'httpOnly':True,'secure':True,'sameSite':'Lax'}],'origins':[]})
    accounts.create('xhs','notready')
    ProxyStore(paths).save('route','http://fixture:private@127.0.0.1:9')
    with TestClient(create_app(tmp_path,runner_override=JobRunner(store,paths)), base_url="http://127.0.0.1") as client:
        headers={'X-Research-Token':(tmp_path/'state/api-token').read_text()}
        client.headers.update(headers)
        body={'platform':'xhs','members':[{'account':'sample','proxy_id':'route'}]}
        result=client.put('/api/account-pools/research',json=body)
        assert result.status_code==200
        value=result.json();body['expected_revision']=value['revision']
        assert value['members'][0]['state']=='enabled'
        assert all(secret not in result.text for secret in ('fixture-secret','private@','http://'))
        changed=client.patch('/api/account-pools/research/members/sample',json={
            'state':'paused','expected_revision':value['revision']})
        assert changed.status_code==200 and changed.json()['members'][0]['state']=='paused'
        assert client.put('/api/account-pools/research',json=body).status_code==409
        assert client.get('/api/account-pools').json()['pools'][0]['name']=='research'
        bad=client.put('/api/account-pools/bad-route',json={'platform':'xhs','members':[{'account':'sample','proxy_id':'unregistered'}]})
        assert bad.status_code==422
        # Known API mapping gap: the application denial currently propagates
        # instead of becoming an HTTP 422. Preserve refusal and atomicity here.
        with pytest.raises(CollectionIdentityDenied) as denied:
            client.put('/api/account-pools/unready',json={'platform':'xhs','members':[{'account':'notready','proxy_id':'route'}]})
        assert denied.value.reason=='collection_session_not_approved'
        assert [pool['name'] for pool in client.get('/api/account-pools').json()['pools']]==['research']
        assert client.get('/api/account-pools',headers={'X-Research-Token':'invalid'}).status_code==401
