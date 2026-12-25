import unittest
from unittest.mock import Mock, patch

from core.mongo_storage import _MemoryCollection
from features import auto


from configured_installation import setUpModule

class SequenceTests(unittest.TestCase):
    def setUp(self):
        self.jobs, self.items = _MemoryCollection(), _MemoryCollection()
        storage = patch.object(auto, "_collections", return_value=(self.jobs, self.items))
        storage.start()
        self.addCleanup(storage.stop)
        self.cfg = dict(auto.policy.defaults(), scan_batch=2)
        self.job = dict(job_id="seq", uid=56, status="active", step="first",
                        first_id=101, source_chat_id=-5, auto_settings=self.cfg,
                        parsed_details={"season": "2", "episodes": 12})

    def scan(self, captions, widths=None):
        def inspect(tg, uid, chat, mid):
            i = mid - 101
            if captions[i] is None:
                return mid, None, {"description": "message to forward not found"}
            video = {"file_id": str(mid)}
            if widths:
                video.update(height=widths[i], width=3840)
            return mid, {"caption": captions[i], "video": video}, None
        if "_id" not in self.job:
            self.assertTrue(auto._save_job(self.job, last_id=100 + len(captions)))
        with patch.object(auto, "_inspect_one", inspect), patch.object(auto, "_panel"):
            self.tg = Mock(return_value={"ok": True})
            return auto._scan_range(self.tg, self.job)

    def pairs(self):
        return [(row["episode"], row["quality"]) for row in
                auto._iter_items("seq", {"kind": "source"}, [("source_id", 1)])]

    def test_bracketed_absolute_number(self):
        sample = "Hunter x Hunter\n• Season: 2\n• Episode: 12 [38] \n• Audio: Hindi | #Official\n• Quality: {}p\n━━━━━━━━━━\nJoin Our channel's"
        self.assertTrue(self.scan([sample.format(q) for q in (480, 720, 1080)]))
        self.assertEqual(self.pairs(), [(12, "480"), (12, "720"), (12, "1080")])

    def test_default_sequence_across_batches(self):
        self.assertTrue(self.scan([""] * 6, [480, 720, 1080] * 2))
        self.assertEqual(self.pairs(), [(e, q) for e in (1, 2) for q in ("480", "720", "1080")])
        self.assertEqual(self.job["first_episode_display"], "01")
        self.assertEqual(self.job["step"], "change")

    def test_uninformative_captions_and_custom_order(self):
        keys = ["720", "480", "1080", "2160"]
        self.cfg["qualities"] = [auto.policy.quality_row(q) for q in keys]
        self.assertTrue(self.scan(["Join our channel"] * 8))
        self.assertEqual(self.pairs(), [(e, q) for e in (1, 2) for q in keys])

    def test_mixed(self):
        self.assertFalse(self.scan(["Episode 1 480p", "", "Episode 1 1080p"]))
        self.assertIn("Message 102", self.job["last_error"])
        self.assertEqual(self.job["step"], "scan_failed")

    def test_unlabelled_prefix_cannot_switch_mode_after_resume(self):
        self.assertTrue(self.scan([""] * 3))
        self.job = self.jobs.find_one({"_id": "seq"})
        self.job.update(last_id=106, step="scanning")
        self.assertFalse(self.scan([""] * 3 + ["Episode 2 480p", "Episode 2 720p", "Episode 2 1080p"]))
        self.assertIn("mixed", self.job["last_error"])

    def test_deleted_id(self):
        self.assertFalse(self.scan(["", None, "", ""]))
        self.assertIn("Message 102", self.job["last_error"])

    def test_incomplete_group(self):
        self.assertFalse(self.scan([""] * 5))
        self.assertIn("Incomplete sequence", self.job["last_error"])

    def test_sequence_ignores_video_dimensions(self):
        self.assertTrue(self.scan([""] * 3, [360, 1080, 720]))
        self.assertEqual(self.pairs(), [(1, "480"), (1, "720"), (1, "1080")])

    def test_quality_grouped_season_uses_captions_over_dimensions(self):
        pairs = [(e, q) for q in ("480", "720", "1080") for e in range(1, 13)]
        captions = [f"🍿 ᴇᴘɪꜱᴏᴅᴇ - {e:02d} (s2)\n🎬 Qᴜᴀʟɪᴛʏ - {q}ᴘ" for e, q in pairs]
        self.assertTrue(self.scan(captions, [360, 720] * 6 + [480] * 12 + [720] * 12))
        self.assertEqual(self.pairs(), pairs)
        self.assertEqual(self.job["step"], "change")

    def test_partial_labels(self):
        self.assertFalse(self.scan(["480p", "720p", "1080p"]))
        self.assertIn("Episode number", self.job["last_error"])

    def test_missing_labelled_quality(self):
        self.assertFalse(self.scan(["Episode 1 480p", "Episode 1 1080p"]))
        self.assertEqual(self.job["step"], "missing")
        self.assertEqual(self.job["missing_count"], 1)

    def test_typo_forwards_only_bad_original_and_accepts_upload(self):
        self.assertFalse(self.scan(["Episode 1 480p", "Episode 1 730p", "Episode 1 1080p"]))
        self.tg.assert_called_once_with("forwardMessage", {"chat_id": 56, "from_chat_id": -5,
                                                          "message_id": 102, "disable_notification": True})
        self.assertEqual(self.job["step"], "missing")
        upload = {"video": {"file_id": "replacement"}, "message_id": 101}
        self.assertEqual(auto._scan_extra_message(self.tg, self.job, upload), "")
        self.assertEqual(auto._missing_qualities(self.job), ([], []))
        self.assertIn((1, "720"), self.pairs())

    def test_multiple_missing_require_labels(self):
        self.assertFalse(self.scan(["Episode 1 480p", "Episode 2 1080p"]))
        upload = {"video": {"file_id": "replacement"}, "message_id": 105}
        self.assertIn("caption", auto._scan_extra_message(self.tg, self.job, upload))
        upload["caption"] = "Episode 2 720p"
        self.assertEqual(auto._scan_extra_message(self.tg, self.job, upload), "")
        self.assertIn((2, "720"), self.pairs())

    def test_duplicate_forwards_both_candidates(self):
        self.assertFalse(self.scan(["Episode 1 480p", "Episode 1 720p", "Episode 1 720p", "Episode 1 1080p"]))
        self.assertEqual([c.args[1]["message_id"] for c in self.tg.call_args_list], [102, 103])

    def mob_sample(self):
        self.job["parsed_details"]["season"] = "03"
        pairs = [(e, q) for e in range(1, 11) for q in (480, 720, 1080)]
        pairs[13], pairs[14] = pairs[14], pairs[13]
        pairs += [(12, 480), (11, 720), (11, 1080), (12, 1080), (12, 720), (12, 480)]
        return [f"MOB PSYCHO 100\n• Season: 03\n• Episode: {e:02d}\n• Audio track: Hindi\n• Quality: {q}p"
                for e, q in pairs]

    def test_mob_missing_and_duplicate_together(self):
        self.assertFalse(self.scan(self.mob_sample()))
        self.assertEqual(self.job["step"], "scan_failed")
        self.assertIn("Episode 11 480p", self.job["last_error"])
        self.assertIn("Episode 12 480p", self.job["last_error"])
        self.assertEqual([c.args[1]["message_id"] for c in self.tg.call_args_list], [131, 136])

    def test_mob_corrected_with_last_480_and_unordered_episodes(self):
        captions = self.mob_sample()
        captions[30] = captions[30].replace("Episode: 12", "Episode: 11")
        captions[0], captions[18] = captions[18], captions[0]
        self.assertTrue(self.scan(captions))
        self.assertEqual((self.job["first_episode"], self.job["last_episode"]), (1, 12))
        self.assertEqual(auto._missing_qualities(self.job), ([], []))

    def test_first_and_last_missing_slots(self):
        self.assertFalse(self.scan(["Episode 1 1080p", "Episode 1 720p", "Episode 2 480p"]))
        self.assertEqual(self.job["step"], "missing")
        self.assertEqual(auto._missing_qualities(self.job)[0], [(1, ["480"]), (2, ["720", "1080"])])

    def test_receipts_reject_mismatch_and_duplicate_ids(self):
        self.assertTrue(self.scan(["Episode 1 720p", "Episode 1 1080p", "Episode 1 480p"]))
        for src, q, mid in [(101, "720", 29), (102, "1080", 48), (103, "480", 12)]:
            self.assertTrue(auto._mark_processed(self.job, -99, src, mid, q))
        self.assertEqual(auto._processed_ids_for_filebots(self.job, -99), [12, 29, 48])
        auto._mark_processed(self.job, -99, 101, 48, "720")
        with self.assertRaises(RuntimeError):
            auto._processed_ids_for_filebots(self.job, -99)
        auto._mark_processed(self.job, -99, 101, 29, "480")
        with self.assertRaises(RuntimeError):
            auto._processed_ids_for_filebots(self.job, -99)
