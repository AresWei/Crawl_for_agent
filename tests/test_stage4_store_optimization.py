"""SQLite page receipts belong to their transaction, even at commit boundaries."""
from contextlib import contextmanager
import hashlib
import sqlite3

import pytest

from research_crawler.core.records import Record, canonical_json
from research_crawler.core.store import Store


@pytest.fixture
def active(tmp_path):
    store = Store(tmp_path / "jobs.db")
    job = store.create_job("fixture", {})["id"]
    store.transition(job, "running")
    return store, job


def test_receipt_is_not_the_next_writers_revision(active, monkeypatch):
    store, job = active
    other = Store(store.path)
    connect = store.connection
    later = []

    @contextmanager
    def commit_then_advance():
        with connect() as db:
            yield db
        # Simulate a second writer acquiring the lock as soon as COMMIT returns.
        if not later:
            later.append(other.commit_page(job, "s", [], expected_revision=1,
                                           next_cursor=None, exhausted=True, metadata={"v": 2}))

    monkeypatch.setattr(store, "connection", commit_then_advance)
    own = store.commit_page(job, "s", [], next_cursor=("a", 2), exhausted=False,
                            metadata={"v": 1, "tags": ("a", "b")})
    assert own["revision"] == 1 and own["cursor"] == ["a", 2] and own["exhausted"] is False
    assert own["metadata"] == {"v": 1, "tags": ["a", "b"]}
    assert later[0]["revision"] == 2 and later[0] == other.checkpoint(job, "s")


def test_version_matches_payload_serialized_before_write_lock(active, monkeypatch):
    store, job = active
    item = Record("fixture", "page", "source", "", {"nested": {"text": "initial"}},
                  source_date="2026-12-12", source_date_field="published")
    original_version = item.content_hash
    connect = store.connection

    @contextmanager
    def change_after_preparation():
        # Record is frozen, but its nested dicts can still be edited by the caller.
        item.payload["nested"]["text"] = "later"
        with connect() as db:
            yield db

    monkeypatch.setattr(store, "connection", change_after_preparation)
    store.commit_page(job, "s", [item], next_cursor="next", exhausted=False)
    first, = store.observations(job)
    assert first["payload"] == {"nested": {"text": "initial"}}
    assert first["content_hash"] == original_version
    store.commit_page(job, "s", [item], next_cursor=None, expected_revision=1, exhausted=True)
    assert {r["content_hash"] for r in store.observations(job)} == {original_version, item.content_hash}


def test_deferred_commit_failure_does_not_return_or_publish_receipt(active):
    store, job = active
    prior = store.commit_page(job, "s", [], next_cursor="prior", exhausted=False)
    events = store.events(job)
    with store.connection() as db:
        # Fail at COMMIT, after the page, checkpoint and event have all been written.
        db.executescript("""
            CREATE TABLE fixture_guard (
                ref TEXT REFERENCES jobs(id) DEFERRABLE INITIALLY DEFERRED
            );
            CREATE TRIGGER reject_page AFTER INSERT ON events
            WHEN NEW.type='page_committed' BEGIN
                INSERT INTO fixture_guard VALUES ('missing-job');
            END;
        """)
    with pytest.raises(sqlite3.IntegrityError):
        store.commit_page(job, "s", [Record("fixture", "page", "source", "", {"v": 1})],
                          next_cursor=None, exhausted=True, expected_revision=1)
    assert store.checkpoint(job, "s") == prior
    assert store.events(job) == events
    assert store.observations(job) == []


@pytest.mark.parametrize("date,field", [(None, None), ("2026-12-12T23:18:06+08:00", "published_\U0001f4c5")])
def test_payload_version_matches_historical_canonical_bytes(active, date, field):
    store, job = active
    payload = {"z": "\U0001f9ed\n\u6c49\u5b57", "a": [{"source_date": 'a,"b"\\c'}, 1.5, None, True]}
    record = Record("fixture", "page", "one", "", payload, source_date=date, source_date_field=field)
    prior_bytes = canonical_json({"payload": payload, "source_date": date, "source_date_field": field})
    expected = hashlib.sha256(prior_bytes.encode("utf-8")).hexdigest()
    assert record.content_hash == expected
    store.commit_page(job, "s", [record], next_cursor=None, exhausted=True)
    saved, = store.observations(job)
    assert saved["payload"] == payload and saved["content_hash"] == expected
