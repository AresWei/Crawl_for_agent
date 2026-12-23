import json
from pathlib import Path
import pytest
from test_web import runtime

@pytest.mark.browser
@pytest.mark.asyncio
async def test_captured_browser_source_survives_late_network_accounting_limit(tmp_path,monkeypatch):
    from research_crawler.core.browser_providers import NonCdpBudgetBridge
    from research_crawler.core.jobs import BudgetExceeded
    async def late_limit(self):
        self.budget.reason='network_byte_budget'
        raise BudgetExceeded('network_byte_budget')
    monkeypatch.setattr(NonCdpBudgetBridge,'settle',late_limit)
    _,store,runner=runtime(tmp_path)
    job=store.create_job('web.collect',{'raw_html':'<html><body><p>Captured original before accounting limit.</p></body></html>',
        'browser_type':'firefox','max_pages':1,'cache_mode':'enabled','max_seconds':30})
    result=await runner.run(job['id'])
    assert result['status']=='partial',result
    records=store.observations(job['id']);assert len(records)==1
    assert 'Captured original before accounting limit.' in records[0]['payload']['markdown']
    assert not records[0]['coverage']['complete']
    assert not store.checkpoint(job['id'],'web')['exhausted']
