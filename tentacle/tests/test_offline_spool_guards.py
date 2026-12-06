"""Save offline (#1001, #1003): the guards no test held yet (found by
mutation testing: each test fails when its guard is taken out).

Run from the tentacle/ directory:  python -m unittest tests.test_offline_spool_guards

- Room: a copy that failed or finished promises nothing; a copy whose turn
  came isn't counted against itself, nor against the copies queued behind
  it; a disk that can't be read has no room; a copy whose turn comes on a
  disk that filled meanwhile stops with "no room" before ffmpeg starts.
- The sweep takes only names job_key() gives, whole names.
- Ranges: the last bytes of a copy still being made aren't known yet (416);
  a suffix larger than the copy is the whole copy.
- A direct download resumed after the file on the server got shorter starts
  over (the worker isn't fooled by a 416); a weak ETag isn't sent as If-Range.
"""
import asyncio
import json
import os
import time
import unittest
from collections import namedtuple
from pathlib import Path
from unittest import mock

from fastapi import HTTPException
from starlette.requests import Request

from dashboard_js import HAVE_NODE, node
from tmp_dirs import temp_dir

GB = 1 << 30
_Usage = namedtuple("usage", "total used free")


class _Spool(unittest.TestCase):
    def setUp(self):
        from services import offline_convert as C
        self.C = C
        self.dir = temp_dir(self)
        env = mock.patch.dict(os.environ, {"OFFLINE_READY_DIR": self.dir})
        env.start()
        self.addCleanup(env.stop)
        C.forget_all()
        self.addCleanup(C.forget_all)

    def _job(self, n, estimate, running=True, probed=False):
        C = self.C
        job = C.Job(f"{n:032x}-base", f"{n:032x}", estimate)
        if running:
            job.task = mock.Mock(done=lambda: False)
        if probed:
            job.probed.set()
        C._jobs[job.key] = job
        return job

    def _free(self, free):
        return mock.patch.object(self.C.shutil, "disk_usage", lambda p: _Usage(100 * GB, 100 * GB - free, free))


class Room(_Spool):
    def test_a_copy_that_failed_promises_nothing(self):
        failed = self._job(1, 8 * GB)
        failed.error = self.C.BROKE
        job = self._job(2, 3 * GB, running=False)
        with self._free(6 * GB):
            self.assertTrue(self.C._room_for(job), "a failed copy's estimate still held room")

    def test_its_own_making_is_not_counted_against_it(self):
        job = self._job(3, 3 * GB, probed=True)
        with self._free(6 * GB):
            self.assertTrue(self.C._room_for(job, started_only=True))

    def test_at_its_turn_the_copies_queued_behind_it_do_not_count(self):
        self._job(4, 3 * GB, probed=False)                   # queued behind, not started
        job = self._job(5, 3 * GB, probed=True)
        with self._free(6 * GB):
            self.assertTrue(self.C._room_for(job, started_only=True),
                            "copies queued behind it held its room (each one looks again at its own turn)")
        with self._free(6 * GB):
            self.assertFalse(self.C._room_for(job), "when it is asked for, every queued copy counts")

    def test_a_disk_that_cannot_be_read_has_no_room(self):
        job = self._job(6, 1 * GB, running=False)

        def broken(p):
            raise OSError(5, "I/O error")
        with mock.patch.object(self.C.shutil, "disk_usage", broken):
            self.assertFalse(self.C._room_for(job))

    def test_a_copy_whose_turn_comes_on_a_full_disk_stops_before_ffmpeg(self):
        C = self.C
        job = self._job(7, 1 * GB, running=False)
        made = mock.AsyncMock()

        async def probe(*a, **k):
            return {"format": {"size": str(3 * GB)}}
        with self._free(1 * GB), mock.patch.object(C, "probe", probe), \
                mock.patch.object(C, "plan", lambda info, caps, phone: {"video": "copy"}), \
                mock.patch.object(C, "output_estimate", lambda info, p: 3 * GB), \
                mock.patch.object(C, "_ffmpeg_until_made", made):
            asyncio.run(C._make(job, frozenset(), "http://jf/x", "k", "test"))
        self.assertEqual(C.NO_ROOM, job.error)
        made.assert_not_called()


class TheSweep(_Spool):
    def test_takes_only_whole_names_it_gives(self):
        old = time.time() - self.C.KEEP_DONE_S - 60
        kept = os.path.join(self.dir, f"{'ab' * 16}-base.mp4.keep")
        with open(kept, "wb") as f:
            f.write(b"x")
        os.utime(kept, (old, old))
        self.C.sweep_left_files()
        self.assertTrue(os.path.exists(kept), "a file only starting like one of its copies was deleted")


def _req(rng):
    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}
    return Request({"type": "http", "method": "GET", "headers": [(b"range", rng.encode())], "path": "/",
                    "query_string": b"", "scheme": "http", "server": ("t", 1), "client": ("c", 1)}, receive)


class Ranges(unittest.TestCase):
    def _job(self, done):
        from services import offline_convert as C
        job = C.Job("ab" * 16 + "-base", "ab" * 16, 1000)
        job.done, job.size = done, 1000 if done else 0
        return job

    def _made(self, job, rng):
        from routers import offline as R
        resp = R._made(job, _req(rng))
        asyncio.run(resp.body_iterator.aclose())
        return resp

    def test_the_end_of_a_copy_still_being_made_is_not_known_yet(self):
        with self.assertRaises(HTTPException) as e:
            self._made(self._job(done=False), "bytes=-100")
        self.assertEqual(416, e.exception.status_code)

    def test_a_suffix_larger_than_the_copy_is_the_whole_copy(self):
        resp = self._made(self._job(done=True), "bytes=-5000")
        self.assertEqual("bytes 0-999/1000", resp.headers["content-range"])


WORKER = Path(__file__).resolve().parents[1] / "static" / "js" / "offline-worker.js"

# As test_offline_worker_resume, and a server that answers 416 (with the
# file's size) to a Range starting past its end.
SCRIPT = r"""
const vm = require('vm');
const src = %(src)s;
const cfg = %(cfg)s;
let bytes = Buffer.from(cfg.have);
const handle = {
  getSize: () => bytes.length,
  write(v, o) { const at = o.at; const end = at + v.byteLength;
    if (end > bytes.length) bytes = Buffer.concat([bytes, Buffer.alloc(end - bytes.length)]);
    Buffer.from(v).copy(bytes, at); return v.byteLength; },
  truncate(n) { bytes = n <= bytes.length ? bytes.subarray(0, n) : Buffer.concat([bytes, Buffer.alloc(n - bytes.length)]); },
  flush() {}, close() {},
};
const file = Buffer.from(cfg.server);
const asked = [];
async function fetch(url, opts) {
  const h = (opts && opts.headers) || {};
  asked.push(h);
  let from = 0;
  const m = /bytes=(\d+)-/.exec(h.Range || '');
  if (m) from = Number(m[1]);
  const honour = m && (!h['If-Range'] || !cfg.honoursIfRange || h['If-Range'] === cfg.etag);
  const headers = new Map([['etag', cfg.etag]]);
  if (honour && from >= file.length) {
    headers.set('content-range', `bytes */${file.length}`);
    return { status: 416, headers: { get: (k) => headers.has(k) ? headers.get(k) : null },
             body: { getReader: () => ({ read: async () => ({ done: true }) }), cancel: async () => {} } };
  }
  const body = honour ? file.subarray(from) : file;
  headers.set('content-length', String(body.length));
  if (honour) headers.set('content-range', `bytes ${from}-${file.length - 1}/${file.length}`);
  let sent = false;
  return {
    status: honour ? 206 : 200,
    headers: { get: (k) => headers.has(k) ? headers.get(k) : null },
    body: { getReader: () => ({ read: async () => sent ? { done: true } : (sent = true, { done: false, value: new Uint8Array(body) }) }),
            cancel: async () => {} },
  };
}
const said = [];
let finished;
const ended = new Promise((r) => { finished = r; });
const ctx = {
  fetch, URL, Uint8Array, AbortController, Date, Number, String, JSON, console,
  navigator: { storage: {
    getDirectory: async () => ({ getDirectoryHandle: async () => ({ getFileHandle: async () => ({ createSyncAccessHandle: async () => handle }) }) }),
    estimate: async () => ({}) } },
  postMessage(m) { said.push(m); if (m.type === 'done' || m.type === 'failed') finished(); },
};
vm.createContext(ctx);
vm.runInContext(src, ctx);
ctx.onmessage({ data: { cmd: 'start', id: 'x', url: '/v', file: 'f', job: cfg.job } });
ended.then(() => setTimeout(() => console.log(JSON.stringify({ got: bytes.toString(), said, asked })), 0));
"""


def _run(**cfg):
    return node(SCRIPT % {"src": json.dumps(WORKER.read_text(encoding="utf-8")), "cfg": json.dumps(cfg)})


@unittest.skipUnless(HAVE_NODE, "node is not installed")
class ADirectDownloadResumed(unittest.TestCase):
    OLD = "OLD-FILE-0123456789-0123456789-0123"     # 35 bytes
    NEW = "NEW-FILE-abcdefghij"                     # 19 bytes

    def _job(self, etag):
        out = _run(have="", server=self.OLD, etag=etag, honoursIfRange=True, job="")
        return [m["job"] for m in out["said"] if m["type"] == "job"][-1]

    def test_after_the_file_got_shorter_starts_over(self):
        job = self._job('"e1"')
        out = _run(have=self.OLD[:30], server=self.NEW, etag='"e2"', honoursIfRange=False, job=job)
        self.assertNotEqual("done", out["said"][-1]["type"],
                            "the old file's first 30 bytes were kept as the whole (new, 19-byte) file")
        self.assertEqual("", out["got"])

    def test_a_weak_etag_is_not_sent_as_if_range(self):
        job = self._job('W/"e1"')
        out = _run(have=self.OLD[:8], server=self.OLD, etag='W/"e1"', honoursIfRange=True, job=job)
        self.assertNotIn("If-Range", out["asked"][0], "If-Range takes a strong validator only (RFC 9110 13.1.5)")


if __name__ == "__main__":
    unittest.main()
