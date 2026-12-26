"""A booking whose Jellyfin timer was still "New" (never seen InProgress by a scan)
when Jellyfin's guide refresh deleted it -- after its programme ended, inside the
post-padding -- was labelled "Stopped before its end in Jellyfin", although the
recording ran on to the padded end (#1035: two of these in a week on a live
install, both files whole). Tentacle's own pull of the channel in the booking's
window now tells it ran; with no pull it still reads "Stopped" (a missed game
is never hidden).
"""
import unittest

import test_recording_rules as T
from test_recording_rules import at


def setUpModule():
    T.setUpModule()


class TimerGoneInPaddingBeforeAScanSawItRecording(unittest.TestCase):
    scan = T.Booking.scan
    rows = T.Booking.rows

    def setUp(self):
        T.Booking.setUp(self)
        from routers import livetv
        self.slots = livetv._stream_slots
        saved = getattr(self.slots, "pull_starts", {})
        self.slots.pull_starts = {}
        self.addCleanup(setattr, self.slots, "pull_starts", saved)

    def pulled_from(self, when):
        # Jellyfin's recording opened the game's channel (c5) through Tentacle's tuner
        self.slots.pull_starts["channel:5"] = [when]

    def test_deleted_in_the_padding_while_new_is_recorded_not_stopped(self):
        self.scan()                               # booked; no scan sees it InProgress
        self.pulled_from(at(22, 55))              # the padded start
        self.jf.timers.clear()                    # the guide refresh drops the ended programme's timer
        self.scan(now=at(1, 45, 25))              # programme ended 01:30, padding to 02:30
        self.assertEqual("recording", self.rows()[0].state)   # kept: the pull list doesn't outlive a restart
        self.assertNotEqual("Stopped before its end in Jellyfin", self.rows()[0].reason)
        self.scan(now=at(2, 31, 25))
        self.assertEqual(("ended", "Recorded"), (self.rows()[0].state, self.rows()[0].reason))

    def test_gone_after_the_programme_with_no_pull_is_still_stopped(self):
        self.scan()
        self.pulled_from(at(20, 0))               # an earlier, unrelated pull of the channel
        self.jf.timers.clear()
        self.scan(now=at(1, 45, 25))
        self.assertEqual(("ended", "Stopped before its end in Jellyfin"),
                         (self.rows()[0].state, self.rows()[0].reason))

    def test_a_restart_in_the_padding_keeps_it_recorded(self):
        self.scan()
        self.pulled_from(at(22, 55))
        self.jf.timers.clear()
        self.scan(now=at(1, 45, 25))
        self.slots.pull_starts.clear()            # Tentacle restarted
        self.scan(now=at(2, 31, 25))
        self.assertEqual(("ended", "Recorded"), (self.rows()[0].state, self.rows()[0].reason))

    def test_a_running_timer_called_new_is_kept_recording(self):
        # #1035: Jellyfin says "New" while it records; the pull says it runs,
        # and the row keeps it through a restart
        self.scan()
        self.pulled_from(at(22, 55))
        self.scan(now=at(23, 10))
        self.assertEqual("recording", self.rows()[0].state)
        self.slots.pull_starts.clear()            # Tentacle restarted
        self.jf.timers.clear()
        self.scan(now=at(2, 31, 25))
        self.assertEqual(("ended", "Recorded"), (self.rows()[0].state, self.rows()[0].reason))

    def test_first_seen_gone_after_its_padding_with_no_pull_isnt_called_recorded(self):
        # #917: Jellyfin unreachable throughout, then its timer gone: nothing
        # says it ran, so a keyword rule's replay of it still records
        self.scan()
        self.jf.timers.clear()
        self.scan(now=at(2, 31, 25))
        self.assertEqual(("ended", "Ended; Tentacle didn't see it record"),
                         (self.rows()[0].state, self.rows()[0].reason))

    def test_deleted_while_the_programme_is_on_still_stopped_it(self):
        self.scan()
        self.pulled_from(at(22, 55))
        self.jf.timers.clear()                    # cancelled mid-game: the existing label stays right
        self.scan(now=at(0, 30, 25))
        self.assertEqual(("ended", "Stopped before its end in Jellyfin"),
                         (self.rows()[0].state, self.rows()[0].reason))


class PullsAreRemembered(unittest.TestCase):
    def test_a_granted_pull_counts_while_on_and_after_it_ends(self):
        import asyncio
        from datetime import datetime, timedelta
        from routers.livetv import _StreamSlots
        slots = _StreamSlots()
        before = datetime.utcnow() - timedelta(seconds=1)

        async def run():
            return slots._grant("live", "channel:7")
        lease = asyncio.run(run())
        self.assertTrue(slots.pulled("channel:7", datetime.utcnow() + timedelta(hours=1)))   # on now
        slots.release_lease(lease)
        self.assertTrue(slots.pulled("channel:7", before))
        self.assertFalse(slots.pulled("channel:7", datetime.utcnow() + timedelta(seconds=1)))
        self.assertFalse(slots.pulled("channel:8", before))


if __name__ == "__main__":
    unittest.main()
