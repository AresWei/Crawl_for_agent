import sqlite3

import pytest

from research_crawler.core.records import Record
from research_crawler.core.store import StateConflict, Store


def active(store):
    job = store.create_job("test", {"limit": 3})
    store.transition(job["id"], "running")
    return job["id"]


def test_atomic_page_rollback_keeps_previous_cursor_and_records(tmp_path):
    store = Store(tmp_path / "test.db")
    job = active(store)
    first = Record("fixture", "post", "1", "https://example.org/1", {"text": "one"})
    store.commit_page(job, "posts", [first], next_cursor="p2", exhausted=False)
    # Real SQLite write failure between data insertion and checkpoint update, not a mocked Store.
    with store.connection() as db:
        db.executescript("""CREATE TRIGGER simulate_disk_write_failure BEFORE INSERT ON record_versions
            WHEN NEW.payload_json LIKE '%FAIL%' BEGIN SELECT RAISE(ABORT,'simulated write failure'); END;""")
    second = Record("fixture", "post", "2", "https://example.org/2", {"text": "two"})
    third = Record("fixture", "post", "3", "https://example.org/3", {"text": "FAIL"})
    with pytest.raises(sqlite3.IntegrityError):
        store.commit_page(job, "posts", [second, third], next_cursor="p3", exhausted=False, expected_revision=1)
    assert store.checkpoint(job, "posts")["cursor"] == "p2"
    assert [r["native_id"] for r in store.observations(job)] == ["1"]
    assert store.counts(job) == {"records": 1, "versions": 1}


def test_repeated_pages_are_idempotent_but_metric_changes_and_history_survive(tmp_path):
    store = Store(tmp_path / "test.db")
    job = active(store)
    original = Record("xhs", "post", "same", "https://example.org/p", {"likes": 4, "saves": None})
    store.commit_page(job, "posts", [original], next_cursor=1, exhausted=False)
    store.commit_page(job, "posts", [original], next_cursor=2, exhausted=False, expected_revision=1)
    changed = Record("xhs", "post", "same", "https://example.org/p", {"likes": 5, "saves": None})
    store.commit_page(job, "posts", [changed], next_cursor=None, exhausted=True, expected_revision=2)
    assert store.counts(job) == {"records": 1, "versions": 2}
    assert sorted(r["payload"]["likes"] for r in store.observations(job)) == [4, 5]
    assert all(r["payload"]["saves"] is None for r in store.observations(job))
    later = active(store)
    store.commit_page(later, "posts", [changed], next_cursor=None, exhausted=True)
    assert store.counts(later) == {"records": 1, "versions": 1}
    assert store.counts(job)["versions"] == 2


def test_stale_writer_cannot_advance_cursor_or_add_data(tmp_path):
    store = Store(tmp_path / "test.db")
    job = active(store)
    store.commit_page(job, "posts", [], next_cursor=1, exhausted=False)
    with pytest.raises(StateConflict):
        store.commit_page(job, "posts", [Record("a", "post", "2", "", {})], next_cursor=9, exhausted=True)
    assert store.checkpoint(job, "posts")["cursor"] == 1
    assert store.counts(job)["records"] == 0


def test_partial_auth_resume_and_terminal_states(tmp_path):
    store = Store(tmp_path / "test.db")
    job = active(store)
    store.transition(job, "auth_required")
    store.transition(job, "pending")
    store.transition(job, "running")
    store.transition(job, "partial", summary={"truncated": True})
    assert store.job(job)["summary"]["truncated"] is True
    store.transition(job, "pending")
    store.transition(job, "running")
    store.transition(job, "complete")
    with pytest.raises(StateConflict):
        store.transition(job, "pending")


def test_source_date_is_not_silently_filled_with_fetch_time():
    record = Record("web", "page", "url", "https://example.org", {})
    assert record.source_date is None
    with pytest.raises(ValueError):
        Record("web", "page", "url", "", {}, source_date="2026-01-01")
