"""Selector ownership fixtures; real MySQL/TLS acceptance is a separate run."""
import asyncio
import os
import threading

import pytest

from research_crawler.exports.remote import RemoteSettings
from research_crawler.exports.remote_thread import SelectorSQLWriter


SETTINGS = RemoteSettings("mysql", "mysql+asyncmy://fixture:private@127.0.0.1/test")


class FixtureWriter:
    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.thread = threading.get_ident()
        self.closed = False

    async def write_batch(self, batch, manifest, export_job_id, *, complete=False):
        assert asyncio.get_running_loop() is self.loop
        assert threading.get_ident() == self.thread
        return {"projected": len(batch), "envelope_only": 0}

    async def close(self):
        assert asyncio.get_running_loop() is self.loop
        self.closed = True


@pytest.mark.asyncio
async def test_selector_writer_keeps_main_loop_and_owns_all_driver_operations():
    main = asyncio.get_running_loop()
    native = []
    async def opening(_):
        assert isinstance(asyncio.get_running_loop(), asyncio.SelectorEventLoop)
        native.append(FixtureWriter())
        return native[-1]
    writer = await SelectorSQLWriter.open(SETTINGS, opening)
    owner = writer.owner
    assert await writer.write_batch([{}], {}, "job") == {"projected": 1, "envelope_only": 0}
    assert asyncio.get_running_loop() is main
    assert native[0].thread != threading.get_ident()
    await writer.close()
    await writer.close()  # Repeated cleanup remains safe.
    assert native[0].closed and native[0].loop.is_closed()
    assert not owner.thread.is_alive()


@pytest.mark.asyncio
async def test_outer_batch_cancel_waits_for_native_finally_before_closing():
    entered, settled = threading.Event(), threading.Event()
    class WaitingWriter(FixtureWriter):
        async def write_batch(self, *args, **kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(.03)
                settled.set()
    async def opening(_):
        return WaitingWriter()
    writer = await SelectorSQLWriter.open(SETTINGS, opening)
    pending = asyncio.create_task(writer.write_batch([], {}, "job"))
    assert await asyncio.to_thread(entered.wait, 3)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert settled.is_set()
    await writer.close()
    assert not writer.owner.thread.is_alive()


@pytest.mark.asyncio
@pytest.mark.parametrize("finish_at_cancel", [False, True])
async def test_open_cancel_closes_including_completion_boundary(finish_at_cancel):
    entered, settled = threading.Event(), threading.Event()
    native = []
    thread_objects = []
    async def opening(_):
        thread_objects.append(threading.current_thread())
        native.append(FixtureWriter())
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if finish_at_cancel:
                # Simulate a driver completing successfully while cancellation
                # arrives; the proxy must retain and close the returned writer.
                return native[-1]
            await native[-1].close()
            raise
        finally:
            settled.set()
    pending = asyncio.create_task(SelectorSQLWriter.open(SETTINGS, opening))
    assert await asyncio.to_thread(entered.wait, 3)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert settled.is_set() and native[0].closed and native[0].loop.is_closed()
    assert not thread_objects[0].is_alive()


@pytest.mark.asyncio
async def test_failed_open_reclaims_loop_and_thread():
    owner = []
    async def fail(_):
        owner.append((asyncio.get_running_loop(), threading.current_thread()))
        raise ConnectionError("fixture")
    with pytest.raises(ConnectionError):
        await SelectorSQLWriter.open(SETTINGS, fail)
    assert owner[0][0].is_closed() and not owner[0][1].is_alive()


@pytest.mark.asyncio
async def test_close_settles_inflight_call_and_survives_outer_cancellation():
    entered, native_closing, cleanup_done = threading.Event(), threading.Event(), threading.Event()
    class WaitingWriter(FixtureWriter):
        async def write_batch(self, *args, **kwargs):
            entered.set()
            await asyncio.Event().wait()
        async def close(self):
            native_closing.set()
            await asyncio.sleep(.05)
            await super().close()
            cleanup_done.set()
    async def opening(_):
        return WaitingWriter()
    writer = await SelectorSQLWriter.open(SETTINGS, opening)
    pending = asyncio.create_task(writer.write_batch([], {}, "job"))
    assert await asyncio.to_thread(entered.wait, 3)
    closing = asyncio.create_task(writer.close())
    assert await asyncio.to_thread(native_closing.wait, 3)
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert cleanup_done.is_set() and not writer.owner.thread.is_alive()


@pytest.mark.asyncio
async def test_sql_router_is_local_to_windows_mysql_proactor(monkeypatch):
    from research_crawler.exports.remote_sql import SQLWriter
    observed = []
    async def native(cls, settings):
        observed.append((settings.backend, asyncio.get_running_loop(), threading.get_ident()))
        return FixtureWriter()
    monkeypatch.setattr(SQLWriter, "_open_native", classmethod(native))
    main = asyncio.get_running_loop()
    mysql = await SQLWriter.open(SETTINGS)
    should_isolate = os.name == "nt" and isinstance(main, asyncio.ProactorEventLoop)
    assert isinstance(mysql, SelectorSQLWriter) is should_isolate
    await mysql.close()
    postgres = await SQLWriter.open(RemoteSettings("postgresql", "unused"))
    assert not isinstance(postgres, SelectorSQLWriter)
    assert observed[-1][1] is main and observed[-1][2] == threading.get_ident()
    await postgres.close()
