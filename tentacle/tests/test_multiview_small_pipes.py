"""Multi-view where a pipe can't be made a frame big.

Run from the tentacle/ directory:  python -m unittest tests.test_multiview_small_pipes

_pipe() asks for 1 MiB pipes so a whole NV12 tile frame (777,600 bytes)
waits in the pipe for the clock. A container without CAP_SYS_RESOURCE is
refused that (EPERM) once its user holds more than fs.pipe-user-pages-soft
(64 MiB) of pipes, every root container on the host counted together; its
pipes then stay at 64 KiB (or 8 KiB). The clock must still get the decoder's
frames at their pace, not a pipeful per tick.
"""
import fcntl
import os
import threading
import time
import unittest

F_SETPIPE_SZ = 1031


class _Session:
    id = "small-pipes"
    tiles = []


class _Decoder:
    def __init__(self, video_fd):
        self.video_fd = video_fd
        self.audio_fd = None
        self.lock = threading.Lock()
        self.exited = False


class SmallPipes(unittest.TestCase):
    def test_a_decoder_writing_into_a_64k_pipe_keeps_its_pace(self):
        import services.multiview as MV
        r, w = os.pipe()
        try:
            fcntl.fcntl(w, F_SETPIPE_SZ, 64 * 1024)   # what the refusal leaves (or less: the default)
        except OSError:
            pass
        os.set_blocking(r, False)
        frames = 45
        stop = threading.Event()

        def decoder():                                 # ffmpeg: blocking writes, a frame at a time
            frame = bytes(MV.FRAME_BYTES)
            try:
                for _ in range(frames):
                    if stop.is_set():
                        return
                    os.write(w, frame)
            except OSError:
                pass
            finally:
                os.close(w)
        writer = threading.Thread(target=decoder, daemon=True)
        writer.start()
        self.addCleanup(writer.join, 5)
        self.addCleanup(stop.set)
        self.addCleanup(os.close, r)                   # first: a write it waits in fails at once

        clock = MV._Clock(_Session(), [], [])
        slot = MV._Slot()
        dec = _Decoder(r)
        shown = 0
        for _ in range(30):                            # one second of ticks
            due = time.monotonic() + MV.TICK
            clock._read_ahead(slot, dec)
            if slot.ready:
                slot.ready.popleft()
                shown += 1
            time.sleep(max(0.0, due - time.monotonic()))
        self.assertGreaterEqual(shown, 27, f"{shown} of 30 ticks had a new frame: the tile crawls "
                                           f"(a pipeful of a frame per tick)")


if __name__ == "__main__":
    unittest.main()
