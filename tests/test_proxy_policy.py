import json
import pytest

from research_crawler.core.proxy_policy import ProxyPolicy


def policy(strategy='round_robin',snapshot=None,clock=lambda:100,**params):
    config={'names':['first','second','third'],'strategy':strategy}
    if strategy=='sticky':config['sticky_ttl_seconds']=10
    return ProxyPolicy({'proxy_policy':config,**params},snapshot,available_names=config['names'],clock=clock)


def test_round_robin_is_once_per_source_and_exact_after_json_resume():
    selected=policy()
    assert [selected.select('https://example.test/'+str(i)) for i in range(4)]==['first','second','third','first']
    assert selected.select('https://example.test/1')=='second'
    restored=policy(snapshot=json.loads(json.dumps(selected.dump())))
    assert restored.select('https://example.test/1')=='second'
    assert restored.select('https://example.test/4')=='second'
    assert selected.dump()['next_index']==1
    assert 'https://' not in json.dumps(restored.dump())


def test_sticky_expiry_changes_new_sources_but_not_active_page_retry():
    now=[100.0];selected=policy('sticky',clock=lambda:now[0])
    assert selected.select('https://one.test/a')=='first'
    assert selected.select('https://one.test/b')=='first'
    assert selected.select('https://two.test/a')=='second'
    now[0]=110
    restored=policy('sticky',snapshot=selected.dump(),clock=lambda:now[0])
    assert restored.select('https://one.test/a')=='first'
    assert restored.select('https://one.test/c')=='third'
    assert restored.select('https://two.test/b')=='first'
    assert restored.evidence()['response_triggered_rotation'] is False


@pytest.mark.parametrize('identity',[{'account':'selected'},{'session_id':'workflow'},{'browser_profile':'owned'}])
def test_accounts_sessions_and_profiles_do_not_rotate_mid_workflow(identity):
    now=[100];selected=policy('sticky',clock=lambda:now[0],**identity)
    assert selected.select('https://one.test/a')=='first'
    now[0]=1000
    assert selected.select('https://two.test/new')=='first'
    restored=policy('sticky',snapshot=selected.dump(),clock=lambda:now[0],**identity)
    assert restored.select('https://three.test/new')=='first'


def test_account_isolation_and_source_identity_cannot_change():
    selected=policy()
    assert selected.select('https://one.test/a',account='alice')=='first'
    assert selected.select('https://one.test/b',account='bob')=='second'
    assert selected.select('https://two.test/a',account='alice')=='first'
    with pytest.raises(ValueError,match='another identity'):
        selected.select('https://one.test/a',account='bob')
    serialized=json.dumps(selected.dump())
    assert 'alice' not in serialized and 'bob' not in serialized


def test_release_completed_source_allows_new_logical_attempt_without_rewinding_cycle():
    selected=policy()
    assert selected.select('https://one.test/a')=='first'
    selected.release_source('https://one.test/a')
    assert selected.select('https://one.test/a')=='second'
    copy=selected.dump();copy['next_index']=0
    assert selected.dump()['next_index']==2


@pytest.mark.parametrize('config',[
    {'names':[]},{'names':['first','first']},{'names':['http://user:password@host:80']},
    {'names':['missing']},{'names':['first'],'strategy':'random'},
    {'names':['first'],'strategy':'round_robin','sticky_ttl_seconds':2},
    {'names':['first'],'strategy':'sticky','sticky_ttl_seconds':float('nan')},
    {'names':['first'],'username':'unexpected-secret'},
])
def test_invalid_or_credential_bearing_configuration_rejects(config):
    with pytest.raises(ValueError):ProxyPolicy({'proxy_policy':config},available_names=['first'])


def test_conflicting_fixed_proxy_external_browser_and_changed_pool_reject():
    for parameter in [{'proxy_id':'first'},{'cdp_url':'http://127.0.0.1:9222'}]:
        with pytest.raises(ValueError):policy(**parameter)
    selected=policy();selected.select('https://one.test/a');saved=selected.dump()
    with pytest.raises(ValueError,match='selected policy'):
        ProxyPolicy({'proxy_policy':{'names':['third','second','first']}},saved,available_names=['first','second','third'])
    saved['sources'][next(iter(saved['sources']))]['proxy_id']='unregistered'
    with pytest.raises(ValueError,match='selection'):policy(snapshot=saved)


def test_null_ttl_and_exact_origin_scope():
    selected=ProxyPolicy({'proxy_policy':{'names':['one','two'],'strategy':'sticky'}},available_names=['one','two'],clock=lambda:100)
    assert selected.select('https://example.test/a')=='one'
    assert selected.select('http://example.test/a')=='two'
    assert selected.select('https://example.test:443/b')=='one'
    assert selected.cleanup_expired()==0
