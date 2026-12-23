import copy,json
import pytest
from research_crawler.web.configs import (BrowserConfig,CrawlerRunConfig,HTTPCrawlerConfig,LinkPreviewConfig,
    MatchMode,Provenance,UntrustedConfigError,UnsupportedConfigError,normalize_params,select_url_config,from_serializable_dict)

def test_clone_roundtrip_nested_config_isolation():
    original=CrawlerRunConfig(excluded_tags=['nav'],link_preview_config=LinkPreviewConfig(max_links=3),cache_mode='enabled')
    clone=original.clone(excluded_tags=['footer'])
    loaded=CrawlerRunConfig.load(json.loads(json.dumps(clone.dump())))
    assert original.excluded_tags==['nav'] and loaded.excluded_tags==['footer']
    assert loaded.link_preview_config.max_links==3
    changed=loaded.to_dict();changed['excluded_tags'].append('aside')
    assert loaded.excluded_tags==['footer'] and copy.deepcopy(loaded).dump()==loaded.dump()

def test_closed_constructor_registry_and_unknown_fields():
    for value in [{'type':'os.system','params':{'command':'ignored'}},{'type':'BrowserConfig','params':{},'module':'os'}]:
        with pytest.raises(UntrustedConfigError):from_serializable_dict(value)
    with pytest.raises(ValueError,match='Unknown'):BrowserConfig(browser_typo='firefox')
    with pytest.raises(ValueError,match='mismatch'):BrowserConfig.load(CrawlerRunConfig().dump())

def test_callable_matchers_require_explicit_python_trust_and_cannot_serialize():
    matcher=lambda url:url.endswith('/article')
    with pytest.raises(UntrustedConfigError):CrawlerRunConfig(url_matcher=matcher)
    trusted=CrawlerRunConfig(provenance=Provenance.TRUSTED,url_matcher=matcher)
    assert trusted.is_match('https://example.com/article')
    with pytest.raises(UntrustedConfigError):trusted.dump()

def test_matching_first_match_and_and_mode_no_match():
    first=CrawlerRunConfig(url_matcher=['https://example.com/*','*/article'],match_mode=MatchMode.AND,css_selector='article')
    fallback=CrawlerRunConfig(css_selector='body')
    assert select_url_config([first,fallback],'https://example.com/article').css_selector=='article'
    assert select_url_config([first,fallback],'https://other.com/article').css_selector=='body'
    assert not CrawlerRunConfig(url_matcher=[]).is_match('https://example.com/')
    with pytest.raises(ValueError,match='No run'):select_url_config([first],'https://other.com/')

def test_normalization_maps_existing_runtime_units_context_and_http():
    params={'urls':['https://example.com/'],'browser_config':BrowserConfig(browser_type='firefox',viewport_width=900,viewport_height=700,java_script_enabled=True).dump(),
        'run_config':CrawlerRunConfig(page_timeout=12000,scroll_delay=.15,delay_before_return_html=.2,excluded_selector='.ad',cache_mode='read_only',locale='zh-CN',capture_mhtml=True).dump()}
    normalized=normalize_params(params)
    assert normalized['viewport']=={'width':900,'height':700}
    assert normalized['browser_options']=={'java_script_enabled':True,'locale':'zh-CN'}
    assert normalized['timeout_seconds']==12 and normalized['settle_ms']==200 and normalized['scroll_delay_ms']==150
    assert normalized['excluded_selectors']=='.ad' and normalized['mhtml'] is True
    assert 'browser_config' in params and 'browser_config' not in normalized
    assert normalize_params({'http_config':{'method':'POST','json':{'x':1},'verify_ssl':True}})=={'http_method':'POST','http_json':{'x':1},'verify_ssl':True,'render':'http'}

def test_unsupported_source_options_preserved_but_rejected_before_execution():
    config=BrowserConfig(enable_stealth=True,user_data_dir='F:/external')
    assert BrowserConfig.load(config.dump()).to_dict()==config.to_dict()
    with pytest.raises(UnsupportedConfigError,match='enable_stealth'):normalize_params({'browser_config':config})
    assert normalize_params({'http_config':{'verify_ssl':False,'data':{'a':'b'}}}) == {'verify_ssl':False,'http_form':{'a':'b'},'render':'http'}

def test_conflicts_type_errors_and_nonfinite_values_are_not_silently_clamped():
    with pytest.raises(ValueError,match='Conflicting'):normalize_params({'headless':False,'browser_config':{'headless':True}})
    with pytest.raises(ValueError,match='boolean'):BrowserConfig(headless='false')
    with pytest.raises(ValueError,match='Non-finite'):CrawlerRunConfig(page_timeout=float('nan'))
    with pytest.raises(ValueError,match='bounds'):normalize_params({'run_config':{'page_timeout':-1}})
    with pytest.raises(ValueError,match='does not match'):normalize_params({'urls':['https://other.com/'],'run_config':{'url_matcher':'https://example.com/*'}})

def test_empty_nested_configs_and_plain_parameters_preserve_product_defaults():
    original={'urls':['https://example.com/'],'max_pages':4,'headless':False}
    assert normalize_params(original)==original
    assert normalize_params({**original,'browser_config':{},'run_config':{}})==original

def test_plain_business_type_and_upstream_dict_envelope_remain_data():
    config=HTTPCrawlerConfig(json={'type':'article','title':'Original'})
    restored=HTTPCrawlerConfig.load(config.dump())
    assert restored.to_dict()['json']=={'type':'article','title':'Original'}
    assert normalize_params({'http_config':config.dump()})['http_json']['type']=='article'
    with pytest.raises(UntrustedConfigError,match='Wrapped'):
        from_serializable_dict({'type':'dict','value':{'type':'BrowserConfig','params':{'headless':True}}})
