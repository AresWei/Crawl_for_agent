"""Generation/review boundary fixtures, not real-model semantic acceptance."""
import json

import pytest

from research_crawler.intelligence.grounded_answer import GENERATION_CONTRACT, generate_grounded_answer
from research_crawler.intelligence.model_types import ModelCompletion


@pytest.mark.asyncio
@pytest.mark.parametrize("include_subject", [True, False])
async def test_attribution_requires_selected_body_support_not_page_metadata(include_subject):
    heading = "Atlas Plus lists these additions over the base edition:"
    feature = "The additions include resumable collection and multiple account profiles."
    evidence = [{"citation": 1, "title": "Official Atlas Plus release page",
                 "url": "https://example.test/atlas-plus", "excerpt": heading + "\n" + feature}]
    quotes = [heading, feature] if include_subject else [feature]
    claim = {"supports": [{"citation": 1, "quote": quote} for quote in quotes], "citations": [1],
             "text": "材料称Atlas Plus新增可恢复采集及多个账号配置。" if include_subject else "官方声明Atlas Plus新增可恢复采集及多个账号配置。"}
    draft = {"claims": [claim], "insufficient": True, "limits": "实际运行尚未验证。"}

    class Model:
        calls = 0

        async def complete(self, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                prompt = messages[0]["content"]
                assert "URL和title只帮助定位材料" in prompt
                assert "带主体的标题或前导句" in prompt
                assert "来源自称测试通过仍是测试自述" in prompt
                assert json.loads(messages[1]["content"])["sources"][0]["excerpt"] == evidence[0]["excerpt"]
                output = draft
            else:
                assert self.calls == 2
                packet = json.loads(messages[1]["content"])["claim_packets"][0]
                assert [s["quote"] for s in packet["positive_supports"]] == quotes
                assert all(set(s) == {"support_id", "citation", "quote"} for s in packet["positive_supports"])
                verdict = "supported" if include_subject else "unsupported"
                output = {"checks": [{"claim": 0, "verdict": verdict, "context_conflict": False,
                    "reason": "Fixture: selected subject exists." if include_subject else "Fixture: official attribution unsupported.",
                    "assertion_checks": [{"assertion": 0, "support_ids": list(range(len(quotes))),
                        "reason": "Fixture boundary verdict, not model inference.", "verdict": verdict}]}]}
            return ModelCompletion(json.dumps(output, ensure_ascii=False), "fixture", {}, 0.0, "stop")

    model = Model()
    result = await generate_grounded_answer(model, "What changed?", evidence)
    assert model.calls == 2
    assert result["answer_contract"] == GENERATION_CONTRACT
    assert result["status"] == "partial" and result["insufficient"] is True
    assert json.loads(result["draft_output"]) == draft
    if include_subject:
        assert result["answer"]
        for support in result["claims"][0]["supports"]:
            span = support["quote_range_in_excerpt"]
            assert evidence[0]["excerpt"][span["start"]:span["end"]] == support["quote"]
    else:
        assert result["answer"] is None and result["answer_status"] == "insufficient_evidence"
        assert result["rejected_claims"][0]["claim"]["text"] == claim["text"]
