"""Interrupt at the answer-to-delivery boundary and resume from persisted state."""
import pytest

from test_research_baseline import exercise_research_case
from test_research_baseline_v2 import CASES


@pytest.mark.asyncio
@pytest.mark.parametrize("change_identity", [False, True], ids=["replay-free", "identity-change"])
async def test_validated_answer_survives_interrupted_delivery(tmp_path, record_property, monkeypatch,
                                                              change_identity):
    case = next(row for row in CASES if row["id"] == "rollout_entitlement")
    await exercise_research_case(tmp_path, case, record_property, interrupt_at_delivery=monkeypatch,
                                 change_identity=change_identity)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault, change_identity", [
    ("interrupt", False), ("disconnect", False), ("invalid", False), ("interrupt", True),
])
async def test_review_recovery_reuses_only_current_generation(tmp_path, record_property, fault, change_identity):
    case = next(row for row in CASES if row["id"] == "rollout_entitlement")
    await exercise_research_case(tmp_path, case, record_property, review_fault=fault,
                                 change_identity=change_identity)
