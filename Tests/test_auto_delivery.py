import unittest
from types import SimpleNamespace
from unittest.mock import patch, Mock

import bot
from core.mongo_storage import _MemoryCollection
from features import anime, auto, anime_autolinks as links


from configured_installation import setUpModule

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

    def setup_reset(self):
        self.video = {"video": {"file_id": "v", "file_unique_id": "same"}, "caption": "Episode 1 480p"}
        auto._store_source(self.job, auto._analyse_message(self.video, 20265))
        self.sent = auto._processed_key("a", 20265, -1001)
        self.pending = auto._processed_key("a", 20265, -1002)
        auto._mark_processed(self.job, -1001, 20265, 70, "480")
        auto._claim(self.job, self.pending, "processed")
        auto._save_job(self.job, step="delivery_uncertain")
        self.tg = Mock(return_value={"ok": True, "result": {"message_id": 10}})
        auto.recover_pending(self.tg, lambda u: True, {44})

    def tap_check(self, index=0, data=None):
        data = data or self.tg.call_args.args[1]["reply_markup"]["inline_keyboard"][index][0]["callback_data"]
        auto.handle_callback({"from": {"id": 44}, "data": data,
                              "message": {"chat": {"type": "private", "id": 44}, "message_id": 10}},
                             self.tg, lambda u: True, {44})
        return data

    def test_stale_not_posted_reopens_confirmation_from_database(self):
        self.setup_reset()
        auto._STATES.clear()
        with patch.object(auto, "_start_worker") as start:
            self.tap_check(data="auto:absent:oldtoken:a")
            start.assert_not_called()
            self.assertIn("Confirmed Missing", str(self.tg.call_args))
            auto._STATES.clear()
            self.tap_check()
            start.assert_called_once()

    def test_details_survive_deleted_input(self):
        for kind in ("photo", "document"):
            post = {"caption": "Series", "caption_entities": [{"type": "bold", "offset": 0, "length": 6}],
                    kind: [{"file_id": "image"}] if kind == "photo" else {"file_id": "image"}}
            self.job["details_payload"] = auto._details_payload(post, "image")
            self.assertTrue(auto._save_job(self.job))
            tg = Mock(return_value={"ok": True, "result": {"message_id": 99}})
            dest = -1001 if kind == "photo" else -1002
            auto._deliver_details_copy(tg, auto._load_job(44), dest)
            method, body = tg.call_args_list[0].args
            self.assertEqual(method, "send" + kind.title())
            self.assertEqual(body[kind], "image")
            self.assertEqual(body["caption_entities"], post["caption_entities"])

    def test_reset_retry_only_pending_destination_once(self):
        self.setup_reset()
        with patch.object(auto, "_start_worker") as start:
            self.tap_check(1)
            start.assert_not_called()
            token = self.tap_check()
            self.tap_check(data=token)
            start.assert_called_once()
        self.assertFalse(auto._claim(self.job, self.sent, "processed"))
        self.assertTrue(auto._claim(self.job, self.pending, "processed"))
        with self.assertRaises(auto._AutoUncertainDelivery):
            auto._claim(self.job, self.pending, "processed")

    def test_reset_proof_validates_existing_post(self):
        self.setup_reset()
        self.tap_check()
        msg = {"chat": {"id": 44, "type": "private"}, "from": {"id": 44},
               "forward_origin": {"type": "channel", "chat": {"id": -1002}, "message_id": 88}}
        with patch.object(auto, "_start_worker") as start, patch.object(
                auto.change, "_inspect_change_source_message",
                side_effect=[(dict(self.video, caption="Episode 2 480p"), None), (self.video, None)]):
            auto.handle_message(msg, self.tg, lambda u: True, {44})
            start.assert_not_called()
            auto.handle_message(msg, self.tg, lambda u: True, {44})
            start.assert_called_once()
        self.assertEqual(auto._get_item("a", self.pending)["destination_message_id"], 88)
        self.assertFalse(auto._claim(self.job, self.pending, "processed"))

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
                    "kind": "link", "url": f"https://t.me/OneFileBot?start=e{episode}q{quality}"})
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
                           buttons=[[SimpleNamespace(url=f"https://t.me/OneFileBot?start=q{quality}")]]))
            auto._put_item("a", f"processed-{mid}", {"kind": "processed", "destination_id": -1001,
                           "episode": 1, "quality": quality, "destination_message_id": mid})
        batch = links._verified_payloads({"OneFileBot": list(metadata)}, metadata, outputs[::-1])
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
        for value in ("https://t.me/OneFileBot?start=a",
                      "Episode 1 720p https://t.me/ThreeFileBot?start=a",
                      "Episode 1 720p https://t.me/exampleBot?start=a",
                      "Episode 1 720p https://t.me/OneFileBot?start=a https://t.me/OneFileBot?start=b"):
            with self.assertRaises(RuntimeError):
                links._verified_payloads({"OneFileBot": [1]}, metadata, [SimpleNamespace(id=55, message=value)])


class LinkRecoveryTests(unittest.TestCase):
    def post(self, mid, token="abc", quality=480):
        return SimpleNamespace(id=mid, message=f"Episode 1 {quality}p https://t.me/OneFileBot?start={token}")

    def test_duplicate_and_conflicting_outputs(self):
        alloc = {"OneFileBot": [101, 102]}
        metadata = {101: "Episode 1 480p", 102: "Episode 1 720p"}
        pair = [self.post(41), self.post(42)]
        with self.assertRaisesRegex(RuntimeError, "720"):
            links._verified_payloads(alloc, metadata, pair)
        with self.assertRaisesRegex(RuntimeError, "conflicting"):
            links._verified_payloads(alloc, metadata, pair + [self.post(43, "other")])
        with self.assertRaisesRegex(RuntimeError, "reused"):
            links._verified_payloads(alloc, metadata, pair + [self.post(43, quality=720)])

    def test_recheck_never_contacts_helpers(self):
        import asyncio
        post = self.post

        class Reader:
            async def get_entity(self, chat):
                return chat

            async def get_messages(self, chat, ids):
                return [SimpleNamespace(id=i, message="Episode 1 480p", media=True, action=None) for i in ids]

            async def iter_messages(self, chat, **kw):
                self.query = chat, kw
                yield post(41)
                yield post(42)

        for allocation in (None, {"OneFileBot": [101]}):
            client, saved = Reader(), []
            cfg = auto.policy.defaults()
            cfg.update(helpers=["OneFileBot"], _recheck={"bounds": [41, 42], "allocation": allocation})
            result = asyncio.run(links._run(client, -3, 101, 101, -4, lambda t: None,
                                            saved.append, exact_ids=[101], cfg=cfg))
            self.assertEqual(client.query, (-4, dict(min_id=40, max_id=43, reverse=True)))
            self.assertEqual(result[4], [41])
            self.assertEqual([p["source_id"] for p in saved], [101])
