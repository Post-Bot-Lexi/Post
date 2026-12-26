import unittest
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import bot
from features import replace_media, widget
from ui import formatting, preview


from configured_installation import setUpModule

class Timer:
    pending = []

    def __init__(self, delay, action, args=(), kwargs=None):
        self.delay, self.cancelled = delay, False
        self.action = lambda: action(*args, **(kwargs or {}))

    def start(self):
        self.pending.append(self)

    def cancel(self):
        self.cancelled = True


class ChatHarness(unittest.TestCase):
    uid = 783456

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.calls = []
        self.last = 400
        self.chat = {"type": "private", "id": self.uid}
        for key in ("ACTIVE_PANELS", "ACTIVE_CHAT_PANELS", "PRIVATE_TRANSIENT_MESSAGES",
                    "COMMAND_PANEL_IDS_MEMORY", "SESSIONS", "PAGE_PARENTS", "DIRECT_PAGES",
                    "BUILDER_PREVIEWS", "PICKER_ANCHORS"):
            self.stack.enter_context(patch.object(bot, key, {}))
        self.stack.enter_context(patch.object(replace_media, "_STATES", {}))
        self.stack.enter_context(patch.object(replace_media.threading, "Timer", Timer))
        Timer.pending.clear()
        for name, value in (("ADMIN_IDS", {self.uid}), ("supabase", None),
                            ("_telegram_request", self.telegram),
                            ("_schedule_private_transient_cleanup", bot._cleanup_private_transient_messages),
                            ("_bot_mention", lambda: "@DemoBot")):
            self.stack.enter_context(patch.object(bot, name, value))

    def telegram(self, method, payload):
        self.calls.append((method, payload))
        if method == "sendMessage":
            self.last += 1
        return {"ok": True, "result": {"message_id": payload.get("message_id") or self.last}}

    def message(self, mid, **msg):
        bot.process_message(dict(msg, chat=self.chat, message_id=mid, **{"from": {"id": self.uid}}))

    def tap(self, mid, data, text=""):
        bot.callback({"id": "tap", "data": data, "from": {"id": self.uid},
                      "message": {"message_id": mid, "chat": self.chat, "text": text}})

    def forward(self, mid, target, text="Case Sensitive", **extras):
        self.message(mid, text=text, forward_origin={
            "type": "channel", "chat": {"id": -10019, "type": "channel"},
            "message_id": target}, **extras)

    def back(self, payload):
        return [b["callback_data"] for row in payload["reply_markup"]["inline_keyboard"]
                for b in row if formatting.is_back(b)]

class OwnerChat(ChatHarness):
    def test_direct_post_and_menu_post_use_one_page_with_contextual_back(self):
        self.message(17, text="/post")
        first = self.calls[0][1]
        self.assertEqual(self.calls[0][0], "sendMessage")
        self.assertEqual(self.back(first), [])
        self.assertEqual(first["text"], "<u><b>POST</b></u>\n\n<i>Create a post, edit a saved draft, or preview it before publishing.</i>")
        self.tap(401, "post_import")
        self.assertEqual(self.back(self.calls[-1][1]), ["post"])
        self.tap(401, "post")
        self.assertEqual(self.back(self.calls[-1][1]), [])
        self.message(21, text="/start")
        self.tap(402, "post")
        self.assertEqual(self.back(self.calls[-1][1]), ["root"])
        self.assertEqual(first["text"], self.calls[-1][1]["text"])
        self.assertEqual(self.calls[-1][1]["message_id"], 402)

    def test_failed_new_command_preserves_current_page_and_input(self):
        self.message(1, text="/start")
        with patch.object(bot, "_telegram_request", return_value={"ok": False}) as request:
            self.message(2, text="/post")
        self.assertEqual([a.args[0] for a in request.call_args_list], ["sendMessage"])
        self.assertEqual(bot._active_panel_for_chat(self.uid), (self.uid, 401))

    def test_widget_removed_and_drafts_still_in_post(self):
        self.message(1, text="/post")
        self.assertNotIn("post_widget", str(self.calls))
        self.assertIn("post_drafts", str(self.calls))
        self.tap(401, "post_widget")
        self.assertNotEqual(bot._session(self.uid).get("flow"), "widget")

    def test_command_before_cleanup_and_prompt_separate(self):
        self.message(5, text="/edit")
        bot.send(self.uid, "Saved successfully.")
        self.assertIn("✨", self.calls[-1][1]["text"])
        self.calls.clear()
        self.message(6, text="/caption")
        self.assertEqual(self.calls[0][0], "sendMessage")
        self.assertEqual(sum(m == "sendMessage" for m,p in self.calls), 1)
        self.assertNotIn("reply_markup", self.calls[0][1])
        self.assertIn("Format 1", self.calls[0][1]["text"])
        deleted = {n for m, p in self.calls if m == "deleteMessages" for n in p["message_ids"]}
        self.assertEqual(sum(m == "deleteMessages" for m, _ in self.calls), 1)
        self.assertTrue({401, 402, 6}.issubset(deleted))
        self.assertNotIn(403, deleted)

    def test_debounce_and_stale_confirmation_and_exact_channel_targets(self):
        self.message(1, text="/replace_media")
        self.message(2, photo=[{"file_id": "big", "width": 600, "height": 500}])
        keyboard = {"inline_keyboard": [[{"text": "User Text", "url": "https://example.com"}]]}
        self.forward(3, 5, reply_markup=keyboard, entities=[{"type": "bold", "offset": 0, "length": 4}])
        self.forward(4, 6)
        first, second = Timer.pending
        self.assertTrue(first.cancelled)
        self.assertEqual(second.delay, 1.0)
        first.action()
        self.assertEqual(self.last, 401)
        second.action()
        state = replace_media._STATES[self.uid]
        old = "rm:apply:" + state.revision
        self.assertEqual(state.panel, 401)
        self.forward(5, 6)
        self.tap(401, old)
        self.assertFalse(any(m == "editMessageMedia" for m, _ in self.calls))
        self.calls.clear()
        Timer.pending[-1].action()
        self.assertEqual(self.calls[0][0], "editMessageText")
        self.assertEqual(self.calls[0][1]["message_id"], 401)
        self.assertEqual(self.last, 401)
        token = "rm:apply:" + state.revision
        with patch.object(bot, "_edit_source_permission", return_value=(True, "")):
            self.tap(401, token)
            self.tap(401, token)
        edits = [p for m, p in self.calls if m == "editMessageMedia"]
        self.assertEqual([p["message_id"] for p in edits], [5, 6])
        self.assertTrue(all(p["chat_id"] == -10019 for p in edits))
        self.assertEqual(edits[0]["media"]["caption"], "Case Sensitive")
        self.assertEqual(edits[0]["media"]["caption_entities"][0]["type"], "bold")
        self.assertEqual(edits[0]["reply_markup"], keyboard)
        self.assertFalse(any(m.startswith("delete") and p.get("chat_id") == -10019 for m,p in self.calls))

    def test_replace_media_cleans_the_private_upload_only_after_the_next_instruction(self):
        self.message(1, text="/replace_media")
        self.calls.clear()
        self.forward(2, 123, photo=[{"file_id": "cover"}])
        methods = [m for m,p in self.calls]
        self.assertLess(methods.index("editMessageText"), methods.index("deleteMessages"))
        self.assertEqual([(p["chat_id"], p["message_ids"]) for m,p in self.calls
                          if m=="deleteMessages" and 2 in p["message_ids"]], [(self.uid, [2])])
        self.assertFalse(any(m.startswith("delete") and p["chat_id"] < 0 for m,p in self.calls))
        self.assertEqual(replace_media._STATES[self.uid].media["media"], "cover")

    def test_reject_copies_invalid_albums_and_long_captions(self):
        self.message(1, text="/replace_media")
        self.message(2, video={"file_id": "v"})
        self.message(3, text="https://t.me/c/123/456")
        self.forward(4, 7, "x" * 1025)
        self.forward(5, 8, "", media_group_id="A", audio={"file_id": "a"})
        self.assertEqual(Timer.pending, [])
        self.forward(6, 9)
        self.message(7, text="/post")
        Timer.pending[-1].action()
        self.assertNotIn(self.uid, replace_media._STATES)
        self.assertEqual(self.last, 405)

    def test_editable_preview_id_survives_buttons_and_new_media(self):
        draft = {"id": "a", "created_by": self.uid, "title": "Hello", "edit_target": {"chat_id": -10019}}
        self.message(1, text="/post")
        bot._builder_preview_refresh(self.uid, self.uid, draft)
        self.assertEqual(self.calls[-1][1]["text"], "Hello")
        draft["media"] = {"type": "photo", "file_id": "new"}
        bot._builder_preview_refresh(self.uid, self.uid, draft)
        self.assertEqual(self.calls[-1][0], "editMessageMedia")
        draft["title"] = "New caption"
        bot._builder_preview_refresh(self.uid, self.uid, draft)
        self.assertEqual(self.calls[-1][0], "editMessageCaption")
        self.assertEqual(self.calls[-1][1]["message_id"], 402)
        with patch.object(bot, "draft_load", return_value=draft):
            self.tap(401, "p_buttons:a")
        self.assertEqual(bot._builder_preview_record(self.uid, "a")["message_id"], 402)
        self.assertEqual(self.last, 402)

    def test_forward_and_copy_keep_original_button_labels(self):
        keyboard = {"inline_keyboard": [[{"text": "Add Me", "url": "https://example.com"}]]}
        with patch.object(bot.TG_LOCAL, "panel_prompt_mode", True, create=True):
            for method in ("copyMessage", "forwardMessage"):
                bot.tg(method, {"chat_id": self.uid, "from_chat_id": -10019,
                                "message_id": 19, "reply_markup": keyboard})
                self.assertEqual(self.calls[-1][1]["reply_markup"], keyboard)

    def test_restricted_start_is_replied_to_before_cleanup(self):
        with patch.object(bot, "ADMIN_IDS", set()), patch.object(bot, "_public_mode", return_value=False), \
                patch.object(bot, "has_access", return_value=False), \
                patch.object(bot, "_nonuser_message_payload", return_value=("Access is restricted.", [])):
            for name in ("/admin", "/owner", "/replace_media", "/post"):
                self.message(4, text=name)
            self.assertFalse(self.calls)
            self.message(5, text="/start")
            self.assertEqual(self.calls[0][0], "sendMessage")
            self.assertIn(5, self.calls[-1][1]["message_ids"])

    def test_native_picker_reuses_panel_and_has_one_keyboard_anchor(self):
        from features import copy_queue
        from core.mongo_storage import _MemoryCollection
        with patch.object(bot._forward_feature, "_STATES", {}), patch.object(copy_queue, "_ITEMS", _MemoryCollection()):
            self.message(1, text="/copy_messages")
            sent = [p for m,p in self.calls if m == "sendMessage"]
            self.assertEqual(len(sent), 2)
            self.assertIn("keyboard", sent[1]["reply_markup"])
            self.assertEqual(sent[1]["text"], "<i>Select a option below.👇</i>")
            picker = sent[0]
            self.assertNotIn("reply_markup", picker)
            self.assertIn("DESTINATION SELECTION", picker["text"])
            self.assertNotIn("_ui_picker", picker)
            self.assertEqual(bot._forward_feature._STATES[self.uid]["progress_message_id"], 401)

    def test_settings_entry_remembers_where_navigation_started(self):
        self.message(1, text="/settings")
        self.tap(401, "post", text="BOT SETTINGS")
        self.assertEqual(self.back(self.calls[-1][1]), ["settings"])
        self.tap(401, "settings")
        self.assertEqual(self.back(self.calls[-1][1]), [])
        self.message(2, text="/start")
        self.tap(402, "settings")
        self.assertEqual(self.back(self.calls[-1][1]), ["root"])

    def test_permission_denied_cannot_edit(self):
        self.message(1, text="/replace_media")
        self.message(2, document={"file_id": "doc"})
        self.forward(3, 9)
        Timer.pending[-1].action()
        state = replace_media._STATES[self.uid]
        with patch.object(bot, "_edit_source_permission", return_value=(False, "Missing edit permission")):
            self.tap(401, "rm:apply:" + state.revision)
        self.assertFalse(any(m == "editMessageMedia" for m,p in self.calls))
        self.assertEqual(len(state.posts), 1)


class Presentation(unittest.TestCase):
    def test_mixed_html_and_small_caps(self):
        text = formatting.panel("main heading\n\nHello <code>Ab</code> and <b>World</b> ᴄᴀᴘꜱ")
        self.assertEqual(text, "<u><b>MAIN HEADING</b></u>\n\n<i>Hello</i> <code>Ab</code> <i>and</i> <b><i>World</i></b> <i>ᴄᴀᴘꜱ</i>")
        self.assertEqual(formatting.panel(text), text)
        self.assertEqual(bot.btn("✚ Add Link", "add")["text"], "✚ ᴀᴅᴅ ʟɪɴᴋ")
        self.assertEqual(bot.btn("❮❮ Back", "back")["text"], "❮❮ ʙᴀᴄᴋ")
        self.assertNotIn("✨", formatting.prompt("Not saved."))
        self.assertEqual(formatting.prompt("<i>Saved.</i>"), "✨ <i>Saved.</i>")

    def test_widgets_private_and_byte_limited(self):
        self.assertIn("html", widget.build_payload(1, "<p>Hi</p>"))
        for cid, source in [(-1001, "<p>Hi</p>"), (1, ""), (1, "✨" * 13000)]:
            with self.assertRaises(ValueError):
                widget.build_payload(cid, source)
        with self.assertRaises(ValueError):
            widget.build_payload(1, "Hello", chat_data="✨" * 500)

    def test_preview_preserves_album_on_network_failure(self):
        old = {"chat_id": 1, "media": [{"type": "photo", "media": "A"}, {"type": "photo", "media": "B"}]}
        record = {"chat_id": 1, "method": "sendMediaGroup", "message_ids": [11, 12],
                  "signature": preview.signature("sendMediaGroup", old)}
        old["media"][0]["caption"] = "New"
        calls = []
        def telegram(method, payload):
            calls.append((method, payload))
            return {"ok": False, "description": "timeout"}
        self.assertIsNone(preview.refresh(telegram, self.fail, record, "sendMediaGroup", old))
        self.assertEqual([m for m, _ in calls], ["editMessageCaption"])
        self.assertEqual(calls[0][1]["message_id"], 11)


class CommandMenus(unittest.IsolatedAsyncioTestCase):
    async def test_only_owners_get_the_full_command_menu(self):
        client = AsyncMock()
        with patch.object(bot, "_AIROGRAM_BOT", client), patch.object(bot, "OWNER_IDS", {42}), \
                patch.object(bot, "ADMIN_IDS", {42}), patch.object(bot, "_COMMAND_SCOPE_USERS", {}):
            await bot._register_bot_commands()
            await bot._register_user_command_scope(43, allowed=True)
            calls = client.set_my_commands.await_args_list
            default, owner, regular = [[command.command for command in call.args[0]] for call in calls]
            self.assertEqual(default, ["start"])
            self.assertEqual(regular, default)
            self.assertEqual(owner, [name for name, _ in bot.BOT_COMMANDS])
            self.assertIn("replace_media", owner)
            self.assertFalse({"admin", "owner"} & set(owner))
            self.assertEqual(calls[1].kwargs["scope"].chat_id, 42)

class TaskMessages(ChatHarness):
    def telegram(self, method, payload):
        if method == "getChatMember" and payload.get("user_id") == self.uid:
            self.calls.append((method, payload))
            return {"ok": True, "result": {"status": "administrator", "can_manage_chat": True}}
        return super().telegram(method, payload)

    def setUp(self):
        super().setUp()
        from features import anime, auto, change, copy_queue, forward, addadmin
        from core.mongo_storage import _MemoryCollection
        self.auto, self.change, self.anime = auto, change, anime
        self.copy, self.forwarder = copy_queue, forward
        # Drain the background cleanup before checking Telegram calls or unpatching the transport.
        def immediate(work):
            from concurrent.futures import Future
            future = Future()
            future.set_result(work())
            return future
        self.stack.enter_context(patch.object(bot.ADMIN_DELETE_BACKGROUND, "submit", side_effect=immediate))
        for feature in (anime, auto, change, forward):
            self.stack.enter_context(patch.object(feature, "_STATES", {}))
        for mod, names in [(anime, ("_DB_COLLECTION", "_QUEUE_COLLECTION", "_QUEUE_ITEMS_COLLECTION")),
                           (change, ("_QUEUE_COLLECTION", "_QUEUE_ITEMS_COLLECTION")),
                           (auto, ("_JOBS", "_ITEMS", "_SETTINGS")), (addadmin, ("_COLLECTION",)),
                           (copy_queue, ("_ITEMS", "_PREFERENCES"))]:
            for name in names:
                self.stack.enter_context(patch.object(mod, name, _MemoryCollection()))
        self.stack.enter_context(patch.object(anime, "_validate_target", return_value=(True, "", {"title": "Example"}, 1)))
        self.stack.enter_context(patch.object(change, "_bot_admin_check", return_value=(True, "")))
        self.stack.enter_context(patch.object(forward, "_bot_admin_check", return_value=(True, "")))
        self.stack.enter_context(patch.object(forward, "_delete_transient_async", forward._delete))
        from features import auto_config
        with patch.object(anime, "_FIXED_DESTINATIONS", (-10019,)):
            auto_config.load(auto._SETTINGS)
        self.stack.enter_context(patch.object(auto, "_validate_configuration", return_value={}))
        self.stack.enter_context(patch.object(auto, "_CAPTION_PARSE", return_value=({"season": "01", "title": "Sample"}, None)))
        self.stack.enter_context(patch.object(auto, "_CAPTION_BUILD", return_value=["Details", "Episode {0count} {qualityD}", "Episode {0count}"]))

    def check_controls(self):
        for method, body in self.calls:
            for row in (body.get("reply_markup") or {}).get("inline_keyboard", []):
                self.assertFalse(any(formatting.is_cancel(b) for b in row), body)
            if method == "editMessageText":
                self.assertNotIn("keyboard", body.get("reply_markup") or {})
            if method == "sendMessage" and body.get("text", "").strip("<i>/") != "⁣":
                self.assertNotIn("remove_keyboard", body.get("reply_markup") or {})

    def test_auto_two_tasks_and_no_start_until_confirmation(self):
        auto = self.auto
        self.message(10, text="/auto")
        for i in (11, 21):
            self.forward(i, i)
            self.forward(i+1, i+1)
            self.message(i+2, photo=[{"file_id": "media"}], caption="Season Details")
        auto._validate_configuration.assert_not_called()
        saved = auto._active_jobs(self.uid)
        self.assertTrue(all(j["needs_preflight"] and j["cover_id"] == "media" for j in saved))
        self.assertEqual([(j["step"], j["panel_message_id"]) for j in saved], [("queued",401),("queued",402)])
        self.assertFalse(any(m == "copyMessage" for m,p in self.calls))
        self.check_controls()
        auto._STATES.clear()
        auto.recover_pending(bot.tg, lambda uid: True, {self.uid})
        self.assertEqual(auto._load_job(self.uid)["job_id"], saved[-1]["job_id"])
        completed = []
        def run(tg, job):
            job.update(step="delivery", first_episode=1, last_episode=2)
            return True
        with patch.object(auto,"_scan_range",side_effect=run), patch.object(auto,"_run_delivery",side_effect=lambda t,j: completed.append(j["panel_message_id"])), patch.object(auto,"_start_worker",side_effect=auto._run_job):
            self.tap(401, "auto:start:" + saved[0]["job_id"])
            self.assertFalse(completed)
            self.assertEqual(auto._load_job(self.uid)["panel_message_id"], 402)
            self.tap(402, "auto:start:" + saved[1]["job_id"])
            self.tap(402, "auto:start:" + saved[1]["job_id"])
        self.assertEqual(auto._validate_configuration.call_count, 2)
        self.assertEqual(completed, [401,402])
        self.assertEqual(auto._active_jobs(self.uid), [])
        self.assertEqual([p["message_id"] for m,p in self.calls if "Posted episodes" in p.get("text","")],completed)
        self.assertEqual(self.last,402)

    def test_change_two_tasks_are_distinct_and_cancel_clears(self):
        self.message(1, text="/change")
        for i in (10,20):
            self.message(i, photo=[{"file_id": "image"}], caption="Cover")
            self.forward(i+1, i)
            self.forward(i+2, i+1)
        tasks = list(self.change._queue_items_collection().find({"uid": self.uid}).sort("sequence"))
        self.assertEqual([t["task"]["change_report_message_id"] for t in tasks], [401,402])
        self.assertEqual(self.last, 402)
        self.check_controls()
        with patch.object(self.change, "_run_change_task_queue") as run:
            self.tap(401, "change:queue:start")
            run.assert_not_called()
        self.message(30,text="/cancel")
        self.assertEqual(self.change._queue_count(self.uid),0)
        self.assertIn("cancelled",next(p for m,p in reversed(self.calls) if m == "sendMessage")["text"])

    def test_anime_starters_and_posts_use_same_id(self):
        self.message(1,text="/anime")
        self.tap(401,"animeT:starter:none")
        self.message(3,text="Private test message")
        self.assertEqual(self.last,401)
        self.assertTrue(any(m=="editMessageText" and p["message_id"]==401 for m,p in self.calls))
        last_edit = next(p for m,p in reversed(self.calls) if m == "editMessageText")
        self.assertIn("Save Process", last_edit["text"])
        self.assertEqual(last_edit["reply_markup"]["inline_keyboard"][0][0]["callback_data"], "anime:done")
        self.check_controls()

    def _destination(self):
        self.message(1,text="/copy_messages")
        self.forward(2,20)
        self.message(3,text="Confirm")
        state=self.forwarder._STATES[self.uid]
        self.assertEqual(state["step"],"source")
        return state

    def test_copy_queue_mixed_input_preserves_messages_until_start(self):
        state=self._destination()
        self.forward(4,100)
        self.forward(5,101)
        self.assertEqual(state["step"],"queue_confirm")
        first_token=state["token"]
        self.message(6,text="private QA")
        self.message(7,text="/done")
        tasks=self.copy.tasks(self.uid)
        self.assertEqual([t["count"] for t in tasks],[2,1])
        self.assertNotEqual(tasks[0]["mid"],tasks[1]["mid"])
        self.assertEqual(tasks[0]["mid"],401)
        self.assertFalse(any(m=="copyMessage" for m,p in self.calls))
        self.tap(401,"copyq:start:"+first_token)
        self.assertEqual(state["step"],"queue_confirm")
        last=state["progress_message_id"]
        sent=[]
        def send_range(tg,src,start,last,dest,*args,**kwargs):
            sent.append((src,start,last,dest))
            return (1 if isinstance(start,list) else 2), []
        with patch.object(self.forwarder,"_send_range",side_effect=send_range):
            token = state["token"]
            self.tap(last,"copyq:start:"+token)
            state["worker"].join(3)
            self.tap(last,"copyq:start:"+token)
        self.assertEqual([t[0] for t in sent],[-10019,self.uid])
        self.assertEqual(self.copy.tasks(self.uid),[])
        self.assertEqual([p["message_id"] for m,p in self.calls if "✨ Complete" in p.get("text","")], [401,last])
        self.check_controls()
        self.calls.clear()
        self.tap(last, "copyq:same:" + token)
        self.assertEqual(state["step"], "source")
        self.assertEqual(state["destination_ids"], [-10019])
        self.assertFalse(any("keyboard" in (p.get("reply_markup") or {}) for _, p in self.calls))

    def test_reopen_copy_forgets_destination(self):
        self._destination()
        self.message(20, text="/copy_messages")
        state = self.forwarder._STATES[self.uid]
        self.assertEqual(state["step"], "destination")
        self.assertEqual(state["destination_ids"], [])
        self.assertTrue(any("keyboard" in (p.get("reply_markup") or {}) for _, p in self.calls))


    def test_switching_feature_discards_previous_copy_destinations(self):
        self._destination()
        self.forward(4, 100)
        self.forward(5, 101)
        self.assertEqual(len(self.copy.tasks(self.uid)), 1)
        self.message(6, text="/settings")
        self.assertEqual(self.copy.tasks(self.uid), [])
        self.message(7, text="/copy_message")
        state = self.forwarder._STATES[self.uid]
        self.assertEqual(state["step"], "destination")
        self.assertEqual(state["destination_ids"], [])

    def test_pick_new_copy_destination(self):
        state = self._destination()
        self.forward(4, 100)
        self.forward(5, 101)
        self.calls.clear()
        self.tap(state["progress_message_id"], "copyq:new:" + state["token"])
        self.assertEqual(state["step"], "destination")
        self.assertEqual(state["destinations"], [])
        self.assertTrue(any("keyboard" in (p.get("reply_markup") or {}) for _, p in self.calls))


    def test_real_dispatch_keeps_task_ids_and_removes_picker(self):
        def update(idx, text):
            msg = {"message_id": idx, "text": text, "chat": self.chat, "from": {"id": self.uid}}
            bot._process_update(bot._prepare_queued_update({"message": msg}))

        with patch.object(bot, "_owner_processing_begin", return_value=None):
            update(1, "/copy_message")
            self.assertEqual(self.last, 402)
            self.forward(2, 20)
            update(3, "Confirm")
            self.assertNotIn(self.uid, bot.PICKER_ANCHORS)
            update(4, "test input")
            update(5, "/done")
            self.assertEqual([t["mid"] for t in self.copy.tasks(self.uid)], [401])
            self.check_controls()
            calls_before = len(self.calls)
            update(6, "/cancel")
            self.assertEqual(self.copy.tasks(self.uid), [])
            calls = self.calls[calls_before:]
            self.assertIn("cancelled", calls[0][1]["text"])
            self.assertTrue(any(401 in p.get("message_ids", []) for m,p in calls))

    def test_copy_interrupted_does_not_replay_or_advance(self):
        state = self._destination()
        for i in (10, 20):
            self.message(i, text="QA input")
            self.message(i+1, text="/done")
        first, second = self.copy.tasks(self.uid)
        with patch.object(self.forwarder, "_send_range", return_value=(0, [{"ok":False, "error":"timeout"}])) as send_range:
            self.tap(second["mid"], "copyq:start:" + state["token"])
            state["worker"].join(3)
            self.assertEqual(state["step"], "review")
            self.assertEqual([t["status"] for t in self.copy.tasks(self.uid)], ["review", "queued"])
            self.assertTrue(any(p.get("message_id")==first["mid"] and "Paused" in p.get("text","") for m,p in self.calls))
            self.message(30, text="/copy_messages")
            self.tap(second["mid"], "copyq:start:" + second["_id"])
            self.assertEqual(send_range.call_count, 1)
            self.message(31, text="/cancel")
            self.assertEqual(self.copy.tasks(self.uid), [])

    def test_anime_saves_and_reopens_another_task_without_replacing_the_first(self):
        self.message(1, text="/anime")
        self.tap(401, "animeT:starter:none")
        self.message(3, text="QA post")
        state = self.anime._STATES[self.uid]
        self.anime._anime_queue_save_task(bot.tg, self.uid, state)
        self.assertEqual(self.anime._anime_queue_count(self.uid), 1)
        self.tap(401, "animeT:queue:no-starters")
        state = self.anime._STATES[self.uid]
        self.assertEqual(self.anime._anime_process_message_id(state), 402)
        self.assertEqual(self.anime._anime_process_message_id(self.anime._anime_queue_peek(self.uid)), 401)
        self.assertFalse(any(m=="deleteMessage" and p.get("message_id")==401 for m,p in self.calls))
        self.check_controls()

    def test_anime_keeps_fixed_report_id_on_rejected_and_uncertain_edits(self):
        self.message(1, text="/anime")
        state = self.anime._STATES[self.uid]
        original = self.telegram
        for description, expected in (("Read timed out", 401), ("Bad Request: message to edit not found", 401)):
            def transport(method, payload):
                if method == "editMessageText":
                    return {"ok": False, "description": description}
                return original(method, payload)
            with patch.object(bot, "_telegram_request", side_effect=transport):
                self.anime._anime_process_panel_edit(bot.tg, self.uid, state, "Task report")
            self.assertEqual(self.last, expected)
            self.assertEqual(self.anime._anime_process_message_id(state), expected)
        self.assertNotIn("_new_task_report", self.calls[-1][1])

    def test_real_season_template_and_same_message_until_start(self):
        details = ("‣ Example Series\n\n──────────────────────\n"
                   "➥ 𝐒ᴇᴀsᴏɴ: 01 Complete Series\n➥ 𝐄ᴘɪsᴏᴅᴇ: 500\n"
                   "➥ 𝐀ᴜᴅɪᴏ: Hindi #Official\n➥ 𝐐ᴜᴀʟɪᴛʏ: Multi Quality\n"
                   "──────────────────────\n\n◉ Presented By: @Example")
        with patch.object(self.auto, "_CAPTION_PARSE", bot._caption_parse_input), \
             patch.object(self.auto, "_CAPTION_BUILD", bot._caption_build_formats):
            self.message(1, text="/auto")
            self.forward(2, 5)
            self.forward(3, 7)
            self.message(4, photo=[{"file_id":"pic"}], caption=details)
        jobs = self.auto._active_jobs(self.uid)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["step"], "queued")
        self.assertEqual(jobs[0]["parsed_details"]["episodes"], "500")
        self.assertEqual(jobs[0]["panel_message_id"], 401)
        self.assertEqual(self.last, 401)
        self.check_controls()

    def test_restart_reattaches_copy_controls_without_replaying_or_reviving_stale_tasks(self):
        from types import SimpleNamespace
        from core.mongo_storage import _MemoryDatabase
        store = SimpleNamespace(db=_MemoryDatabase())
        state = self._destination()
        with patch.object(bot, "supabase", store):
            self.message(9, text="input")
            self.message(10, text="/done")
            bot._command_panel_ids_save(self.uid, [(self.uid, state["progress_message_id"])])
            self.forwarder._STATES.clear()
            bot.COMMAND_PANEL_IDS_MEMORY.clear()
            self.calls.clear()
            bot._feature_panel_call(self.forwarder, "recover_pending", bot.tg, bot.is_admin,
                                    {self.uid}, bot._command_panel_ids_load)
            self.assertEqual(self.forwarder._STATES[self.uid]["progress_message_id"], 401)
            self.assertEqual(self.calls[0][0], "editMessageText")
            self.assertTrue(any(m=="deleteMessage" and p["message_id"]==10 for m,p in self.calls))
            self.assertFalse(any(m in ("copyMessage","sendMessage") for m,p in self.calls))
            self.forwarder._STATES.clear()
            bot._command_panel_ids_save(self.uid, [(self.uid, 555)])
            bot.COMMAND_PANEL_IDS_MEMORY.clear()
            self.forwarder.recover_pending(bot.tg, bot.is_admin, {self.uid}, bot._command_panel_ids_load)
            self.assertNotIn(self.uid, self.forwarder._STATES)

    def test_edit_cover_video_only(self):
        for kind, mime in (("photo",""), ("animation","video/mp4"), ("document","application/pdf"), ("audio","")):
            self.assertIsNone(bot._edit_video_item({"media_items":[{"type":kind,"mime_type":mime,"file_id":"f"}]}))
        self.assertTrue(bot._edit_video_item({"media_items":[{"type":"document","mime_type":"video/mp4","file_id":"f"}]}))
        with patch.object(bot, "_edit_source_permission", return_value=(True, "")), \
             patch.object(bot, "_lookup_source_keyboard", return_value=None), \
             patch.object(bot, "has_access", return_value=True), patch.object(bot, "touch_user"), \
             patch.object(bot, "EDIT_DRAFTS", {}):
            self.message(1, text="/edit")
            markup = {"inline_keyboard":[[{"text":"Site","url":"https://example.org"}]]}
            self.forward(2, 123, text=None, caption="QA", video={"file_id":"original"},
                         caption_entities=[{"type":"bold","offset":0,"length":2}], reply_markup=markup)
            pid = next(iter(bot.EDIT_DRAFTS))[1]
            self.assertIn("p_edit_cover:"+pid, str(self.calls))
            self.tap(401, "p_edit_cover:"+pid)
            self.message(3, photo=[{"file_id":"new","width":100,"height":100}])
            self.assertFalse(any(m=="editMessageMedia" for m,p in self.calls if str(p.get("chat_id"))=="-10019"))
            self.tap(401, "p_edit_save:"+pid)
            edits = [p for m,p in self.calls if m=="editMessageMedia" and str(p["chat_id"])=="-10019"]
            self.assertEqual(len(edits), 1)
            edit = edits[0]
            self.assertEqual(edit["message_id"], 123)
            self.assertEqual(edit["media"]["media"], "original")
            self.assertEqual(edit["media"]["cover"], "new")
            self.assertEqual(edit["media"]["caption"], "QA")
            self.assertEqual(edit["media"]["caption_entities"][0]["type"], "bold")
            self.assertEqual(edit["reply_markup"], markup)

    def test_edit_import_sends_one_preview_after_reusing_the_prompt(self):
        with patch.object(bot, "_edit_source_permission", return_value=(True, "")), \
             patch.object(bot, "_lookup_source_keyboard", return_value=None), \
             patch.object(bot, "has_access", return_value=True), patch.object(bot, "touch_user"), \
             patch.object(bot, "EDIT_DRAFTS", {}):
            self.message(1, text="/edit")
            self.forward(2, 123, text=None, caption="QA", photo=[{"file_id":"photo","width":100,"height":100}])
        self.assertEqual([m for m,p in self.calls if m in ("sendMessage","editMessageText","sendPhoto")],
                         ["sendMessage","editMessageText","sendPhoto"])
        self.assertEqual(next(p["message_id"] for m,p in self.calls if m=="editMessageText"), 401)
        self.assertFalse(any(m.startswith("edit") and p["chat_id"] < 0 for m,p in self.calls))

    def test_auto_inputs_removed_on_save_and_panels_on_cancel(self):
        self.message(10, text="/auto")
        for mid in (11, 21):
            self.forward(mid, mid)
            self.forward(mid+1, mid+1)
            self.message(mid+2, photo=[{"file_id":"pic"}], caption="Details")
        deleted = {i for method, p in self.calls if method.startswith("deleteMessage")
                   for i in p.get("message_ids", [p.get("message_id")])}
        self.assertTrue({13, 23}.issubset(deleted))
        self.assertEqual(len(self.auto._active_jobs(self.uid)), 2)
        self.calls.clear()
        self.message(30, text="/cancel")
        self.assertEqual(self.calls[0][0], "sendMessage")
        self.assertIn("cancelled", self.calls[0][1]["text"])
        deleted = {mid for method,p in self.calls if method=="deleteMessages" for mid in p["message_ids"]}
        self.assertTrue({30, 401, 402}.issubset(deleted))
        self.assertEqual(self.auto._active_jobs(self.uid), [])

    def test_copy_cancel_deletes_inputs_but_not_channel_sources(self):
        self._destination()
        self.forward(4, 100)
        self.forward(5, 102)
        self.message(6, text="QA")
        self.message(7, text="/done")
        self.calls.clear()
        self.message(8, text="/cancel")
        self.assertEqual(self.calls[0][0], "sendMessage")
        deleted = {mid for method,p in self.calls if method=="deleteMessages" for mid in p["message_ids"]}
        self.assertIn(6, deleted)
        self.assertFalse({100,101,102} & deleted)
        self.assertTrue(all(p["chat_id"] == self.uid for method,p in self.calls if method.startswith("delete")))

    def test_second_change_task_with_text_cover_and_links_stays_editable(self):
        locked = set()
        telegram = self.telegram
        def simulated_api(method, payload):
            if method.startswith("edit") and payload.get("message_id") in locked:
                return {"ok": False, "description": "Bad Request: message can't be edited"}
            result = telegram(method, payload)
            if method == "sendMessage" and (payload.get("reply_markup") or {}).get("remove_keyboard"):
                locked.add(result["result"]["message_id"])
            return result
        with patch.object(bot, "_telegram_request", side_effect=simulated_api):
            self.message(1, text="/change")
            for i in (10,20):
                self.message(i, text="Episode {0count}")
                self.message(i+1, text="None")
                self.message(i+2, text=f"https://t.me/c/1234/{i}")
                self.message(i+3, text=f"https://t.me/c/1234/{i}")
        self.assertEqual(self.change._queue_count(self.uid), 2)
        self.assertEqual(self.last, 402)
        self.assertFalse(locked)
        self.assertEqual(self.change._STATES[self.uid]["progress_message_id"], 402)
        self.check_controls()


    def test_change_both_quality_branches_have_fixed_parents_on_each_task(self):
        self.message(1, text="/change")
        self.message(2, text="Episode {0count} {qualityD}")
        def expect(step, parent):
            self.assertEqual(self.change._STATES[self.uid]["step"], step)
            edit = next(p for m,p in reversed(self.calls) if m == "editMessageText")
            self.assertEqual(edit["message_id"], 401)
            self.assertEqual(self.back(edit), [parent] if parent else [])
        for mode, prefix in (("batch", "batch"), ("multiple", "quality")):
            expect("quality_mode", "change:back:quality_mode")
            self.tap(401, "change:quality-mode:" + mode)
            expect(prefix + "_start", "change:back:" + prefix + "_start")
            self.tap(401, "change:" + prefix + "-start:720p")
            expect(prefix + "_final", "change:back:" + prefix + "_final")
            self.tap(401, "change:back:" + prefix + "_start")
            self.tap(499, "change:back:" + prefix + "_final")
            expect(prefix + "_final", "change:back:" + prefix + "_final")
            self.tap(401, "change:back:" + prefix + "_final")
            expect(prefix + "_start", "change:back:" + prefix + "_start")
            self.tap(401, "change:back:" + prefix + "_start")
        self.tap(401, "change:back:quality_mode")
        expect("caption", None)
        self.assertEqual(self.last, 401)

    def test_anime_back_restores_posts_and_original_starters_panel(self):
        self.message(1, text="/anime")
        self.tap(401, "animeT:starter:none")
        self.message(2, text="Episode {count} {quality}")
        self.tap(401, "anime:done")
        self.tap(401, "anime:quality:1")
        self.tap(401, "anime:quality_mode:multiple")
        for step in ("quality_final", "quality_mode", "quality_start", "posts"):
            state = self.anime._STATES[self.uid]
            self.assertEqual(state["step"], step)
            self.assertEqual(state["posts"][0]["text"], "Episode {count} {quality}")
            edit = next(p for m,p in reversed(self.calls) if m == "editMessageText")
            self.assertEqual(edit["message_id"], 401)
            self.assertEqual(self.back(edit), ["anime:back:" + step])
            self.tap(401, "anime:back:" + step)
        self.assertEqual(state["step"], "animeT_starters")
        self.assertFalse(self.back(self.calls[-1][1]))
        self.assertEqual(self.last, 401)


class UniversalPrivateUI(ChatHarness):
    def test_details_separates_chat_and_account_pickers(self):
        self.message(1, text="/details")
        sent = [p for m, p in self.calls if m == "sendMessage"]
        self.assertEqual(len(sent), 2)
        self.assertNotIn("keyboard", sent[0]["reply_markup"])
        self.assertEqual(sent[1]["text"], "<i>Select a option below.👇</i>")
        self.assertEqual([b["text"] for row in sent[1]["reply_markup"]["keyboard"] for b in row],
                         ["Cʜᴀɴɴᴇʟ", "Gʀᴏᴜᴘ"])
        self.tap(401, "details:accounts")
        self.assertEqual(self.back(self.calls[-2][1]), ["details:chats"])
        self.assertIn("request_users", str(self.calls[-1]))
        self.assertNotIn("request_chat", str(self.calls[-1]))

    def test_queue_ids_are_excluded_from_unrelated_page_cleanup(self):
        from core.mongo_storage import _MemoryCollection
        from features import anime, change
        a, c = _MemoryCollection(), _MemoryCollection()
        a.insert_one({"uid": self.uid, "task": {"animeT_process_message_id": 801}})
        c.insert_one({"uid": self.uid, "task": {"change_report_message_id": 901}})
        bot._command_panel_ids_save(self.uid, [(self.uid, i) for i in (801, 901, 990)])
        with patch.object(anime, "_QUEUE_ITEMS_COLLECTION", a), patch.object(change, "_QUEUE_ITEMS_COLLECTION", c):
            self.message(42, text="/start")
        self.assertEqual(self.calls[0][0], "sendMessage")
        self.assertEqual({i for m, p in self.calls if m == "deleteMessages" for i in p["message_ids"]}, {42, 990})

    def test_short_panel_guidance_and_stable_format(self):
        import re
        for label in ("Confirm", "Back", "Add Item", "Preview", "Remove", "Start", "Edit"):
            rows = [[bot.btn(label, "sample")]]
            text = formatting.panel("settings\n\nDraft", rows=rows)
            self.assertTrue(text.startswith("<u><b>SETTINGS</b></u>\n\n<i>"))
            self.assertGreaterEqual(len(re.sub("<[^>]+>", "", text.split("\n\n", 1)[1])), 48)
            self.assertEqual(formatting.panel(text, rows=rows), text)
            self.assertNotIn("Could not open settings.", text)
