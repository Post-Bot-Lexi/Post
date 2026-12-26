"""Offline settings, UI, configuration isolation and delivery contract tests."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch, Mock

from bson import BSON

import bot
from core.mongo_storage import _MemoryCollection
from features import (
    anime,
    anime_autolinks as links,
    auto,
    auto_config as cfg,
    auto_settings as ui,
    change,
)
from test_private_ui import ChatHarness


from configured_installation import setUpModule

class SettingsStore(TestCase):
    def setUp(self):
        self.db = _MemoryCollection()
        dest = patch.object(anime, "_FIXED_DESTINATIONS", (-100777,))
        dest.start()
        self.addCleanup(dest.stop)
        self.base = cfg.load(self.db)["settings"]

    def test_auto_episode_apostrophe_and_season_suffix(self):
        # Old snapshots may still contain strict validation flags.
        self.base.update(require_title=True, require_season=True)
        job = {"auto_settings": self.base, "anime_name": "Mashle: Magic and Muscles",
               "parsed_details": {"season": 1, "episodes": 12}}
        for episode in range(1, 13):
            for quality in ("480", "720", "1080"):
                caption = (
                    "Title'- \n‣Mashle Magic\n"
                    f"‣Episode'- {episode} S¹\n‣Audio track'- Multi | 🤗\n"
                    f"‣Quality'- {quality}p | #Official\n༺━━━━━━━━━━━━━━༻\n[@ANIMEX_TOONS]"
                )
                item = auto._analyse_message({"caption": caption, "video": {"file_id": "v"}}, 19719, self.base)
                self.assertEqual((item["episode"], item["quality"]), (episode, quality))
                self.assertNotIn("anime_name", item)
                self.assertEqual(item["season"], 1)
                self.assertEqual(auto._validate_source_metadata(job, item), "")
        item = auto._analyse_message({"caption": "Episode 3 720p", "video": {"file_id": "v"}}, 1, self.base)
        self.assertIsNone(item["season"])
        self.assertEqual(auto._validate_source_metadata(job, item), "")
        item.update(anime_name="Old cached title", season=2)
        self.assertIn("Season mismatch", auto._validate_source_metadata(job, item))
        self.assertEqual(auto._episode_display("Episode’- 007 S¹", 7), "007")
        self.assertIsNone(auto._episode_number("Episode'- 2 S¹ / Episode 3"))
        self.assertIsNone(auto._episode_number("Episode'- S¹ 720p"))

    def test_intake_projection_omits_history_without_mutating_saved_policy(self):
        doc = cfg.load(self.db)
        cfg.save(self.db, 12, 0, doc["settings"])
        live = cfg.load(self.db)
        mock = Mock()
        mock.find_one.return_value = {k:v for k,v in live.items() if k != "history"}
        self.assertEqual(cfg.load(mock, snapshot=True)["settings"], live["settings"])
        mock.find_one.assert_called_once_with({"_id":"auto"}, {"history":0})
        self.assertTrue(cfg.load(self.db)["history"])

    def test_defaults_and_reopen(self):
        self.assertEqual(self.base["processing"], list(reversed(change._FIXED_DESTINATIONS)))
        self.assertEqual(self.base["delivery"], list(anime._FIXED_DESTINATIONS))
        self.assertEqual(self.base["helpers"], list(links.HELPER_BOTS))
        self.assertEqual(cfg.keys(self.base), ("480", "720", "1080"))
        self.assertEqual(cfg.load(self.db)["revision"], 0)
        self.assertEqual(self.db.count_documents({}), 1)
        with self.assertRaises(RuntimeError):
            cfg.load(None)
        with patch.object(self.db, "find_one", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            cfg.load(self.db)

    def test_existing_processing_order_migrates_once_without_changing_other_settings(self):
        original = dict(self.base, processing=[-100123, -100456], scan_workers=2)
        self.db.update_one({"_id": "auto"}, {"$set": {
            "settings": original, "processing_order_swapped": False,
        }})
        result = cfg.load(self.db)
        self.assertEqual(result["settings"], dict(original, processing=[-100456, -100123]))
        self.assertEqual(result["history"][0]["settings"], original)
        self.assertEqual(result["revision"], 1)
        self.assertEqual(cfg.load(self.db)["settings"], result["settings"])
        cfg.save(self.db, 1, 1, original)
        self.assertEqual(cfg.load(self.db)["settings"], original)

    def test_large_channel_ids_survive_mongo_bson_and_json_round_trips(self):
        doc = cfg.load(self.db)
        doc["settings"]["delivery"] = [-1001234567890]
        restored = BSON.encode(doc).decode()
        self.assertEqual(cfg.load(Mock(find_one=Mock(return_value=restored)))["settings"], doc["settings"])
        self.assertEqual(cfg.import_data(cfg.export_data(restored)), doc["settings"])
        for invalid in (False, True, 0, 1, -100100.0, "-100100", -(2**52)):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                cfg.validate(dict(restored["settings"], processing=[invalid]))

    def test_preserve_only_existing_overlaps_between_destination_roles(self):
        backup = change._FIXED_DESTINATIONS[1]
        for final in (backup, links.DEFAULT_LINKS_CHANNEL):
            with self.subTest(final=final), patch.object(anime, "_FIXED_DESTINATIONS", (final,)):
                db = _MemoryCollection()
                doc = BSON.encode(cfg.load(db)).decode()
                original = doc["settings"]
                cfg.save(db, 1, 0, dict(original, scan_workers=2))
                self.assertEqual(cfg.load(db)["settings"]["delivery"], [final])
                self.assertEqual(cfg.import_data(cfg.export_data(doc)), original)
                cfg.validate(dict(original, delivery=[-100777]))
                with self.assertRaisesRegex(ValueError, "separate"):
                    cfg.validate(dict(original, delivery=[change._FIXED_DESTINATIONS[0]]))
                with self.assertRaisesRegex(ValueError, "separate"):
                    cfg.validate(dict(original, processing=[-100777], delivery=[-100777]))

    def test_concurrent_writers_and_bounded_history(self):
        def write(n):
            try:
                return cfg.save(self.db, n, 0, dict(self.base, scan_batch=n))
            except ValueError:
                return 0

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(write, range(1, 8))), 1)
        for i in range(1, 14):
            cfg.save(self.db, 9, i, dict(self.base, scan_batch=i))
        record = cfg.load(self.db)
        self.assertEqual(record["revision"], 14)
        self.assertEqual(len(record["history"]), 10)
        cfg.save(self.db, 9, 14, record["history"][0]["settings"])
        self.assertEqual(cfg.load(self.db)["settings"]["scan_batch"], 12)

    def test_import_is_strict_and_excludes_secrets(self):
        doc = cfg.load(self.db)
        data = cfg.export_data(dict(doc, token="private", jobs=[{"media": "private"}]))
        self.assertNotIn(b"private", data)
        self.assertEqual(cfg.import_data(data), self.base)
        for bad in (
            data.replace(b'"schema":1', b'"schema":2'),
            data.replace(b'"schema":1', b'"schema":1,"schema":1'),
            b"{}",
            data + b"!" * cfg.MAX_BYTES,
        ):
            with self.assertRaises(ValueError):
                cfg.import_data(bad)
        for fields in [
            dict(scan_workers=5),
            dict(scan_workers=True),
            dict(unknown=3),
            dict(qualities=[]),
            dict(qualities=self.base["qualities"] * 2),
            dict(helpers=["invalid"]),
            dict(branding="mongodb://bad"),
            dict(episode_prefixes=["(x+)+"]),
            dict(processing=[]),
            dict(delivery=[1]),
            dict(links_channel=self.base["delivery"][0]),
            dict(video_caption=dict(text="Episode {episode}", entities=[], buttons=[])),
            dict(episode_heading=dict(text="{bad}", entities=[], buttons=[])),
        ]:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                cfg.save(self.db, 9, 0, dict(self.base, **fields))
        self.assertEqual(cfg.load(self.db)["revision"], 0)

    def test_auto_episode_minimum_two_digits(self):
        for raw, expected in (("1", "01"), ("9", "09"), ("10", "10"), ("100", "100"), ("007", "007")):
            self.assertEqual(auto._episode_display(f"Episode'- {raw} S¹", int(raw)), expected)
        self.assertEqual(auto._episode_display("", 4), "04")
        job = ui._sample(self.base)
        job.update(first_episode=1, first_episode_display="1")
        data = auto._caption_artifacts(job, self.base["qualities"][-1])
        for ordinal, expected in ((1, "01"), (9, "09"), (10, "10"), (100, "100")):
            video, _ = change._replace_count(data["change_caption"], data["change_entities"], ordinal)
            self.assertEqual(auto._episode_display(video, ordinal), expected)
            self.assertIn(expected, video)
            for field in ("anime", "episode"):
                text, _ = anime._replace_count_entities(data[field + "_text"], data[field + "_entities"], ordinal)
                self.assertIn(expected, text)

    def test_custom_entities_and_shared_caption_isolation(self):
        job = ui._sample(self.base)
        job["first_episode_display"] = "0395"
        job["first_episode"] = 395
        shared = auto._caption_artifacts(job)
        msg = "🎬 {title} · Episode {episode}"
        self.base["episode_heading"] = dict(
            text=msg,
            entities=[
                dict(type=kind, offset=3, length=cfg.u16(msg) - 3)
                for kind in ("bold", "italic", "underline", "spoiler", "expandable_blockquote")
            ],
            buttons=[[{"text": "Site", "url": "https://example.org"}]],
        )
        cfg.validate(self.base)
        custom = auto._caption_artifacts(job)
        text, entities = anime._replace_count_entities(
            custom["episode_text"], custom["episode_entities"], 2
        )
        self.assertEqual(text, "🎬 Example Series · Episode 0396")
        self.assertTrue(all(x["length"] == cfg.u16(text) - 3 and x["offset"] == 3 for x in entities))
        self.assertEqual(shared["change_caption"], custom["change_caption"])
        self.assertEqual(auto._caption_artifacts(dict(job, auto_settings=cfg.defaults())), shared)
        self.base["episode_heading"]["entities"][0]["offset"] = 1
        with self.assertRaises(ValueError):
            cfg.validate(self.base)

    def test_add_reorder_map_remove_and_reject_ambiguous_aliases(self):
        q = cfg.quality_row("2160", "UHD", ["uhd", "ultra hd"])
        q["helper"] = self.base["helpers"][0]
        self.base["qualities"].insert(0, q)
        self.base["qualities"].pop(1)
        cfg.validate(self.base)
        self.assertEqual(cfg.keys(self.base), ("2160", "720", "1080"))
        self.assertEqual(auto._quality("Quality: 4K [UHD]", self.base), "2160")
        self.assertIsNone(auto._quality("Quality: 2160p and 720p", self.base))
        names = {key: "https://example.org/" + key for key in cfg.keys(self.base)}
        rows = cfg.button_rows(self.base, auto._caption_fake_buttons(), names)
        self.assertEqual([len(r) for r in rows], [2, 1])
        self.assertEqual([b["url"] for row in rows for b in row], list(names.values()))
        q["aliases"].append("720p")
        with self.assertRaises(ValueError):
            cfg.validate(self.base)

    def test_filebot_association_custom_metadata(self):
        self.base.update(episode_prefixes=["chapter"], season_prefixes=["volume"])
        q = cfg.quality_row("1440")
        self.base["qualities"] = [q]
        cfg.validate(self.base)
        meta = {35: "Volume 3 Chapter 2 Quality: 1440p", 36: "Volume 3 Chapter 3 Quality: 1440p"}
        helper = self.base["helpers"][1]
        output = [
            SimpleNamespace(id=n + 10, message=f"{meta[n]} https://t.me/{helper}?start=q{n}")
            for n in (36, 35)
        ]
        results = links._verified_payloads({helper: list(meta)}, meta, output, self.base)
        self.assertEqual([p["source_id"] for p in results], [36, 35])
        with self.assertRaises(RuntimeError):
            links._verified_payloads({helper: list(meta)}, meta, output[:1] * 2, self.base)

    def test_sticker_resolution_and_bad_destinations(self):
        tg = Mock()
        for key in cfg.STICKERS:
            self.assertEqual(self.base[key], [])
            self.base[key] = {"pack":"old", "enabled":True, "position":1, "file_id":"old"}
        cfg.clear_legacy_stickers(self.base)
        self.assertTrue(all(self.base[k] == [] for k in cfg.STICKERS))
        self.base["season_sticker"] = [dict(kind="text", file_id="", text="Hello", entities=[])] * 5
        cfg.validate(self.base)
        self.base["season_sticker"].append(self.base["season_sticker"][0])
        with self.assertRaises(ValueError):
            cfg.validate(self.base)
        self.base["season_sticker"] = []
        with patch.object(anime, "_validate_target", return_value=(False, "No access", {}, None)):
            with self.assertRaisesRegex(ValueError, "No access"):
                cfg.check_resources(tg, self.base)


class SettingsUI(ChatHarness):
    def setUp(self):
        super().setUp()
        for key in ("_JOBS", "_ITEMS", "_SETTINGS"):
            self.stack.enter_context(patch.object(auto, key, _MemoryCollection()))
        self.stack.enter_context(patch.object(auto, "_STATES", {}))
        self.stack.enter_context(patch.object(anime, "_FIXED_DESTINATIONS", (-100777,)))
        self.stack.enter_context(patch.object(bot, "ADMIN_IDS", {self.uid}))

    def state(self):
        return bot._session(self.uid)

    def press(self, action):
        state = self.state()
        data = next(d for d, a in state["actions"].items() if a == action)
        self.tap(state["mid"], data)
        return data

    def open_field(self, group, key):
        self.message(10, text="/auto_settings")
        self.press("group:" + group)
        self.press("field:" + key)

    def test_navigation_all_fields_stale_callback_and_cleanup(self):
        self.message(10, text="/auto_settings")
        self.assertEqual(self.state()["mid"], 401)
        self.assertNotIn("parent", self.state()["actions"].values())
        self.assertEqual(self.calls[0][0], "sendMessage")
        self.assertTrue(
            any(10 in p.get("message_ids", []) for m, p in self.calls if m == "deleteMessages")
        )
        for group, keys in ui.GROUPS.items():
            old = self.press("group:" + group)
            stale = self.state()["actions"].copy()
            self.tap(401, old)
            self.assertEqual(stale, self.state()["actions"])
            for key in keys:
                self.press("field:" + key)
                self.assertEqual(self.state()["key"], key)
                self.press("group")
            self.press("root")
        self.assertEqual(self.last, 401)
        self.assertTrue(all(p["message_id"] == 401 for m, p in self.calls if m == "editMessageText"))

    def test_access_checked_on_command_input_and_callback(self):
        self.open_field("Processing", "scan_workers")
        self.press("input:edit")
        total = len(self.calls)
        # Telegram can deliver this old callback after the session has been cleared.
        state = self.state()
        reset = next(k for k, action in state["actions"].items() if action == "reset")
        with patch.object(bot, "ADMIN_IDS", set()):
            self.message(500, text="2")
            self.tap(state["mid"], reset)
            self.message(501, text="/auto_settings")
        self.assertEqual(len(self.calls), total)
        self.assertEqual(cfg.load(auto._SETTINGS)["revision"], 0)

    def test_parent_menu_back(self):
        self.message(10, text="/settings")
        self.tap(401, "as:open", text="BOT SETTINGS")
        self.assertTrue(self.state()["parent"])
        self.press("parent")
        self.assertNotIn("flow", self.state())
        self.assertEqual(self.last, 401)
        self.assertIn("BOT SETTINGS", self.calls[-1][1]["text"])

    def test_draft_save_reset_restore_and_stale_save(self):
        self.open_field("Processing", "scan_workers")
        self.press("input:edit")
        self.message(500, text="2")
        self.assertEqual(cfg.load(auto._SETTINGS)["revision"], 0)
        self.assertEqual(self.state()["screen"], "review")
        self.press("save")
        doc = cfg.load(auto._SETTINGS)
        self.assertEqual(doc["settings"]["scan_workers"], 2)
        self.press("reset_all")
        self.assertEqual(cfg.load(auto._SETTINGS)["revision"], 1)
        with patch.object(cfg, "check_resources"):
            self.press("save")
            self.assertEqual(cfg.load(auto._SETTINGS)["settings"]["scan_workers"], 4)
            self.press("backup")
            self.press("restore:1")
            cfg.save(auto._SETTINGS, self.uid, 2, dict(doc["settings"], scan_workers=3))
            self.press("save")
        self.assertEqual(cfg.load(auto._SETTINGS)["settings"]["scan_workers"], 3)

    def test_preview_reuse_and_forwarded_template(self):
        self.open_field("Post Templates", "episode_heading")
        self.press("input:edit")
        self.message(
            500,
            text="Episode {episode}",
            entities=[dict(type="bold", offset=0, length=17)],
            forward_origin={"type": "channel"},
        )
        self.press("preview")
        self.press("preview")
        previews = [p for m, p in self.calls if m == "sendMessage" and p["text"] == "Episode 01"]
        self.assertEqual(len(previews), 1)
        self.assertEqual(previews[0]["chat_id"], self.uid)
        self.assertEqual(previews[0]["entities"], [dict(type="bold", offset=0, length=10)])
        self.press("save")
        self.assertEqual(
            cfg.load(auto._SETTINGS)["settings"]["episode_heading"]["text"], "Episode {episode}"
        )

    def test_picker_rejects_stale_id_and_preserves_panel(self):
        self.open_field("Destinations", "delivery")
        self.press("pick:0")
        self.assertEqual(self.calls[-1][1]["text"], bot.PICKER_TEXT)
        self.message(510, chat_shared={"request_id": -1, "chat_id": -1004321})
        self.assertEqual(self.state()["screen"], "field")
        req = self.state()["request_ids"]["channel"]
        selection = {"request_id": req, "chat_id": -1004321}
        with patch.object(anime, "_validate_target", return_value=(False, "No access", {}, None)):
            self.message(511, chat_shared=selection)
        self.assertIn(self.uid, bot.PICKER_ANCHORS)
        with patch.object(anime, "_validate_target", return_value=(True, "", {"type": "channel"}, 7)):
            self.message(512, chat_shared=selection)
        self.assertEqual(self.state()["draft"]["delivery"], [-1004321])
        self.assertNotIn(self.uid, bot.PICKER_ANCHORS)
        self.assertEqual(self.state()["mid"], 401)
        self.press("discard")
        self.assertEqual(cfg.load(auto._SETTINGS)["settings"]["delivery"], [-100777])

    def test_repeat_auto_restarts_only_unfinished_input(self):
        self.message(1, text="/auto")
        for i, step in enumerate(("first", "last", "details")):
            mid = 10 + i * 10
            if i:
                self.forward(mid, 15)
            if i == 2:
                self.forward(mid + 1, 18)
            old = auto._load_job(self.uid)
            self.assertEqual(old["step"], step)
            self.calls.clear()
            self.message(mid + 2, text="/auto")
            # A previous forward may finish asynchronous cleanup during this command.
            sends = [(n, p) for n, (m, p) in enumerate(self.calls) if m == "sendMessage"]
            (sent_at, prompt), = sends
            self.assertIn("STEP 1/3", prompt["text"])
            for target in (old["panel_message_id"], mid + 2):
                deletions = [n for n, (m, p) in enumerate(self.calls)
                             if m in ("deleteMessage", "deleteMessages")
                             and target in p.get("message_ids", [p.get("message_id")])]
                self.assertTrue(deletions and min(deletions) > sent_at, (target, self.calls))
            self.assertNotIn("RECOVERY", str(self.calls))
            self.assertNotIn("saved Auto tasks", str(self.calls))
            fresh, = auto._active_jobs(self.uid)
            self.assertEqual(fresh["step"], "first")
            self.assertNotEqual(fresh["panel_message_id"], old["panel_message_id"])
            self.assertFalse({"first_id", "last_id", "source_chat_id"} & fresh.keys())

    def test_auto_startup_only_recovers_previous_boot_draft(self):
        self.message(1, text="/auto")
        self.forward(2, 15)
        tg = Mock(return_value={"ok": True, "result": {"message_id": 401}})
        auto.recover_pending(tg, bot.is_admin, {self.uid})
        tg.assert_not_called()
        auto._STATES.clear()
        with patch.object(auto, "_DRAFT_BOOT", "next-worker"):
            auto.recover_pending(tg, bot.is_admin, {self.uid})
        self.assertIn("AUTO · RECOVERY", str(tg.call_args))
        self.assertEqual(auto._load_job(self.uid)["first_id"], 15)

    def test_auto_failed_fresh_prompt_preserves_range(self):
        self.message(1, text="/auto")
        self.forward(2, 15)
        before = auto._load_job(self.uid)
        tg = Mock(return_value={"ok": False})
        auto.handle_message({"chat": {"type": "private", "id": self.uid},
                             "from": {"id": self.uid}, "message_id": 3, "text": "/auto"},
                            tg, bot.is_admin, {self.uid})
        self.assertEqual(auto._load_job(self.uid), before)
        self.assertEqual(tg.call_count, 1)

    def test_auto_repeat_keeps_queued_task_and_resets_only_next_range(self):
        self.message(1, text="/auto")
        self.forward(2, 3)
        self.forward(3, 5)
        self.message(4, caption="Sample\nSeason: 01\nEpisodes: 12\nQuality: Multi Quality",
                     photo=[{"file_id": "test"}])
        self.message(5, text="/auto")
        queued, = auto._active_jobs(self.uid)
        self.assertEqual(queued["step"], "queued")
        self.forward(6, 20)
        self.message(7, text="/auto")
        first, draft = auto._active_jobs(self.uid)
        self.assertEqual(first, queued)
        self.assertEqual((draft["step"], draft["queue_index"]), ("first", 2))
        self.assertNotIn("RECOVERY", str(self.calls))

    def test_queues_store_independent_snapshots_across_recovery(self):
        details = "Sample\nSeason: 01\nEpisodes: 12\nQuality: Multi Quality"
        with patch.object(
            auto, "_validate_configuration", return_value={"sticker_one": "s", "sticker_two": "e"}
        ):
            self.message(1, text="/auto")
            for i in (2, 10):
                self.forward(i, 3)
                self.forward(i + 1, 5)
                self.message(i + 2, caption=details, photo=[{"file_id": "test"}])
                if i == 2:
                    doc = cfg.load(auto._SETTINGS)
                    cfg.save(auto._SETTINGS, self.uid, 0, dict(doc["settings"], scan_batch=23))
        tasks = auto._active_jobs(self.uid)
        self.assertEqual([j["settings_revision"] for j in tasks], [0, 1])
        self.assertEqual([j["auto_settings"]["scan_batch"] for j in tasks], [16, 23])
        self.assertFalse(
            {401, 402} & {mid for m, p in self.calls if m == "deleteMessages" for mid in p["message_ids"]}
        )
        auto._STATES.clear()
        auto.recover_pending(bot.tg, bot.is_admin, bot.ADMIN_IDS)
        self.assertEqual(auto._load_job(self.uid)["auto_settings"]["scan_batch"], 23)
        self.assertTrue(all(task["details_payload"]["caption"] == details for task in tasks))
        self.message(100, text="/auto_settings")
        self.assertEqual(auto._active_jobs(self.uid), [])
        self.assertEqual(cfg.load(auto._SETTINGS)["revision"], 1)

    def test_media_and_sticker_previews_are_private_drafts(self):
        self.open_field("Media", "video_cover")
        self.press("input:edit")
        self.message(
            500,
            photo=[
                {"file_id": "small", "width": 20, "height": 20},
                {"file_id": "largest", "width": 40, "height": 40},
            ],
        )
        self.press("preview")
        self.assertEqual(self.calls[-1][1]["photo"], "largest")
        self.assertEqual(self.calls[-1][1]["chat_id"], self.uid)
        self.press("discard")
        self.assertIsNone(cfg.load(auto._SETTINGS)["settings"]["video_cover"])
        self.press("group")
        self.press("root")
        self.press("group:Post Extras")
        self.press("field:season_sticker")
        self.press("input:edit")
        self.message(520, sticker={"file_id": "sticker"})
        self.press("preview")
        self.press("preview")
        self.assertEqual([p["chat_id"] for m, p in self.calls if m == "sendSticker"], [self.uid])
        self.assertEqual(cfg.load(auto._SETTINGS)["revision"], 0)

    def test_quality_edit_moves_only_after_save(self):
        self.open_field("Quality", "qualities")
        self.press("input:add_quality")
        self.message(500, text="2160")
        self.press("save")
        self.press("group:Quality")
        self.press("field:qualities")
        self.press("quality:3")
        self.press("move:-1")
        self.assertEqual(cfg.keys(cfg.load(auto._SETTINGS)["settings"])[-1], "2160")
        self.press("save")
        self.assertEqual(cfg.keys(cfg.load(auto._SETTINGS)["settings"])[-1], "1080")

    def test_release_information_requires_a_real_commit(self):
        self.message(10, text="/auto_settings")
        with patch.dict("os.environ", RENDER_GIT_COMMIT="invalid-secret"):
            self.press("view")
            self.assertNotIn("invalid-secret", self.calls[-1][1]["text"])
            self.assertIn("Python", self.calls[-1][1]["text"])

    def test_obsolete_preview_retired_after_successful_edit_without_queue(self):
        self.open_field("Post Templates", "poster_caption")
        self.press("preview")
        preview_id = self.state()["preview"]["message_ids"][0]
        panel_id = self.state()["mid"]
        self.assertNotEqual(panel_id, preview_id)
        self.calls.clear()
        with patch.object(bot, "_schedule_private_transient_cleanup") as schedule:
            self.press("group")
            schedule.assert_not_called()
        self.assertEqual(self.calls[0][0], "editMessageText")
        self.assertNotIn("_cleanup_after_edit", self.calls[0][1])
        self.assertEqual(self.calls[0][1]["message_id"], panel_id)
        self.assertEqual(self.calls[1], ("deleteMessages", {"chat_id": self.uid, "message_ids": [preview_id]}))
        self.assertEqual(self.state()["mid"], panel_id)
