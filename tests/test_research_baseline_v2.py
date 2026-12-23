"""Frozen synthetic benchmark; holdouts are never passed as extra model context."""
from collections import Counter
import json
from pathlib import Path

import pytest

from test_research_baseline import exercise_research_case

CASES = json.loads((Path(__file__).parent / "fixtures" / "research_baseline_v2.json").read_text(encoding="utf-8"))


def test_benchmark_manifest_has_distinct_cases_and_holdouts():
    assert len({row["id"] for row in CASES}) == len(CASES) == 24
    assert Counter(row["category"] for row in CASES) == {
        "conflict": 4, "long_document": 4, "numeric_time": 4,
        "gap": 4, "source_versions": 4, "resume": 4,
    }
    assert Counter(row["partition"] for row in CASES) == {"development": 16, "holdout": 8}
    assert len({row["category"] for row in CASES if row["partition"] == "holdout"}) == 6
    for row in CASES:
        assert row["expected_sources"] == [claim["source"] for claim in row["claims"]]
        assert set(row["expected_sources"]) <= {source["id"] for source in row["sources"] if not source.get("unavailable")}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES, ids=[row["id"] for row in CASES])
async def test_research_baseline_v2(tmp_path, case, record_property):
    await exercise_research_case(tmp_path, case, record_property)
