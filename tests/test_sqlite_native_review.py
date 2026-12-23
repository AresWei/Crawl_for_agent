"""Independent review regressions for job-owned native SQLite publication/resume."""
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from test_sqlite_native import environment, make_job
from research_crawler.exports import sqlite_native
from research_crawler.exports.remote_sql import SQLWriter


@pytest.mark.asyncio
async def test_native_rejects_foreign_final_file_without_replacing_it(tmp_path):
    paths, store, runner, source = environment(tmp_path)
    job = make_job(store, source)
    folder = paths.run(job)
    folder.mkdir(parents=True)
    final = folder / sqlite_native.FILENAME
    with closing(sqlite3.connect(final)) as db:
        db.execute('CREATE TABLE unrelated(value TEXT)')
        db.execute("INSERT INTO unrelated VALUES ('must survive')")
        db.commit()
    before = final.read_bytes()
    result = await runner.run(job)
    assert final.read_bytes() == before, 'Export replaced an existing unowned final SQLite database'
    assert result['status'] == 'partial'


@pytest.mark.asyncio
async def test_native_rejects_altered_partial_observation_envelope(tmp_path, monkeypatch):
    paths, store, runner, source = environment(tmp_path)
    job = make_job(store, source)
    original = SQLWriter.write_batch
    monkeypatch.setattr(sqlite_native, 'BATCH_SIZE', 3)

    async def pause(self, batch, manifest, export_job_id, **kwargs):
        result = await original(self, batch, manifest, export_job_id, **kwargs)
        if batch:
            store.request_action(job, 'pause')
        return result

    monkeypatch.setattr(SQLWriter, 'write_batch', pause)
    assert (await runner.run(job))['status'] == 'paused'
    partial = paths.run(job) / (sqlite_native.FILENAME + '.partial')
    with closing(sqlite3.connect(partial)) as db:
        row_id, value = db.execute('SELECT observation_id,envelope_json FROM rc_export_observations LIMIT 1').fetchone()
        envelope = json.loads(value)
        envelope['payload']['extra_evidence'] = 'silently changed after pause'
        db.execute('UPDATE rc_export_observations SET envelope_json=? WHERE observation_id=?', (json.dumps(envelope), row_id))
        db.commit()
    before = partial.read_bytes()
    monkeypatch.setattr(SQLWriter, 'write_batch', original)
    store.transition(job, 'pending')
    result = await runner.run(job)
    assert result['status'] == 'partial', 'Tampered partial data was published as a complete frozen snapshot'
    assert partial.read_bytes() == before
    assert not (paths.run(job) / sqlite_native.FILENAME).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure_point', ['rename', 'artifact_after_rename'])
async def test_native_recovers_publication_failure_without_rewriting_published_file(tmp_path, monkeypatch, failure_point):
    paths, store, runner, source = environment(tmp_path)
    job = make_job(store, source)
    final = paths.run(job) / sqlite_native.FILENAME
    partial = final.with_name(final.name + '.partial')
    original_replace, original_artifact = Path.replace, sqlite_native.artifact

    def fail_replace(self, target):
        if self == partial:
            raise PermissionError('fixture rename failure')
        return original_replace(self, target)

    def fail_artifact(path, content_type):
        if path == final:
            raise OSError('fixture lost acknowledgement after rename')
        return original_artifact(path, content_type)

    if failure_point == 'rename':
        monkeypatch.setattr(Path, 'replace', fail_replace)
    else:
        monkeypatch.setattr(sqlite_native, 'artifact', fail_artifact)
    result = await runner.run(job)
    assert result['status'] == 'partial'
    survivor = partial if failure_point == 'rename' else final
    assert survivor.exists()
    before = survivor.read_bytes()
    monkeypatch.setattr(Path, 'replace', original_replace)
    monkeypatch.setattr(sqlite_native, 'artifact', original_artifact)
    store.transition(job, 'pending')
    assert (await runner.run(job))['status'] == 'complete'
    assert not partial.exists()
    assert final.read_bytes() == before
