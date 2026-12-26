"""Memory that threads freed goes back to the system.

Run from tentacle/:  python -m unittest discover -s tests -p 'test_memory_given_back.py'
"""
import ctypes
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from services import memory

HAS_TRIM = sys.platform.startswith("linux") and hasattr(ctypes.CDLL(None), "malloc_trim")

# In a process of its own: 12 threads at once, each with 50 MB in small pieces for a moment.
THREADS = """
import sys, threading
sys.path.insert(0, sys.argv[1])
from services import memory
gate = threading.Barrier(12)
def work():
    pieces = [b"x" * 50_000 for _ in range(1000)]
    gate.wait()
    keep.append(pieces[-1])        # one piece stays, at the end of the pool
    del pieces
    gate.wait()
keep = []
start = memory._held_mb()
threads = [threading.Thread(target=work) for _ in range(12)]
[t.start() for t in threads]; [t.join() for t in threads]
freed = memory._held_mb()
back = memory.give_back()
print(start, freed, back, memory._held_mb())
"""


class GivenBack(unittest.TestCase):
    @unittest.skipUnless(HAS_TRIM, "needs glibc")
    def test_what_threads_freed_goes_back(self):
        out = subprocess.run([sys.executable, "-c", THREADS, str(Path(memory.__file__).parents[1])],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(0, out.returncode, out.stderr)
        start, freed, back, after = map(int, out.stdout.split())
        self.assertGreater(freed - start, 300, "the threads' freed memory is still held")
        self.assertGreater(back, 300)
        self.assertLess(after - start, 60)

    def test_nothing_happens_without_malloc_trim(self):
        for broken in (mock.Mock(side_effect=OSError), mock.Mock(return_value=object())):
            with mock.patch.object(memory.ctypes, "CDLL", broken):
                self.assertEqual(0, memory.give_back())

    def test_it_is_scheduled(self):
        import main
        scheduler = mock.Mock()
        main._schedule_memory(scheduler)
        (job, trigger), options = scheduler.add_job.call_args
        self.assertIs(memory.give_back, job)
        self.assertEqual((600, "memory"), (trigger.interval.total_seconds(), options["id"]))


if __name__ == "__main__":
    unittest.main()
