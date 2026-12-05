"""Save offline (#1001): a direct download resumed after the file on the
server changed (a Radarr/Sonarr quality upgrade between two sessions) must
start over, not glue the new file's tail onto the old file's head.

offline-worker.js runs under node with a stub fetch (a server that honours
If-Range like Jellyfin's static files, or one that ignores it) and a stub
OPFS file.
"""
import json
import unittest
from pathlib import Path

from dashboard_js import HAVE_NODE, node

WORKER = Path(__file__).resolve().parents[1] / "static" / "js" / "offline-worker.js"

SCRIPT = r"""
const vm = require('vm');
const src = %(src)s;
const cfg = %(cfg)s;
let bytes = Buffer.from(cfg.have);           // what the device already saved
const handle = {
  getSize: () => bytes.length,
  write(v, o) { const at = o.at; const end = at + v.byteLength;
    if (end > bytes.length) bytes = Buffer.concat([bytes, Buffer.alloc(end - bytes.length)]);
    Buffer.from(v).copy(bytes, at); return v.byteLength; },
  truncate(n) { bytes = n <= bytes.length ? bytes.subarray(0, n) : Buffer.concat([bytes, Buffer.alloc(n - bytes.length)]); },
  flush() {}, close() {},
};
const file = Buffer.from(cfg.server);        // the file on the server now
const asked = [];
async function fetch(url, opts) {
  const h = (opts && opts.headers) || {};
  asked.push(h);
  let from = 0;
  const m = /bytes=(\d+)-/.exec(h.Range || '');
  if (m) from = Number(m[1]);
  const honour = m && (!h['If-Range'] || !cfg.honoursIfRange || h['If-Range'] === cfg.etag);
  const body = honour ? file.subarray(from) : file;
  const headers = new Map([['content-length', String(body.length)], ['etag', cfg.etag]]);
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
class AChangedFileStartsOver(unittest.TestCase):
    OLD = "OLD-FILE-0123456789"      # 19 bytes, first saved with etag "e1"
    NEW = "NEW-FILE-abcdefghijklmnopqrstuvwxyz"

    def _first(self):
        """Saves the start of the old file and returns the job the worker kept."""
        out = _run(have="", server=self.OLD, etag='"e1"', honoursIfRange=True, job="")
        jobs = [m["job"] for m in out["said"] if m["type"] == "job"]
        self.assertTrue(jobs, "the worker kept nothing to know the file again by")
        return jobs[-1]

    def test_a_server_that_honours_if_range_sends_the_new_file_whole(self):
        job = self._first()
        out = _run(have=self.OLD[:8], server=self.NEW, etag='"e2"', honoursIfRange=True, job=job)
        self.assertEqual('"e1"', out["asked"][0].get("If-Range"))
        self.assertEqual(self.NEW, out["got"])
        self.assertEqual("done", out["said"][-1]["type"])

    def test_a_server_that_ignores_if_range_is_caught_by_the_size(self):
        job = self._first()
        out = _run(have=self.OLD[:8], server=self.NEW, etag='"e2"', honoursIfRange=False, job=job)
        self.assertEqual(self.NEW, out["got"])

    def test_the_same_file_resumes_where_it_stopped(self):
        job = self._first()
        out = _run(have=self.OLD[:8], server=self.OLD, etag='"e1"', honoursIfRange=True, job=job)
        self.assertEqual(self.OLD, out["got"])
        self.assertEqual("bytes=8-", out["asked"][0]["Range"])
        self.assertEqual(1, len(out["asked"]))


if __name__ == "__main__":
    unittest.main()
