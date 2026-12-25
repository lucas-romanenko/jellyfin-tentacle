"""An event loop's clock that jumps over waits instead of sitting them out.

A test of timing logic on the real clock waits for real, and a pause of the
machine (a shared CI runner stops for 0.2-0.4 s now and then) counts as time
the code under test let pass. With `install(loop)` loop.time() moves only when
nothing is ready to run: it jumps to the next timer. asyncio.sleep, wait_for
and loop.time() keep their order and their lengths; nothing else does, so
code that reads time.time() or time.monotonic() needs the real clock.

A thread (asyncio.to_thread, run_in_executor) is waited for on the real clock,
and time doesn't jump meanwhile.
"""


class _JumpingSelector:
    def __init__(self, loop, real):
        self._loop = loop
        self._real = real
        self.skipped = 0.0
        self.threads = 0

    def select(self, timeout=None):
        if timeout is None or self.threads:
            # Only another thread can wake the loop (it writes to its self-pipe).
            return self._real.select(timeout if timeout is None else min(timeout, 0.005))
        events = self._real.select(0)
        if not events and timeout > 0:
            self.skipped += timeout
        return events

    def __getattr__(self, name):
        return getattr(self._real, name)


def install(loop) -> None:
    """From now on `loop` skips its waits. For the life of that loop (one test
    of an IsolatedAsyncioTestCase: call it in asyncSetUp)."""
    start = loop.time()
    clock = _JumpingSelector(loop, loop._selector)
    loop._selector = clock
    loop.time = lambda: start + clock.skipped
    run_in_executor = loop.run_in_executor

    def counted(*args):
        future = run_in_executor(*args)
        clock.threads += 1

        def done(_):
            clock.threads -= 1
        future.add_done_callback(done)
        return future
    loop.run_in_executor = counted
