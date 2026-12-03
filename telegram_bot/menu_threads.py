"""Bound concurrent Django menu reads, keeping each chat on one database thread."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from functools import partial

from .db_connections import close_worker_connection, configure_worker_connection


class MenuThreads:
    def __init__(self):
        self._threads = ()

    def open(self):
        if not self._threads:
            self._threads = tuple(
                ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"store-menu-{index}",
                                   initializer=configure_worker_connection)
                for index in range(4)
            )

    async def run(self, chat_id, function, *args, **kwargs):
        if not self._threads:
            raise RuntimeError("Menu threads are closed.")
        thread = self._threads[chat_id % len(self._threads)]
        call = partial(function, *args, **kwargs)
        return await asyncio.get_running_loop().run_in_executor(thread, copy_context().run, call)

    async def close(self):
        threads, self._threads = self._threads, ()
        if threads:
            await asyncio.to_thread(self._drain, threads)

    @staticmethod
    def _drain(threads):
        # Submit each close behind outstanding reads, on the thread that owns the connection.
        try:
            pending = [thread.submit(close_worker_connection) for thread in threads]
            for done in pending:
                done.result()
        finally:
            for thread in threads:
                thread.shutdown(wait=True)
