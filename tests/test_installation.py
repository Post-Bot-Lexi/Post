import os
from unittest.mock import patch

import bot
from core.mongo_storage import _MemoryCollection
from features import anime, auto, auto_config, change, ongoing, owner_settings as setup, scan
from test_private_ui import ChatHarness


class Installation(ChatHarness):
    def setUp(self):
        super().setUp()
        original = dict(setup.current(bot), verified=dict(setup._VERIFIED), chat_names=dict(setup._NAMES))
        self.addCleanup(setup.apply, bot, original)
        self.stack.enter_context(patch.object(setup, "_STORE", _MemoryCollection()))
        self.stack.enter_context(patch.object(setup, "_FAILURES", {}))
        self.stack.enter_context(patch.object(auto, "_SETTINGS", _MemoryCollection()))
        self.stack.enter_context(patch.object(ongoing, "_SETTINGS_COLLECTION", _MemoryCollection()))
        self.stack.enter_context(patch.object(ongoing, "_STATES", {}))
        self.stack.enter_context(patch.object(scan, "_STATES", {}))

    def test_hidden_settings_and_owner_actions(self):
        visible = {k for k, v in bot.BOT_COMMANDS}
        self.assertFalse(any(k.endswith("settings") for k in visible))
        self.assertFalse(visible & {"export", "replace_links"})
        self.assertEqual(bot.BOT_COMMANDS[0], ("start", "Hᴇʟʟᴏ Wᴏʀʟᴅ ✨"))
        self.assertTrue(set(setup.SETTINGS) <= bot.OWNER_COMMANDS)
        self.assertTrue(setup.PROTECTED <= bot.OWNER_COMMANDS)
        with patch.object(bot, "_export_database_data") as export, patch.dict(os.environ, OWNER_ACTION_PASSWORD="test-only"):
            self.tap(400, "settings_feature:export")
            self.tap(400, "admin_feature:scan")
            self.message(1, text="/export")
            self.message(2, text="wrong")
            export.assert_not_called()
            self.message(3, text="test-only")
            export.assert_called_once_with(self.uid, self.uid)
            self.assertNotIn(self.uid, scan._STATES)
            self.message(4, text="/replace_links")
            self.assertNotIn(self.uid, scan._STATES)
            self.message(5, text="test-only")
            self.assertIn(self.uid, scan._STATES)
            for mid in (2, 3, 5):
                self.assertTrue(any(m == "deleteMessage" and p["message_id"] == mid for m,p in self.calls))
            self.assertNotIn("test-only", str(self.calls))

    def test_password_expiry_and_cancel(self):
        with patch.object(bot, "_export_database_data") as export, patch.dict(os.environ, OWNER_ACTION_PASSWORD="test-only"):
            self.message(10, text="/export")
            bot._set_session(self.uid, dict(bot._session(self.uid), deadline=0))
            self.message(11, text="test-only")
            self.message(12, text="/export")
            self.message(13, text="/cancel")
            self.message(14, text="test-only")
            export.assert_not_called()

    def test_settings_back_dismisses_chat_picker_after_session_reset(self):
        self.message(1, text="/change_settings")
        self.tap(401, "cfg:edit:change:change_chats")
        anchor = bot.PICKER_ANCHORS[self.uid]
        self.calls.clear()
        self.tap(401, "cfg:open:change")
        self.assertNotIn(self.uid, bot.PICKER_ANCHORS)
        self.assertTrue(any(p.get("reply_markup", {}).get("remove_keyboard") for _, p in self.calls))
        self.assertTrue(any(m == "deleteMessage" and p["message_id"] == anchor for m, p in self.calls))

    def test_mongo_save_reopen_and_permission_check(self):
        self.message(1, text="/post_settings")
        self.tap(401, "cfg:edit:post:post_chat")
        with patch.object(anime, "_validate_target", return_value=(False,"No access",{},None)):
            self.message(2, chat_shared=dict(request_id=bot._session(self.uid)["request_ids"]["channel"], chat_id=-1001234567890))
        self.assertIsNone(setup._STORE.find_one({}))
        with patch.object(anime, "_validate_target", return_value=(True,"",{"type":"channel"},7)):
            self.message(3, chat_shared=dict(request_id=bot._session(self.uid)["request_ids"]["channel"], chat_id=-1001234567890))
        self.assertEqual(bot.new_draft(self.uid)["target"], "-1001234567890")
        bot._POST_DEFAULT = ""
        setup.configure(bot, {k: setup._STORE for k in ("settings","feature_settings","auto_settings","ongoing_settings")})
        self.assertEqual(bot.new_draft(self.uid)["target"], "-1001234567890")
        self.tap(401, "cfg:remove:post:post_chat:-1001234567890")
        self.assertEqual(bot.new_draft(self.uid)["targets"], [])

    def test_first_time_auto_and_settings_menu(self):
        setup.apply(bot, dict(change_chats=[], anime_chats=[], helpers=[], links_chat=0, audio="", branding=""))
        self.message(1, text="/auto_settings")
        self.assertIn("cfg:edit:auto:helpers", str(self.calls))
        for key, value in dict(change_chats=[-10010, -10011], anime_chats=[-10012], helpers=["SampleFileBot"],
                               links_chat=-10013, audio="Dual", branding="@Example").items():
            setup.save(bot, key, value)
        cfg = auto_config.load(auto._SETTINGS)["settings"]
        auto_config.validate(cfg)
        self.assertEqual(cfg["processing"], [-10011, -10010])
        self.assertEqual(cfg["delivery"], [-10012])
        auto_config.save(auto._SETTINGS, self.uid, 0, cfg)
        setup.save(bot, "change_chats", [-10014])
        self.assertEqual(auto_config.load(auto._SETTINGS)["settings"], cfg)
        self.message(2, text="/settings")
        self.tap(self.last, "as:open", text="BOT SETTINGS")
        self.assertEqual(bot._session(self.uid)["flow"], "auto_settings")

    def test_ongoing_template_can_be_set_in_owner_panel(self):
        self.message(1, text="/ong_settings")
        self.tap(self.last, "ongoing:template")
        self.message(2, text="{ong_name}", entities=[dict(type="bold", offset=0, length=10)])
        self.assertEqual(ongoing._load_settings(self.uid)["template"]["text"], "{ong_name}")
        panel = ongoing._STATES[self.uid]["destination_prompt_id"]
        self.tap(panel, "ongoing:template")
        self.tap(panel, "ongoing:template:remove")
        self.assertNotIn("template", ongoing._load_settings(self.uid))

    def test_first_change_does_not_create_empty_task(self):
        with patch.object(change, "_FIXED_DESTINATIONS", ()):
            self.message(1, text="/change")
            self.assertIn("cfg:edit:change:change_chats", str(self.calls))
            self.assertNotIn(self.uid, change._STATES)

    def test_switching_features_invalidates_old_settings_and_password(self):
        self.message(1, text="/change_settings")
        self.tap(self.last, "cfg:edit:change:change_chats")
        self.message(2, text="/start")
        self.message(3, text="-1001234512345")
        self.assertIsNone(setup._STORE.find_one({}))
        self.message(4, text="/export")
        self.message(5, text="/settings")
        self.assertNotEqual(bot._session(self.uid).get("flow"), "password")

    def test_configured_installation_requires_mtproto_for_auto_and_anime(self):
        setup.apply(bot, dict(change_chats=[-10011], anime_chats=[-10012],
                              links_chat=-10013, helpers=["TestFileBot"], audio="Dual", branding="@Example"))
        with patch.object(setup, "mt_ready", return_value=False):
            for feature in ("/auto", "/anime"):
                self.calls.clear()
                self.message(1, text=feature)
                self.assertIn("cfg:verify:mtproto", str(self.calls))

    def test_setup_hidden_from_non_owner(self):
        with patch.object(bot, "ADMIN_IDS", set()):
            self.message(1, text="/caption_settings")
            self.tap(401, "cfg:toggle:edit")
            self.message(2, text="/export")
        self.assertEqual(self.calls, [])

    def test_admin_requires_password_and_menu_is_clean(self):
        self.message(1, text="/add_admin")
        self.assertEqual(bot._session(self.uid)["flow"], "password")
        rows = str(setup.rows(bot))
        self.assertNotIn("settings", rows)
        self.assertNotIn("add_admin", rows)
        self.assertFalse({"reset","stop","extract","commands","add_admin"} & dict(bot.BOT_COMMANDS).keys())

    def test_forwarded_chat_and_three_optional_defaults(self):
        setup.apply(bot, dict(post_chat=[]))
        with patch.object(anime, "_validate_target", return_value=(True,"",{"type":"channel"},7)):
            self.message(1, text="/post_settings")
            self.tap(401, "cfg:edit:post:post_chat")
            self.forward(2, 11)
            self.assertFalse(bot._POST_DEFAULT)
            with patch("features.destination_picker.can_manage", return_value=True):
                self.forward(3, 11)
            self.assertEqual(bot._POST_DEFAULT, [-10019])
            for chat in [-10021,-10022]:
                self.tap(401, "cfg:edit:post:post_chat")
                self.message(6, chat_shared=dict(request_id=bot._session(self.uid)["request_ids"]["channel"], chat_id=chat))
            self.assertEqual(len(bot.new_draft(self.uid)["targets"]), 3)
            self.tap(401, "cfg:edit:post:post_chat")
            self.message(7, chat_shared=dict(request_id=bot._session(self.uid)["request_ids"]["channel"], chat_id=-10023))
            self.assertEqual(bot._POST_DEFAULT, [-10019,-10021,-10022])

    def test_legacy_settings_copy_only_once(self):
        db = {k: _MemoryCollection() for k in ("settings","feature_settings","auto_settings","ongoing_settings")}
        for collection, key in (("feature_settings","installation"), ("auto_settings","auto"), ("ongoing_settings","ongoing:shared")):
            db[collection].update_one({"_id":key}, {"$set":{"marker": "old"}}, upsert=True)
        setup.configure(bot, db)
        db["settings"].update_one({"_id":"auto"}, {"$set":{"marker":"new"}})
        setup.configure(bot, db)
        self.assertEqual(db["settings"].find_one({"_id":"auto"})["marker"], "new")
        self.assertEqual(db["auto_settings"].find_one({"_id":"auto"})["marker"], "old")
        self.assertEqual(db["settings"].find_one({"_id":"ongoing:shared"})["marker"], "old")

    def test_button_layout_survives_caption_url_changes(self):
        message = {"reply_markup":{"inline_keyboard":[[{"text":"One","url":"https://example.org"}],
            [{"text":"Copy","copy_text":{"text":"Exact"}}]]}}
        setup.save(bot, "fake_rows", setup.keyboard_from_post(bot, message))
        setup.save(bot, "button_url", "https://example.com")
        rows = setup.current(bot)["fake_rows"]
        self.assertEqual(rows[0][0]["url"], "https://example.org")
        self.assertEqual(rows[1][0]["copy_text"]["text"], "Exact")

    def test_reconnect_only_from_current_task_panel(self):
        state = dict(animeT_process=True, animeT_process_message_id=414, queue_control_panel_id=410,
                     mt_reconnect=True, step="auto_error", mt_progress={"counts":{"DemoBot":3}})
        with patch.dict(anime._STATES, {self.uid:state}), patch.object(anime, "_persist_state", return_value=True), \
                patch.object(setup,"mt_ready",return_value=True), patch.object(anime,"_anime_queue_recover_active",return_value=True) as recover:
            anime._reconnect_prompt(self.telegram, self.uid, state)
            def tap(mid):
                anime.handle_callback({"from":{"id":self.uid}, "data":"anime:auto:reconnect",
                    "message":{"chat":self.chat, "message_id":mid}}, self.telegram, lambda uid: True, {self.uid})
            tap(410)
            recover.assert_not_called()
            tap(414)
            tap(414)
            recover.assert_called_once()
            self.assertEqual(state["mt_progress"]["counts"]["DemoBot"], 3)
            self.assertEqual(state["step"], "auto_generating")

    def test_auto_reconnect_uses_saved_step(self):
        job = dict(uid=self.uid, job_id="sample", step="mt_reconnect", mt_resume="filebots_ready",
                   panel_message_id=420, mt_progress={"counts":{"DemoBot":2}})
        def save(target, **changes):
            target.update(changes)
            return True
        with patch.object(auto,"_load_job",return_value=job), patch.object(auto,"_save_job",side_effect=save), \
                patch.object(setup,"mt_ready",return_value=True), patch.object(setup,"verify_account",return_value="1"), \
                patch.object(auto, "_start_worker") as start:
            auto.handle_callback({"from":{"id":self.uid}, "data":"auto:reconnect:sample",
                "message":{"chat":self.chat, "message_id":420}}, self.telegram, lambda uid:True, {self.uid})
            start.assert_called_once()
            self.assertEqual(job["step"], "filebots_ready")
            self.assertEqual(job["mt_progress"]["counts"]["DemoBot"], 2)

    def test_service_pass_only_bypasses_prompt_for_owners(self):
        for panel in (setup.rows(bot), setup.rows(bot, settings=True)):
            self.assertFalse({"settings","users","nonuser_message","admin_feature:drafts"} &
                             {b["callback_data"] for row in panel for b in row})
        self.assertNotIn("admin_feature:details", str(setup.rows(bot)))
        with patch.object(bot, "users_menu") as menu, patch.dict(os.environ, PASS="wrong"), \
                patch.object(setup, "default_password_matches", side_effect=lambda value: value == b"matching"):
            self.message(10, text="/access_settings")
            self.assertEqual(bot._session(self.uid)["flow"], "password")
            self.tap(self.last, "users")
            self.tap(self.last, "cfg:open:access")
            menu.assert_not_called()
            os.environ["PASS"] = "matching"
            with patch.object(bot, "ADMIN_IDS", set()):
                self.message(11, text="/access_settings")
            menu.assert_not_called()
            self.message(12, text="/access_settings")
            menu.assert_called_once_with(self.uid)
            self.message(13, text="/start")
            self.tap(self.last, "public_toggle")
            self.assertNotIn(self.uid, setup._GRANTS)

    def test_access_message_keeps_clickable_link_without_preview(self):
        with patch.object(bot, "_setting", return_value=None), patch.object(bot, "tg") as send:
            text, entities = bot._nonuser_message_payload()
            bot._send_nonuser_message(self.uid)
            send.assert_called_once_with("sendMessage", {
                "chat_id": self.uid, "text": text, "entities": entities,
                "link_preview_options": {"is_disabled": True},
            })

    def test_default_access_message(self):
        with patch.object(bot, "_setting", return_value=None):
            text, entities = bot._nonuser_message_payload()
        self.assertEqual(len(text.splitlines()), 3)
        self.assertIn("Dᴇᴠᴇʟᴏᴘᴇʀ.", text)
        self.assertEqual({item["type"] for item in entities}, {"bold", "text_link"})
        self.assertEqual(entities[1]["url"], "https://t.me/lexxiowner")
        self.assertEqual(text[entities[0]["offset"]:], "Lexi")

    def test_settings_do_not_launch_features_or_toggle_visibility(self):
        self.message(1, text="/settings")
        for page in setup.SETTINGS_PAGES:
            with self.subTest(page=page):
                self.calls.clear()
                self.tap(401, "as:open" if page == "auto" else "cfg:open:" + page, text="BOT SETTINGS")
                controls = [button.get("callback_data", "") for method, payload in self.calls
                            for row in payload.get("reply_markup", {}).get("inline_keyboard", [])
                            for button in row]
                self.assertTrue(controls)
                self.assertFalse(any(data.startswith(("cfg:toggle:", "admin_feature:"))
                                     or data in {"post", "font"} for data in controls))

    def test_retired_settings_return_to_settings_without_changing_start_or_locks(self):
        start = bot.root_menu_rows()
        controls = {button["callback_data"] for row in start for button in row}
        self.assertTrue({"admin_feature:edit", "admin_feature:copy", "admin_feature:replace_media",
                         "admin_feature:allpromo", "font"} <= controls)
        self.assertNotIn("admin_feature:details", controls)
        visible = dict(bot.BOT_COMMANDS)
        self.assertIn("details", visible)
        self.assertIn("edit", visible)
        self.assertNotIn("settings", visible)
        self.assertNotIn("/settings", setup.PROTECTED)
        self.assertFalse(setup.PROTECTED.intersection("/" + cmd for cmd in visible))
        self.message(1, text="/settings")
        for data in ("cfg:open:edit", "cfg:open:copy", "cfg:toggle:post"):
            self.calls.clear()
            self.tap(401, data)
            self.assertIn("cfg:open:post", str(self.calls))
            self.assertNotIn("admin_feature:", str(self.calls))
        self.assertEqual(bot.root_menu_rows(), start)
        self.assertIsNone(setup._STORE.find_one({}))

    def test_existing_session_and_new_login_are_separate(self):
        with patch.dict(os.environ, API_ID="7", API_HASH="example-hash", MT_SESSION="demo-session"), \
                patch.object(setup, "verify_account", return_value="42") as check:
            self.message(1, text="/mtproto_settings")
            self.assertIn("cfg:verify:mtproto", str(self.calls))
            self.tap(401, "cfg:new:mtproto")
            self.assertIn("scripts.mtproto_auth", str(self.calls))
            check.assert_not_called()
            self.tap(401, "cfg:open:mtproto")
            self.tap(401, "cfg:verify:mtproto")
            check.assert_awaited_once()
            self.assertTrue(setup.connected())
            for secret in ("demo-session", "example-hash"):
                self.assertNotIn(secret, str(self.calls) + str(setup._STORE.find_one({})))

    def test_missing_session_shows_setup_without_attempting_login(self):
        with patch.dict(os.environ, MT_SESSION=""), patch.object(setup, "verify_account") as check:
            self.message(1, text="/mtproto_settings")
            self.tap(401, "cfg:verify:mtproto")
            self.assertIn("Telethon StringSession", str(self.calls))
            check.assert_not_called()

    def test_local_existing_session_never_requests_a_code_or_prints_the_key(self):
        import asyncio
        from scripts import mtproto_auth
        from unittest.mock import AsyncMock
        client = AsyncMock()
        with patch.dict(os.environ, API_ID="7", API_HASH="example-hash", MT_SESSION="demo-session"), \
                patch.object(mtproto_auth, "StringSession") as session, \
                patch.object(mtproto_auth, "TelegramClient", return_value=client), \
                patch("builtins.input", side_effect=AssertionError), patch("builtins.print") as output:
            for authorized in (True, False):
                client.is_user_authorized.return_value = authorized
                if authorized:
                    asyncio.run(mtproto_auth.main(existing=True))
                else:
                    with self.assertRaises(SystemExit):
                        asyncio.run(mtproto_auth.main(existing=True))
            session.assert_called_with("demo-session")
            client.send_code_request.assert_not_called()
            client.sign_in.assert_not_called()
            self.assertNotIn("demo-session", str(output.call_args_list))
            self.assertEqual(client.disconnect.await_count, 2)

    def test_auto_menu_preserves_previously_shared_backup(self):
        setup.apply(bot, dict(change_chats=[-10011, -10012], anime_chats=[-10012],
                              links_chat=-10013, helpers=["TestFileBot"], audio="Dual", branding="@Example"))
        initial = auto_config.load(auto._SETTINGS)
        auto_config.save(auto._SETTINGS, self.uid, 0, initial["settings"])
        setup.apply(bot, dict(change_chats=[], anime_chats=[], links_chat=0, helpers=[]))
        self.message(1, text="/settings")
        self.tap(401, "as:open", text="BOT SETTINGS")
        state = bot._session(self.uid)
        self.assertEqual(state["flow"], "auto_settings")
        self.assertEqual(state["saved"], initial["settings"])
        with self.assertRaisesRegex(ValueError, "separate"):
            auto_config.save(auto._SETTINGS, self.uid, 1, dict(state["saved"], delivery=[-10011]))
        auto_config.save(auto._SETTINGS, self.uid, 1, dict(state["saved"], scan_workers=2))
        self.assertEqual(auto_config.load(auto._SETTINGS)["settings"]["delivery"], [-10012])

    def test_invalid_auto_setting_can_be_repaired_without_reset(self):
        setup.apply(bot, dict(change_chats=[-10011], anime_chats=[-10012], links_chat=-10013,
                              helpers=["TestFileBot"], audio="Dual", branding="@Example"))
        initial = auto_config.load(auto._SETTINGS)
        auto._SETTINGS.update_one({"_id":"auto"}, {"$set":{"settings.scan_workers":99}})
        with self.assertRaises(ValueError):
            auto_config.load(auto._SETTINGS)
        self.message(1, text="/settings")
        self.tap(401, "as:open", text="BOT SETTINGS")
        state = bot._session(self.uid)
        self.assertIn("scan_workers", state["validation_error"])
        self.assertEqual(state["saved"]["scan_workers"], 99)
        auto_config.save(auto._SETTINGS, self.uid, 0, dict(state["saved"], scan_workers=2))
        self.assertEqual(auto_config.load(auto._SETTINGS)["settings"], dict(initial["settings"], scan_workers=2))

    def test_anime_setup_without_helper_probe(self):
        with patch.object(setup, "connected", return_value=True), patch.object(setup.links, "_make_client") as client:
            setup.apply(bot, dict(anime_chats=[-10011], links_chat=-10013, helpers=["SampleBot"]))
            self.assertEqual(setup.missing(bot, "anime"), [])
            self.message(1, text="/anime_settings")
            self.assertNotIn("cfg:confirm:files", str(self.calls))
            self.tap(401, "cfg:verify:files:legacy")
            setup.save(bot, "helpers", ["AnotherBot"])
            self.assertEqual(setup.missing(bot, "anime"), [])
            setup.save(bot, "helpers", [])
            self.assertIn("helpers", setup.missing(bot, "anime"))
            client.assert_not_called()
