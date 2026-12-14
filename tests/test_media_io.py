import asyncio
import threading

import pytest

from research_crawler.core.jobs import BudgetExceeded
from research_crawler.media import manager


class Response:
    def __init__(self, chunks):
        self.chunks = chunks

    async def aiter_raw(self):
        for chunk in self.chunks:
            yield chunk


@pytest.mark.asyncio
async def test_buffered_budget_stops_exactly_and_reconciles_file_replacement(tmp_path, monkeypatch):
    existing = tmp_path / 'existing.bin'
    existing.write_bytes(b'old')
    budget = manager.DiskBudget(tmp_path, 10003, 2)
    part = tmp_path / 'download.part'
    budget.allocate(part)
    original_resync = budget.resync
    monkeypatch.setattr(budget, 'resync', lambda: pytest.fail('directory scan in chunk loop'))
    with pytest.raises(BudgetExceeded):
        await manager._write_response(Response([b'x' * 1000] * 11), part, budget, 0)
    assert part.read_bytes() == b'x' * 10000
    assert budget.remaining() == 0
    monkeypatch.setattr(budget, 'resync', original_resync)
    part.replace(tmp_path / 'final.bin')
    existing.unlink()
    budget.resync()
    assert budget.remaining() == 3
    assert budget.files() == [tmp_path / 'final.bin']
    (tmp_path / 'final.bin').write_bytes(b'short')
    budget.allocate(tmp_path / 'derived.mp4')
    assert budget.remaining() == 9998


@pytest.mark.asyncio
async def test_cancel_waits_for_worker_and_fsync_without_blocking_loop(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original_write = manager._write_media_batch
    original_fsync = manager.os.fsync
    worker_ids, synced = [], []

    def slow_write(path, data, **kwargs):
        worker_ids.append(threading.get_ident())
        if data:
            entered.set()
            assert release.wait(3)
        return original_write(path, data, **kwargs)

    def fsync(fd):
        synced.append(threading.get_ident())
        original_fsync(fd)

    monkeypatch.setattr(manager, '_write_media_batch', slow_write)
    monkeypatch.setattr(manager.os, 'fsync', fsync)
    body = b'a' * manager.WRITE_BATCH_BYTES
    budget = manager.DiskBudget(tmp_path, len(body), 1)
    part = tmp_path / 'download.part'
    budget.allocate(part)
    task = asyncio.create_task(manager._write_response(Response([body]), part, budget, 0))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        await asyncio.sleep(.02)
        assert not task.done()  # Worker must finish before cancellation releases the job.
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert part.read_bytes() == body
    assert synced and all(value != threading.get_ident() for value in worker_ids + synced)
    assert budget.remaining() == 0
