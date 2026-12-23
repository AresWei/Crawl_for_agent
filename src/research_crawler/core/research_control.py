"""One job's optional SQLite control reader, confined to one worker thread."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from sqlite3 import OperationalError, connect
from threading import get_ident
from weakref import ref


class ResearchControlReader:
    def __init__(self, context):
        self._owner = ref(context)
        self._loop = asyncio.get_running_loop()
        self._thread = get_ident()
        self._store, self._job = context.store, context.job_id
        self._pool = self._db = None
        self._closed = self._unavailable = False

    def _owns(self, context):
        return (not self._closed and self._owner() is context and context.store is self._store
                and context.job_id == self._job and self._thread == get_ident()
                and asyncio.get_running_loop() is self._loop)

    def activate(self, context):
        # A queued research job does not need an idle worker. Its first checkpoint
        # is reached only after it acquires the research slot.
        if self._pool is None and self._owns(context):
            self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="research-control")

    async def read(self, context):
        if self._pool is None or not self._owns(context):
            return await asyncio.to_thread(context.store.requested_action, context.job_id)
        return await self._loop.run_in_executor(self._pool, self._read)

    def _read(self):
        if self._unavailable:
            return self._store.requested_action(self._job)
        if self._db is None:
            try:
                self._db = connect(self._store.path.resolve().as_uri() + "?mode=ro",
                                   uri=True, timeout=15, autocommit=True)
            except OperationalError:
                # Some filesystems cannot open an existing WAL read-only.
                self._unavailable = True
                return self._store.requested_action(self._job)
        return self._store._read_requested_action(self._db, self._job)

    def _disconnect(self):
        if self._db is not None:
            self._db.close()
            self._db = None

    async def close(self):
        self._closed = True
        pool, self._pool = self._pool, None
        if pool is None:
            return
        # Cancelling an await does not stop a SELECT already running. Enqueue
        # close behind it on the owner thread; no connection crosses threads.
        done = self._loop.run_in_executor(pool, self._disconnect)
        pool.shutdown(wait=False)
        try:
            await asyncio.shield(done)
        except asyncio.CancelledError:
            await asyncio.shield(done)
            raise
