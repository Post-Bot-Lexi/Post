import unittest
from types import SimpleNamespace
from unittest.mock import patch, Mock

import bot
from core.mongo_storage import _MemoryCollection
from features import anime, auto, anime_autolinks as links


class UniqueCollection(_MemoryCollection):
    def insert_one(self, document):
        if self.find_one({"_id": document["_id"]}):
            raise ValueError("duplicate key")
        return super().insert_one(document)


class AutoDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.jobs, self.items = UniqueCollection(), UniqueCollection()
        for name, value in (("_JOBS", self.jobs), ("_ITEMS", self.items),
                            ("_STATES", {}), ("_CANCEL_REQUESTED", set()), ("_RUNNING", set())):
            patcher = patch.object(auto, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.job = {"job_id": "a", "uid": 44, "status": "active", "step": "first",
                    "first_episode": 1, "last_episode": 1, "first_episode_display": "01",
                    "configuration": {"change_destinations": [-1001, -1002],
                                      "anime_destinations": [-1003],
                                      "sticker_one": "start", "sticker_two": "end"},
                    "cover_id": "cover", "details_message_id": 74,
                    "parsed_details": {"season": "01", "season_display": "01", "is_movie": False,
                                       "title": "Test Title", "fields": [], "synopsis": ""}}
        self.assertTrue(auto._save_job(self.job))
        auto._STATES[44] = "a"

    def test_filebots_single_start_even_if_two_workers_resume(self):
        auto._save_job(self.job, step="filebots_ready")
        second = dict(self.job)
        self.assertTrue(auto._claim_filebots(self.job, -1001, 3))
        self.assertFalse(auto._claim_filebots(second, -1001, 3))
        self.assertEqual(auto._load_job(44)["step"], "filebots_started")

    def test_cancelled_job_cannot_start_filebots(self):
        auto._save_job(self.job, step="filebots_ready", cancel_requested=True)
        self.assertFalse(auto._claim_filebots(self.job, -1001, 3))

    def test_validation_prompt_is_separate_from_the_step(self):
        tg = Mock()
        self.job.update(panel_message_id=100)
        auto._panel(tg, self.job, "Could not resolve this message.")
        tg.assert_called_once_with("sendMessage", {"chat_id": 44, "text": "Could not resolve this message."})

    def test_quality_title_and_dimensions(self):
        for label, expected in (("Full HD", "1080"), ("480p [FHD]", None), ("480p | 720p", None),
                                ("720p [HD]", "720"), ("1080p [FHD]", "1080")):
            self.assertEqual(auto._quality("Audio: HD Audio\n➥ 𝐐ᴜᴀʟɪᴛʏ: " + label), expected)
        post = auto._analyse_message({"video": {"file_id": "file", "width": 1280, "height": 720},
                                      "caption": "Unrelated Title\nEpisode 1\nQuality: 480p"}, 10)
        self.assertNotIn("anime_name", post)
        self.assertEqual(post["quality"], "480")
        self.assertEqual(auto._validate_source_metadata(self.job, post), "")

    def test_unverified_send_blocks_replay(self):
        failed = {"ok": False, "description": "timeout"}
        with patch.object(anime, "_send_post_with_retry", return_value=failed) as send:
            for _ in range(2):
                with self.assertRaises(auto._AutoUncertainDelivery):
                    auto._deliver_post(Mock(), self.job, -1003, "episode", {}, 1)
            send.assert_called_once()

    def test_missing_database_never_means_missing_delivery(self):
        with patch.object(auto, "_collections", return_value=(None, None)):
            with self.assertRaises(RuntimeError):
                auto._get_item("a", "key")
            with self.assertRaises(RuntimeError):
                list(auto._iter_items("a"))

    def test_unsafe_change_checkpoint_halts_worker(self):
        self.job["step"] = "change"
        with patch.object(auto, "_run_change", return_value=False) as run, patch.object(auto, "_run_filebots") as fb:
            auto._run_job(Mock(), self.job)
            run.assert_called_once()
            fb.assert_not_called()

    def test_recovery_cleans_cancelled_job_before_offering_resume(self):
        auto._put_item("a", "temp", {"kind": "source"})
        auto._save_job(self.job, cancel_requested=True)
        tg = Mock()
        auto.recover_pending(tg, lambda uid: True, {44})
        tg.assert_not_called()
        self.assertFalse(self.items.count_documents({}))
        self.assertFalse(self.jobs.count_documents({}))
        self.assertFalse(auto._save_job(self.job))

    def test_forged_or_stale_callbacks_cannot_cancel_another_job(self):
        self.job["panel_message_id"] = 10
        auto._save_job(self.job)
        for token, mid in [("stale", 10), ("a", 9)]:
            query = {"from": {"id": 44}, "data": "auto:cancel:" + token,
                     "message": {"chat": {"id": 44, "type": "private"}, "message_id": mid}}
            auto.handle_callback(query, Mock(), lambda x: True, {44})
            self.assertTrue(auto._load_job(44))

    def test_padded_plain_heading_immediately_before_poster(self):
        self.job.update(step="delivery", panel_message_id=10, first_episode_display="1", last_episode=5)
        for episode in range(1, 6):
            for quality in auto._keys(self.job):
                auto._put_item("a", f"a:link:{episode}:{quality}", {
                    "kind": "link", "url": f"https://t.me/LexiAnimeBot?start=e{episode}q{quality}"})
        sent = []

        def telegram(method, payload):
            if payload["chat_id"] == -1003:
                if method == "pinChatMessage":
                    return {"ok": True}
                sent.append((method, payload))
            return {"ok": True, "result": {"message_id": payload.get("message_id") or len(sent)}}

        with patch.object(anime, "_wait_destination_send_slot"):
            self.assertTrue(auto._run_delivery(telegram, self.job))
        posters = [i for i, (method, _) in enumerate(sent) if method == "sendPhoto"]
        self.assertEqual(len(posters), 5)
        for episode, i in enumerate(posters, 1):
            method, heading = sent[i - 1]
            self.assertEqual(method, "sendMessage")
            self.assertEqual(heading["text"], f"Episode {episode:02d}")

    def test_reordered_links_preserve_exact_episode_quality_and_delivery_order(self):
        self.job.update(step="delivery", panel_message_id=10)
        metadata = {}
        outputs = []
        for mid, quality in enumerate(("480", "720", "1080"), 11):
            metadata[mid] = f"Test Title\nSeason: 01\nEpisode 1\nQuality: {quality}p"
            outputs.append(SimpleNamespace(id=mid + 20, message=metadata[mid],
                           buttons=[[SimpleNamespace(url=f"https://t.me/LexiAnimeBot?start=q{quality}")]]))
            auto._put_item("a", f"processed-{mid}", {"kind": "processed", "destination_id": -1001,
                           "episode": 1, "quality": quality, "destination_message_id": mid})
        batch = links._verified_payloads({"LexiAnimeBot": list(metadata)}, metadata, outputs[::-1])
        self.assertEqual([p["source_id"] for p in batch], [13, 12, 11])
        for payload in batch:
            auto._put_item("a", str(payload["message_id"]), {"kind": "filebot", "payload": payload})
        self.assertTrue(auto._map_filebot_payloads(self.job, 3))
        sent = []
        def telegram(method, payload):
            if payload["chat_id"] == -1003:
                sent.append((method, payload))
            return {"ok": True, "result": {"message_id": payload.get("message_id") or len(sent)}}
        with patch.object(anime, "_wait_destination_send_slot"):
            for _ in range(2):
                self.assertTrue(auto._run_delivery(telegram, self.job))
        self.assertEqual(sent.pop(1), ("pinChatMessage", {
            "chat_id": -1003, "message_id": 1, "disable_notification": True,
        }))
        self.assertEqual([m for m,p in sent], ["sendMessage", "copyMessage", "sendSticker",
                                             "sendMessage", "sendPhoto", "sendSticker"])
        photo = sent[4][1]
        self.assertEqual(photo["photo"], "cover")
        self.assertIn("01", photo["caption"])
        self.assertIn("caption_entities", photo)
        urls = [btn["url"].split("=")[-1] for row in photo["reply_markup"]["inline_keyboard"] for btn in row]
        self.assertEqual(urls, ["q480", "q720", "q1080"])

    def test_unlabelled_or_wrong_helper_output_cannot_be_assigned_by_position(self):
        metadata = {1: "Episode 1 720p"}
        for value in ("https://t.me/LexiAnimeBot?start=a",
                      "Episode 1 720p https://t.me/Titania_RoBot?start=a",
                      "Episode 1 720p https://t.me/exampleBot?start=a",
                      "Episode 1 720p https://t.me/LexiAnimeBot?start=a https://t.me/LexiAnimeBot?start=b"):
            with self.assertRaises(RuntimeError):
                links._verified_payloads({"LexiAnimeBot": [1]}, metadata, [SimpleNamespace(id=55, message=value)])
