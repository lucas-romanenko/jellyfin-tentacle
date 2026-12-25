"""The subtitle and skip-intro workers outlive a database that can't answer
for a moment (the pool used up, a lock held too long, a full disk). Their
loop's own look at the queue wasn't guarded: one failure ended the task, and
nothing was read again until Tentacle restarted.

Run from the tentacle/ directory:  python -m unittest discover -s tests
"""
import asyncio
import unittest
from unittest import mock

from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeout

from services import segments, subtitles


class Survive(unittest.TestCase):
    def run_worker(self, module, error, fail_on):
        calls = {"n": 0}

        class Session:
            def query(self, *a):
                calls["n"] += 1
                if calls["n"] in fail_on:
                    raise error
                q = mock.MagicMock()
                q.filter.return_value.all.return_value = []
                q.filter.return_value.order_by.return_value.first.return_value = None
                return q

            def commit(self): pass
            def rollback(self): pass
            def close(self): pass

        async def go():
            real_sleep = asyncio.sleep
            with mock.patch.object(module, "SessionLocal", Session), \
                    mock.patch.object(module.asyncio, "sleep", lambda s: real_sleep(0)):
                task = asyncio.get_running_loop().create_task(module._worker())
                for _ in range(20):
                    await real_sleep(0)
                alive = not task.done()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                return alive
        return asyncio.run(go())

    def test_a_working_database(self):
        for m in (segments, subtitles):
            self.assertTrue(self.run_worker(m, None, ()))

    def test_a_failure_doesnt_end_the_worker(self):
        for m in (segments, subtitles):
            for error in (PoolTimeout("QueuePool limit reached"), OperationalError("SELECT", {}, Exception("database is locked"))):
                for n in (1, 2):        # the start's look for cut jobs, the loop's look for the next one
                    with self.subTest(module=m.__name__, error=type(error).__name__, call=n):
                        self.assertTrue(self.run_worker(m, error, (n,)))


if __name__ == "__main__":
    unittest.main()
