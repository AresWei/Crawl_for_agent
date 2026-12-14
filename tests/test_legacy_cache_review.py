"""Independent failure-path review of original-format cache export."""
import pytest
from pathlib import Path

from research_crawler.web.legacy_cache import _write_export


def test_export_budget_failure_removes_temporary_database(tmp_path):
    directory = tmp_path / 'export'
    rows = [{'url': 'https://fixture.test/', 'payload': {'html': 'x' * 2000},
             'coverage': {'complete': True}}]
    # The provenance fits; writing the duplicated HTML crosses the total cap.
    with pytest.raises(ValueError, match='Export byte budget'):
        _write_export(directory, rows, 'review-job', 3000)
    assert not (directory / 'crawl4ai.db.partial').exists()
    assert not (directory / 'crawl4ai.db').exists()


def test_failed_reexport_preserves_previous_successful_output(tmp_path):
    directory = tmp_path / 'export'
    rows = [{'url': 'https://fixture.test/', 'payload': {'html': '<p>Original</p>'},
             'coverage': {'complete': True}}]
    receipt = _write_export(directory, rows, 'review-job', 50_000)
    before = {item['path']: Path(item['path']).read_bytes()
              for item in receipt['files']}
    rows[0]['payload']['html'] = 'x' * 2000
    with pytest.raises(ValueError, match='Export byte budget'):
        _write_export(directory, rows, 'review-job', 3000)
    assert not (directory / 'crawl4ai.db.partial').exists()
    assert all(Path(path).read_bytes() == data for path, data in before.items())
