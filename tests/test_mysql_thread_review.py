"""Independent lifecycle checks for the MySQL Selector thread; no DB acceptance."""
import asyncio
import threading

import pytest

from research_crawler.exports.remote_thread import SelectorSQLWriter


class Native:
    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.thread = threading.current_thread()
        self.started = threading.Event()
        self.disposed = threading.Event()
        self.rollback_finished = threading.Event()
        self.close_count = 0

    async def write_batch(self, *args, **kwargs):
        assert asyncio.get_running_loop() is self.loop
        assert threading.current_thread() is self.thread
        self.started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(.05)
            self.rollback_finished.set()

    async def close(self):
        assert asyncio.get_running_loop() is self.loop
        assert threading.current_thread() is self.thread
        self.close_count += 1
        await asyncio.sleep(.05)
        self.disposed.set()


async def opened():
    natives = []

    async def factory(_):
        natives.append(Native())
        return natives[-1]

    proxy = await SelectorSQLWriter.open(None, factory)
    return proxy, natives[0]


async def test_repeated_caller_cancellation_settles_native_rollback_before_return():
    main = asyncio.get_running_loop()
    proxy, native = await opened()
    task = asyncio.create_task(proxy.write_batch([], {}, "fixture"))
    try:
        assert await asyncio.to_thread(native.started.wait, 3)
        task.cancel()
        main.call_later(.01, task.cancel)
        with pytest.raises(asyncio.CancelledError):
            await task
        assert native.rollback_finished.is_set()
        assert native.loop is not main
        assert asyncio.get_running_loop() is main
    finally:
        await proxy.close()
    assert native.disposed.is_set() and not native.thread.is_alive()
    assert native.loop.is_closed()


async def test_cancel_on_native_open_success_boundary_disposes_returned_writer():
    main = asyncio.get_running_loop()
    natives, tasks = [], []

    async def factory(_):
        native = Native()
        natives.append(native)
        # Cancellation is queued on the caller before thread completion arrives.
        main.call_soon_threadsafe(tasks[0].cancel)
        return native

    tasks.append(asyncio.create_task(SelectorSQLWriter.open(None, factory)))
    with pytest.raises(asyncio.CancelledError):
        await tasks[0]
    assert len(natives) == 1
    native = natives[0]
    assert native.disposed.is_set() and native.close_count == 1
    assert not native.thread.is_alive() and native.loop.is_closed()


async def test_close_during_active_write_cancels_and_settles_thread_task():
    proxy, native = await opened()
    write = asyncio.create_task(proxy.write_batch([], {}, "fixture"))
    assert await asyncio.to_thread(native.started.wait, 3)
    await proxy.close()
    with pytest.raises(asyncio.CancelledError):
        await write
    assert native.rollback_finished.is_set() and native.disposed.is_set()
    assert not native.thread.is_alive() and native.loop.is_closed()
    with pytest.raises(RuntimeError, match="closing"):
        await proxy.write_batch([], {}, "after-close")


async def test_concurrent_close_with_cancelled_waiter_disposes_exactly_once():
    proxy, native = await opened()
    first = asyncio.create_task(proxy.close())
    second = asyncio.create_task(proxy.close())
    asyncio.get_running_loop().call_later(.01, first.cancel)
    with pytest.raises(asyncio.CancelledError):
        await first
    await second
    await proxy.close()
    assert native.close_count == 1 and native.disposed.is_set()
    assert not native.thread.is_alive() and native.loop.is_closed()


async def test_failed_native_open_preserves_exception_and_closes_owner_loop():
    owners = []

    async def factory(_):
        owners.append((threading.current_thread(), asyncio.get_running_loop()))
        raise ConnectionError("fixture connection failure")

    with pytest.raises(ConnectionError, match="fixture connection failure"):
        await SelectorSQLWriter.open(None, factory)
    assert len(owners) == 1
    thread, loop = owners[0]
    assert not thread.is_alive() and loop.is_closed()


async def test_cancel_before_owner_ready_never_opens_native_and_reclaims_thread(monkeypatch):
    from research_crawler.exports.remote_thread import _SelectorThread
    entered, release = threading.Event(), threading.Event()
    owners, opened_native = [], []
    original = _SelectorThread._main

    def delayed(self):
        owners.append(self)
        entered.set()
        if not release.wait(3):
            raise AssertionError("Test did not release thread initialization")
        original(self)

    async def factory(_):
        opened_native.append(True)
        return Native()

    monkeypatch.setattr(_SelectorThread, "_main", delayed)
    pending = asyncio.create_task(SelectorSQLWriter.open(None, factory))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        pending.cancel()
        asyncio.get_running_loop().call_later(.01, release.set)
        with pytest.raises(asyncio.CancelledError):
            await pending
    finally:
        release.set()
    assert not opened_native
    assert len(owners) == 1 and not owners[0].thread.is_alive()
    assert owners[0].ready.result().is_closed()
