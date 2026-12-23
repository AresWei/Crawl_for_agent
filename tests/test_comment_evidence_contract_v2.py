import json
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from comment_evidence_contract_v2 import model_messages
from comment_evidence_candidate import evidence_model_messages
from research_crawler.analysis.comments import LABELS,PROMPT_VERSION

def test_contract_is_model_visible_and_input_unchanged():
    text='这件作品的录音清晰。'
    old=evidence_model_messages(text,'')
    new=model_messages(text,'')
    assert new[1]==old[1]
    assert new[0]['content'].startswith(old[0]['content'])
    contract=json.loads(new[0]['content'].split('输出契约与完整词表：',1)[1])
    assert contract['label_vocabulary']=={name:list(LABELS[name]) for name in ('emotion','intent','stance')}
    assert set(contract['aspect_evidence_shape'])==set(LABELS['aspect'])-{'unknown'}
    assert PROMPT_VERSION=='comments-2026-11-06.2'
