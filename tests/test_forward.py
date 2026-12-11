import unittest
from unittest.mock import patch

from features import forward


def _public_markup(markup):
    """Remove the private transport hint before comparing Telegram-visible markup."""
    if isinstance(markup, dict):
        return {
            key: _public_markup(value)
            for key, value in markup.items()
            if key != "_preserve_button_content"
        }
    if isinstance(markup, list):
        return [_public_markup(value) for value in markup]
    return markup


class ForwardPersistentPromptTests(unittest.TestCase):
    def test_destination_picker_exit_cleans_panel_and_keyboard_anchor_and_hides_markup(self):
        uid = 654321
        calls = []
        state = {"step": "destination", "bot_messages": [101, 102], "destination_prompt_id": 101,
                 "destination_keyboard_message_id": 102, "progress_message_id": 101}
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "sendMessage" and payload.get("reply_markup") == {"remove_keyboard": True}:
                return {"ok": True, "result": {"message_id": 103}}
            return {"ok": True}
        forward._exit_destination_picker(fake_tg, uid, state)
        deleted = [payload["message_id"] for method, payload in calls if method == "deleteMessage"]
        self.assertEqual(set(deleted), {101, 102, 103})
        self.assertEqual(state["bot_messages"], [])
        self.assertNotIn("destination_keyboard_message_id", state)
        self.assertTrue(any(method == "sendMessage" and payload.get("reply_markup") == {"remove_keyboard": True}
                            for method, payload in calls))

    def test_failed_prompt_edit_deletes_old_prompt_before_replacement(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "editMessageText":
                return {"ok": False, "description": "message can't be edited"}
            if method == "sendMessage":
                return {"ok": True, "result": {"message_id": 88}}
            return {"ok": True}
        state = {"step": "source", "progress_message_id": 77, "bot_messages": [77]}
        result = forward._prompt(fake_tg, 123, state, "Source range prompt")
        self.assertTrue(result["ok"])
        self.assertEqual(state["progress_message_id"], 88)
        self.assertIn(("deleteMessage", {"chat_id": 123, "message_id": 77}), calls)
        sent = next(payload for method, payload in calls if method == "sendMessage" and payload.get("text") != "\u2063")
        self.assertEqual(sent["reply_markup"], {"remove_keyboard": True})

    def test_prompt_edit_uses_existing_message_id(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "editMessageText":
                return {"ok": True, "result": {"message_id": 77}}
            if method == "sendMessage":
                return {"ok": True, "result": {"message_id": 99}}
            return {"ok": True}
        state = {"step": "source", "progress_message_id": 77, "bot_messages": [77]}
        forward._prompt(fake_tg, 123, state, "Source range prompt")
        self.assertEqual(state["progress_message_id"], 77)
        self.assertTrue(any(method == "editMessageText" and payload["message_id"] == 77 for method,payload in calls))
        self.assertIn(("deleteMessage", {"chat_id": 123, "message_id": 99}), calls)


class ForwardAutomaticSelectionTests(unittest.TestCase):
    def setUp(self):
        forward._STATES.clear()

    def tearDown(self):
        forward._STATES.clear()

    def test_forwarded_first_channel_post_automatically_starts_range_mode(self):
        uid = 765432
        state = {"step": "source", "bot_messages": [],
                 "destinations": [{"id": -100456, "title": "Target"}]}
        forward._STATES[uid] = state
        calls = []
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "getMe":
                return {"ok": True, "result": {"id": 999}}
            if method == "getChatMember":
                return {"ok": True, "result": {"status": "administrator"}}
            if method == "getChat":
                return {"ok": True, "result": {"title": "Source"}}
            return {"ok": True, "result": {"message_id": 700}}
        msg = {
            "chat": {"id": uid, "type": "private"}, "from": {"id": uid},
            "message_id": 50,
            "forward_origin": {"type": "channel",
                "chat": {"id": -100123, "type": "channel"}, "message_id": 11},
        }
        self.assertTrue(forward.handle_message(msg, fake_tg, lambda user_id: True, {uid}))
        self.assertEqual(state["step"], "range_last")
        self.assertEqual(state["selection_mode"], "range")
        self.assertEqual(state["source_chat_id"], -100123)
        self.assertEqual(state["source_first_id"], 11)

    def test_direct_first_message_automatically_starts_one_by_one_and_copies_it(self):
        uid = 765433
        state = {"step": "source", "bot_messages": [],
                 "destinations": [{"id": -100456, "title": "Target"}]}
        forward._STATES[uid] = state
        calls = []
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": 700}}
        msg = {
            "chat": {"id": uid, "type": "private"}, "from": {"id": uid},
            "message_id": 51, "text": "direct message to copy",
        }
        self.assertTrue(forward.handle_message(msg, fake_tg, lambda user_id: True, {uid}))
        self.assertEqual(state["step"], "messages")
        self.assertEqual(state["selection_mode"], "one_by_one")
        copy_payload = next(payload for method, payload in calls if method == "copyMessage")
        self.assertEqual(copy_payload, {
            "chat_id": -100456, "from_chat_id": uid, "message_id": 51,
        })

    def test_range_processing_prompt_does_not_leak_html_tags(self):
        uid = 765433
        state = {
            "step": "range_last", "progress_message_id": 77,
            "bot_messages": [77], "source_chat_id": -100123,
            "source_first_id": 10, "source_title": "Source",
            "destinations": [{"id": -100456, "title": "Target"}],
            "destination_ids": [-100456],
        }
        forward._STATES[uid] = state
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": payload.get("message_id", 99)}}

        with patch.object(forward.threading, "Thread") as thread:
            handled = forward.handle_message(
                {"chat": {"id": uid, "type": "private"}, "from": {"id": uid},
                 "message_id": 90, "forward_origin": {
                     "type": "channel", "chat": {"id": -100123, "type": "channel"},
                     "message_id": 20,
                 }},
                fake_tg, lambda user_id: True, {uid},
            )

        self.assertTrue(handled)
        edit = next(payload for method, payload in calls if method == "editMessageText")
        self.assertEqual(edit["message_id"], 77)
        self.assertEqual(edit["text"], "<i>Processing...</i>")
        self.assertEqual(edit["parse_mode"], "HTML")
        thread.return_value.start.assert_called_once()


class ForwardDestinationPanelTests(unittest.TestCase):
    def test_added_destination_edits_the_original_picker_prompt(self):
        calls = []
        state = {"destination_prompt_id": 77, "destination_keyboard_message_id": 78, "bot_messages": [78],
                 "destinations": [{"id": -100456, "title": "Target"}]}
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": 77}}
        forward._destination_prompt(fake_tg, 12345, state, "Added Target.")
        self.assertEqual([method for method, _ in calls], ["editMessageText"])
        self.assertEqual(calls[0][1]["message_id"], 77)
        self.assertIn("Target", calls[0][1]["text"])


    def test_confirm_edits_picker_panel_into_source_prompt(self):
        uid = 123456
        state = {"step": "destination", "bot_messages": [77, 78],
                 "destination_prompt_id": 77, "destination_keyboard_message_id": 78,
                 "progress_message_id": 77, "destinations": [{"id": -100456, "title": "Target"}],
                 "destination_ids": [-100456]}
        forward._STATES[uid] = state
        calls = []
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "sendMessage" and payload.get("reply_markup") == {"remove_keyboard": True}:
                return {"ok": True, "result": {"message_id": 90}}
            return {"ok": True, "result": {"message_id": payload.get("message_id", 77)}}
        try:
            handled = forward.handle_message(
                {"chat": {"id": uid, "type": "private"}, "from": {"id": uid},
                 "message_id": 89, "text": "CONFIRM"},
                fake_tg, lambda user_id: True, {uid})
            self.assertTrue(handled)
            edit = next(payload for method, payload in calls if method == "editMessageText")
            self.assertEqual(edit["message_id"], 77)
            self.assertIn("Send the first source message", edit["text"])
            self.assertNotIn(("deleteMessage", {"chat_id": uid, "message_id": 77}), calls)
            self.assertIn(("deleteMessage", {"chat_id": uid, "message_id": 78}), calls)
            self.assertEqual(state["progress_message_id"], 77)
        finally:
            forward._STATES.pop(uid, None)

class ForwardRangeTests(unittest.TestCase):
    def test_range_endpoint_accepts_public_channel_link(self):
        calls = []

        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True, "result": {"id": -100987654321}}

        resolved = forward._source_channel_message(
            {"text": "https://t.me/example_channel/42"}, fake_tg
        )
        self.assertEqual(resolved, (-100987654321, 42))
        self.assertEqual(calls, [("getChat", {"chat_id": "@example_channel"})])

    def test_range_endpoint_accepts_private_channel_link(self):
        calls = []

        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True, "result": {"id": -100123456789}}

        resolved = forward._source_channel_message(
            {"text": "https://t.me/c/123456789/77?single"}, fake_tg
        )
        self.assertEqual(resolved, (-100123456789, 77))
        self.assertEqual(calls, [])

    def test_restores_cached_inline_keyboard_and_button_style(self):
        forward._SOURCE_MARKUP_CACHE.clear()
        keyboard = {
            "inline_keyboard": [[{
                "text": "Open",
                "url": "https://example.com",
                "style": "success",
            }]]
        }
        forward.cache_source_message({
            "chat": {"id": -100123, "type": "channel"},
            "message_id": 8,
            "reply_markup": keyboard,
        })
        calls = []

        def fake_tg(method, payload):
            calls.append((method, payload))
            if method == "copyMessage":
                return {"ok": True, "result": {"message_id": 508}}
            return {"ok": True}

        copied, records = forward._send_range(fake_tg, -100123, 8, 8, -100456)
        self.assertEqual(copied, 1)
        self.assertTrue(records[0]["ok"])
        self.assertEqual(calls[0][0], "copyMessage")
        self.assertEqual(_public_markup(calls[0][1]["reply_markup"]), keyboard)
        self.assertTrue(calls[0][1]["reply_markup"]["inline_keyboard"][0][0]["_preserve_button_content"])
        forward._SOURCE_MARKUP_CACHE.clear()

    def test_copy_retry_waits_are_short_without_changing_retry_count(self):
        forward._SOURCE_MARKUP_CACHE.clear()
        forward.cache_source_message({"chat": {"id": -100123, "type": "channel"}, "message_id": 88})
        calls = []
        def fake_tg(method, payload):
            calls.append(method)
            return {"ok": False, "description": "temporary Telegram error"}
        with patch.object(forward.time, "sleep") as sleep:
            copied, records = forward._send_range(fake_tg, -100123, 88, 88, -100456)
        self.assertEqual(calls, ["copyMessage"] * 4)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 1, 1])
        self.assertEqual(copied, 0)
        self.assertTrue(records[0]["halted"])
        forward._SOURCE_MARKUP_CACHE.clear()

    def test_copy_failure_is_reported_without_falling_back_to_forward(self):
        forward._SOURCE_MARKUP_CACHE.clear()
        keyboard = {"inline_keyboard": [[{"text": "Open", "url": "https://example.com"}]]}
        forward.cache_source_message({"chat": {"id": -100123, "type": "channel"}, "message_id": 9, "reply_markup": keyboard})
        calls = []

        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": False, "description": "unsupported markup"}

        with patch.object(forward.time, "sleep"):
            copied, records = forward._send_range(fake_tg, -100123, 9, 9, -100456)
        self.assertEqual(copied, 0)
        self.assertFalse(records[0]["ok"])
        self.assertTrue(records[0]["halted"])
        self.assertEqual([method for method, _ in calls], ["copyMessage"] * 4)
        forward._SOURCE_MARKUP_CACHE.clear()

    def test_copy_worker_uses_copy_wording_for_unexpected_failures(self):
        uid = 765438
        state = {
            "cancel_event": forward.threading.Event(),
            "destinations": [{"id": -100456, "title": "Target"}],
            "source_chat_id": -100123,
        }
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": 701}}

        with patch.object(forward, "_send_range", side_effect=RuntimeError("test failure")):
            forward._run_copy_job(fake_tg, uid, state, -100123, 1, 1, [-100456])

        error = next(payload for method, payload in calls if method == "sendMessage")
        self.assertEqual(error["text"], "Copy failed. Check logs and retry.")
    def test_persistent_keyboard_lookup_is_used_after_memory_cache_miss(self):
        forward._SOURCE_MARKUP_CACHE.clear()
        keyboard = {"inline_keyboard": [[{"text": "Read", "url": "https://example.com", "style": "primary"}]]}
        forward.set_source_markup_lookup(lambda chat_id, message_id: keyboard if (chat_id, message_id) == (-100123, 5) else None)
        calls = []

        def fake_tg(method, payload):
            calls.append((method, payload))
            if method == "copyMessage":
                return {"ok": True, "result": {"message_id": 505}}
            return {"ok": True, "result": {"message_id": 505}}

        copied, records = forward._send_range(fake_tg, -100123, 5, 5, -100456)
        self.assertEqual(copied, 1)
        self.assertEqual(records[0]["keyboard_status"], "restored")
        self.assertEqual(_public_markup(calls[0][1]["reply_markup"]), keyboard)
        forward.set_source_markup_lookup(None)
        forward._SOURCE_MARKUP_CACHE.clear()

    def test_range_recovers_and_preserves_each_message_keyboard(self):
        forward._SOURCE_MARKUP_CACHE.clear()
        keyboards = {
            21: {"inline_keyboard": [[{"text": "One", "url": "https://one.example"}]]},
            22: {"inline_keyboard": [[{"text": "Two A", "url": "https://two.example"}], [{"text": "Two B", "callback_data": "two"}]]},
            23: {"inline_keyboard": [[{"text": "Three", "url": "https://three.example", "style": "success"}]]},
        }
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "forwardMessage":
                message_id = payload["message_id"]
                return {"ok": True, "result": {"message_id": 900 + message_id, "reply_markup": keyboards[message_id]}}
            if method == "copyMessage":
                return {"ok": True, "result": {"message_id": 1000 + payload["message_id"]}}
            return {"ok": True}

        try:
            with patch.object(
                forward._PROBE_DELETE_POOL, "submit",
                side_effect=lambda fn, *args: fn(*args),
            ):
                copied, records = forward._send_range(
                    fake_tg, -100123, 21, 23, -100456, probe_chat_id=12345
                )
            self.assertEqual(copied, 3)
            self.assertTrue(all(item["ok"] for item in records))
            copies = [payload for method, payload in calls if method == "copyMessage"]
            self.assertEqual([_public_markup(payload["reply_markup"]) for payload in copies], [
                keyboards[21], keyboards[22], keyboards[23]
            ])
            probes = [payload for method, payload in calls if method == "forwardMessage"]
            self.assertEqual([payload["message_id"] for payload in probes], [21, 22, 23])
            deleted = [payload["message_id"] for method, payload in calls if method == "deleteMessage"]
            self.assertEqual(deleted, [921, 922, 923])
        finally:
            forward._SOURCE_MARKUP_CACHE.clear()

    def test_keyboard_probe_is_deleted_when_original_has_no_buttons(self):
        forward._SOURCE_MARKUP_CACHE.clear()
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "forwardMessage":
                return {"ok": True, "result": {"message_id": 777}}
            if method == "copyMessage":
                return {"ok": True, "result": {"message_id": 888}}
            return {"ok": True}

        with patch.object(
            forward._PROBE_DELETE_POOL, "submit",
            side_effect=lambda fn, *args: fn(*args),
        ):
            copied, records = forward._send_range(
                fake_tg, -100123, 31, 31, -100456, probe_chat_id=12345
            )
        self.assertEqual(copied, 1)
        self.assertTrue(records[0]["ok"])
        self.assertNotIn("reply_markup", next(payload for method, payload in calls if method == "copyMessage"))
        self.assertIn(("deleteMessage", {"chat_id": 12345, "message_id": 777}), calls)
        forward._SOURCE_MARKUP_CACHE.clear()

    def test_copies_each_message_sequentially_and_retries_rate_limit(self):
        calls = []
        rate_limited_once = {2: False}

        def fake_tg(method, payload):
            self.assertEqual(method, "copyMessage")
            message_id = payload["message_id"]
            calls.append(message_id)
            if message_id == 2 and not rate_limited_once[2]:
                rate_limited_once[2] = True
                return {
                    "ok": False,
                    "description": "Too Many Requests",
                    "parameters": {"retry_after": 1},
                }
            return {"ok": True, "result": {"message_id": 100 + message_id}}

        with patch.object(forward.time, "sleep"):
            copied, errors = forward._send_range(fake_tg, -100123, 1, 3, -100456)

        self.assertEqual(copied, 3)
        self.assertEqual([item["ok"] for item in errors], [True, True, True])
        self.assertEqual(calls, [1, 2, 2, 3])

    def test_copy_failure_retries_three_times_then_halts_without_skipping(self):
        calls = []

        def fake_tg(method, payload):
            calls.append((method, payload["message_id"]))
            if payload["message_id"] == 2:
                return {"ok": False, "description": "temporary Telegram error"}
            return {"ok": True, "result": {"message_id": 500 + payload["message_id"]}}

        with patch.object(forward.time, "sleep") as sleeper:
            copied, records = forward._send_range(fake_tg, -100123, 1, 3, -100456)

        self.assertEqual(copied, 1)
        self.assertEqual(calls, [
            ("copyMessage", 1),
            ("copyMessage", 2), ("copyMessage", 2),
            ("copyMessage", 2), ("copyMessage", 2),
        ])
        self.assertEqual(sleeper.call_count, 3)
        self.assertTrue(all(call.args == (1,) for call in sleeper.call_args_list))
        self.assertEqual([item["source_message_id"] for item in records], [1, 2])
        self.assertTrue(records[-1]["halted"])
        self.assertFalse(records[-1]["skipped"])
        self.assertIn("3 retries", records[-1]["error"])

    def test_probe_failure_retries_three_times_then_stops_before_copy(self):
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "forwardMessage":
                return {"ok": False, "description": "source temporarily unavailable"}
            raise AssertionError("copyMessage must not run when source inspection failed")

        with patch.object(forward.time, "sleep") as sleeper:
            copied, records = forward._send_range(
                fake_tg, -100123, 5, 7, -100456, probe_chat_id=12345
            )

        self.assertEqual(copied, 0)
        self.assertEqual([method for method, _ in calls], ["forwardMessage"] * 4)
        self.assertEqual(sleeper.call_count, 3)
        self.assertEqual([item["source_message_id"] for item in records], [5])
        self.assertTrue(records[0]["halted"])
        self.assertFalse(records[0]["skipped"])

    def test_deleted_source_probe_is_skipped_without_retry_and_range_continues(self):
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "forwardMessage" and payload["message_id"] == 2:
                return {"ok": False, "description": "Bad Request: message to forward not found"}
            if method == "forwardMessage":
                return {"ok": True, "result": {"message_id": 800 + payload["message_id"]}}
            if method == "copyMessage":
                return {"ok": True, "result": {"message_id": 900 + payload["message_id"]}}
            return {"ok": True}

        with patch.object(forward.time, "sleep") as sleeper:
            with patch.object(forward._PROBE_DELETE_POOL, "submit", side_effect=lambda fn, *args: fn(*args)):
                copied, records = forward._send_range(
                    fake_tg, -100123, 1, 3, -100456, probe_chat_id=12345
                )

        self.assertEqual(copied, 2)
        self.assertEqual([r["source_message_id"] for r in records], [1, 2, 3])
        self.assertEqual([r.get("skipped", False) for r in records], [False, True, False])
        self.assertFalse(any(r.get("halted") for r in records))
        self.assertEqual(sleeper.call_count, 0)
        self.assertEqual(
            [payload["message_id"] for method, payload in calls if method == "copyMessage"],
            [1, 3],
        )

    def test_deleted_source_copy_error_is_skipped_and_next_message_copied(self):
        calls = []

        def fake_tg(method, payload):
            calls.append((method, payload["message_id"]))
            if method == "copyMessage" and payload["message_id"] == 2:
                return {"ok": False, "description": "Bad Request: message to copy not found"}
            if method == "copyMessage":
                return {"ok": True, "result": {"message_id": 900 + payload["message_id"]}}
            return {"ok": True}

        with patch.object(forward.time, "sleep") as sleeper:
            copied, records = forward._send_range(fake_tg, -100123, 1, 3, -100456)

        self.assertEqual(copied, 2)
        self.assertEqual([r["source_message_id"] for r in records], [1, 2, 3])
        self.assertEqual([r.get("skipped", False) for r in records], [False, True, False])
        self.assertFalse(any(r.get("halted") for r in records))
        self.assertEqual(sleeper.call_count, 0)
        self.assertEqual(calls, [
            ("copyMessage", 1), ("copyMessage", 2), ("copyMessage", 3)
        ])

    def test_non_forwardable_sticker_probe_falls_back_to_copy_message(self):
        forward._SOURCE_MARKUP_CACHE.clear()
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "forwardMessage":
                return {
                    "ok": False,
                    "error_code": 400,
                    "description": "Bad Request: the message can't be forwarded",
                }
            if method == "copyMessage":
                return {"ok": True, "result": {"message_id": 905}}
            return {"ok": True}

        copied, records = forward._send_range(
            fake_tg, -100123, 5, 5, -100456, probe_chat_id=12345
        )
        self.assertEqual(copied, 1)
        self.assertTrue(records[0]["ok"])
        self.assertEqual(records[0]["keyboard_status"], "not_available")
        self.assertEqual(
            [method for method, _ in calls],
            ["forwardMessage", "copyMessage"],
        )
        self.assertEqual(calls[-1][1], {
            "chat_id": -100456,
            "from_chat_id": -100123,
            "message_id": 5,
        })
        forward._SOURCE_MARKUP_CACHE.clear()

    def test_range_always_inspects_each_message_even_when_keyboard_is_cached(self):
        keyboard = {"inline_keyboard": [[{"text": "Cached", "url": "https://example.com"}]]}
        forward._SOURCE_MARKUP_CACHE.clear()
        forward.cache_source_message({
            "chat": {"id": -100123, "type": "channel"},
            "message_id": 8,
            "reply_markup": keyboard,
        })
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "forwardMessage":
                return {"ok": True, "result": {"message_id": 900, "reply_markup": keyboard}}
            return {"ok": True, "result": {"message_id": 901}}

        try:
            with patch.object(forward._PROBE_DELETE_POOL, "submit", side_effect=lambda fn, *args: fn(*args)):
                copied, records = forward._send_range(
                    fake_tg, -100123, 8, 8, -100456, probe_chat_id=12345
                )
            self.assertEqual(copied, 1)
            self.assertEqual([method for method, _ in calls], [
                "forwardMessage", "deleteMessage", "copyMessage"
            ])
            self.assertEqual(_public_markup(calls[-1][1]["reply_markup"]), keyboard)
        finally:
            forward._SOURCE_MARKUP_CACHE.clear()

    def test_cancel_event_stops_copying_after_in_flight_message(self):
        import threading

        cancel_event = threading.Event()
        calls = []

        def fake_tg(method, payload):
            calls.append(payload["message_id"])
            cancel_event.set()
            return {"ok": True, "result": {"message_id": 500}}

        copied, errors = forward._send_range(
            fake_tg, -100123, 1, 20, -100456, cancel_event=cancel_event
        )
        self.assertEqual(copied, 1)
        self.assertEqual([item["ok"] for item in errors], [True])
        self.assertEqual(calls, [1])

    def test_cancel_command_sets_active_copy_event(self):
        import threading

        uid = 654321
        sent = []
        cancel_event = threading.Event()

        def fake_tg(method, payload):
            sent.append((method, payload))
            return {"ok": True, "result": {"message_id": 901}}

        forward._STATES[uid] = {
            "step": "copying",
            "bot_messages": [],
            "cancel_event": cancel_event,
        }
        try:
            handled = forward.handle_message(
                {
                    "chat": {"id": uid, "type": "private"},
                    "from": {"id": uid},
                    "message_id": 902,
                    "text": "/cancel",
                },
                fake_tg,
                lambda user_id: True,
                {uid},
            )
            self.assertTrue(handled)
            self.assertTrue(cancel_event.is_set())
            self.assertNotIn(uid, forward._STATES)
            self.assertTrue(any(
                method == "sendMessage" and "cancellation requested" in payload.get("text", "").lower()
                for method, payload in sent
            ))
        finally:
            forward._STATES.pop(uid, None)

    def test_cleanup_transients_preserves_active_flow_when_requested(self):
        uid = 765432
        state = {"step": "first", "bot_messages": [901]}
        forward._STATES[uid] = state
        calls = []

        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True}

        try:
            forward.cleanup_transients(fake_tg, uid, preserve_state=True)
            self.assertIs(forward._STATES.get(uid), state)
            self.assertEqual(state["step"], "first")
            self.assertFalse(any(method == "deleteMessage" and payload.get("message_id") == 901
                                 for method, payload in calls))
        finally:
            forward._STATES.pop(uid, None)

    def test_cancel_removes_active_forward_state_and_deletes_input(self):
        uid = 123456
        sent = []
        deleted = []

        def fake_tg(method, payload):
            sent.append((method, payload))
            if method == "deleteMessage":
                deleted.append(payload["message_id"])
            return {"ok": True, "result": {"message_id": 900}}

        forward._STATES[uid] = {
            "step": "first",
            "bot_messages": [901, 902],
        }
        try:
            handled = forward.handle_message(
                {
                    "chat": {"id": uid, "type": "private"},
                    "from": {"id": uid},
                    "message_id": 903,
                    "text": "/cancel",
                },
                fake_tg,
                lambda user_id: True,
                {uid},
            )
            self.assertTrue(handled)
            self.assertNotIn(uid, forward._STATES)
            self.assertEqual(set(deleted), {901, 902, 903})
            self.assertTrue(any(m == "sendMessage" and p.get("text") == "Copy cancelled."
                                for m, p in sent))
        finally:
            forward._STATES.pop(uid, None)

    def test_range_inspects_each_message_instead_of_bulk_keyboard_lookup(self):
        forward._SOURCE_MARKUP_CACHE.clear()
        keyboard = {"inline_keyboard": [[{"text": "Open", "url": "https://example.com"}]]}
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "forwardMessage":
                markup = keyboard if payload["message_id"] == 2 else None
                result = {"message_id": 800 + payload["message_id"]}
                if markup:
                    result["reply_markup"] = markup
                return {"ok": True, "result": result}
            return {"ok": True, "result": {"message_id": 500 + payload.get("message_id", 0)}}

        try:
            with patch.object(forward._PROBE_DELETE_POOL, "submit", side_effect=lambda fn, *args: fn(*args)):
                copied, records = forward._send_range(
                    fake_tg, -100123, 1, 3, -100456, probe_chat_id=12345
                )
            self.assertEqual(copied, 3)
            self.assertTrue(all(item["ok"] for item in records))
            self.assertEqual(
                [method for method, _ in calls],
                ["forwardMessage", "deleteMessage", "copyMessage"] * 3,
            )
            copies = [payload for method, payload in calls if method == "copyMessage"]
            self.assertNotIn("reply_markup", copies[0])
            self.assertEqual(_public_markup(copies[1]["reply_markup"]), keyboard)
            self.assertNotIn("reply_markup", copies[2])
        finally:
            forward._SOURCE_MARKUP_CACHE.clear()

    def test_completion_report_is_compact_and_uses_chat_titles(self):
        import threading
        uid = 223344
        state = {"cancel_event": threading.Event(), "source_title": "Source Chat", "destination_title": "Target Chat", "source_chat_id": -1001, "destination_id": -1002}
        forward._STATES[uid] = state
        sent = []
        def fake_tg(method, payload):
            sent.append((method, payload))
            if method == "copyMessage":
                return {"ok": True, "result": {"message_id": 700}}
            return {"ok": True, "result": {"message_id": 701}}
        try:
            forward._run_copy_job(fake_tg, uid, state, -1001, 1, 1, -1002)
            report = next(p["text"] for m, p in sent if m == "sendMessage")
            self.assertIn("Copy task complete.", report)
            self.assertIn("Source: Source Chat", report)
            self.assertIn("Destination: Target Chat", report)
            self.assertNotIn("Full records:", report)
            self.assertNotIn("Range:", report)
        finally:
            forward._STATES.pop(uid, None)


    def test_missing_source_metadata_keeps_existing_prompt_without_loop(self):
        uid = 123456
        sent = []
        state = {
            "step": "messages",
            "selection_mode": "one_by_one",
            "bot_messages": [901],
            "progress_message_id": 901,
            "destinations": [{"id": -100456, "title": "Target Chat"}],
            "messages_received": 0,
            "messages_delivered": 0,
            "messages_failed": 0,
        }
        forward._STATES[uid] = state

        def fake_tg(method, payload):
            sent.append((method, payload))
            return {"ok": True, "result": {"message_id": 902}}

        try:
            handled = forward.handle_message(
                {
                    "chat": {"id": uid, "type": "private"},
                    "from": {"id": uid},
                    "message_id": 903,
                    "text": "Forwarded message with hidden source",
                },
                fake_tg,
                lambda user_id: True,
                {uid},
            )
            self.assertTrue(handled)
            self.assertIs(forward._STATES.get(uid), state)
            self.assertEqual(state["bot_messages"], [901])
            self.assertFalse(any(method == "sendMessage" for method, _ in sent))
            self.assertEqual(
                [payload for method, payload in sent if method == "deleteMessage"],
                [{"chat_id": uid, "message_id": 903}],
            )
        finally:
            forward._STATES.pop(uid, None)

    def test_uncached_source_is_copied_directly_to_destination(self):
        forward._SOURCE_MARKUP_CACHE.clear()
        calls = []

        def fake_tg(method, payload):
            calls.append((method, payload))
            if method == "copyMessage":
                return {"ok": True, "result": {"message_id": 901}}
            return {"ok": True}

        copied, records = forward._send_range(fake_tg, -100123, 17, 17, -100456)
        self.assertEqual(copied, 1)
        self.assertTrue(records[0]["ok"])
        self.assertEqual([method for method, _ in calls], ["copyMessage"])
        self.assertEqual(calls[0][1]["chat_id"], -100456)
        self.assertEqual(calls[0][1]["from_chat_id"], -100123)
        self.assertEqual(calls[0][1]["message_id"], 17)
        forward._SOURCE_MARKUP_CACHE.clear()


    def test_cache_miss_uses_and_deletes_temporary_keyboard_probe(self):
        forward._SOURCE_MARKUP_CACHE.clear()
        calls = []

        def fake_tg(method, payload):
            calls.append((method, payload.copy()))
            if method == "forwardMessage":
                return {"ok": True, "result": {"message_id": 901}}
            return {"ok": True, "result": {"message_id": 902}}

        with patch.object(forward._PROBE_DELETE_POOL, "submit", side_effect=lambda fn, *args: fn(*args)):
            copied, records = forward._send_range(
                fake_tg, -100123, 17, 17, -100456, probe_chat_id=12345
            )
        self.assertEqual(copied, 1)
        self.assertTrue(records[0]["ok"])
        self.assertEqual(
            [method for method, _ in calls],
            ["forwardMessage", "deleteMessage", "copyMessage"],
        )
        self.assertEqual(calls[0][1], {
            "chat_id": 12345, "from_chat_id": -100123, "message_id": 17
        })
        self.assertEqual(calls[1][1], {"chat_id": 12345, "message_id": 901})
        self.assertEqual(calls[2][1]["chat_id"], -100456)
        self.assertEqual(calls[2][1]["from_chat_id"], -100123)
        self.assertNotIn("reply_markup", calls[2][1])
        forward._SOURCE_MARKUP_CACHE.clear()


    def test_range_copy_never_rewrites_count_variables(self):
        forward._SOURCE_MARKUP_CACHE.clear()
        calls = []

        def fake_tg(method, payload):
            calls.append((method, payload.copy()))
            return {"ok": True, "result": {"message_id": 900}}

        with patch.object(forward._PROBE_DELETE_POOL, "submit", side_effect=lambda fn, *args: fn(*args)):
            copied, records = forward._send_range(
                fake_tg, -100123, 17, 18, -100456, probe_chat_id=12345
            )
        self.assertEqual(copied, 2)
        self.assertTrue(all(record["ok"] for record in records))
        copies = [payload for method, payload in calls if method == "copyMessage"]
        self.assertEqual(len(copies), 2)
        self.assertEqual([method for method, _ in calls].count("forwardMessage"), 2)
        self.assertEqual([method for method, _ in calls].count("deleteMessage"), 2)
        self.assertTrue(all("text" not in payload for payload in copies))
        self.assertTrue(all("caption" not in payload for payload in copies))
        forward._SOURCE_MARKUP_CACHE.clear()



    def test_one_by_one_done_reports_immediate_delivery_totals(self):
        uid = 123456
        sent = []
        forward._STATES[uid] = {
            "step": "messages",
            "selection_mode": "one_by_one",
            "bot_messages": [],
            "messages_received": 4,
            "messages_delivered": 3,
            "messages_failed": 1,
        }
        def fake_tg(method, payload):
            sent.append((method, payload))
            return {"ok": True, "result": {"message_id": 901}}
        try:
            handled = forward.handle_message(
                {
                    "chat": {"id": uid, "type": "private"},
                    "from": {"id": uid},
                    "message_id": 902,
                    "text": "/done",
                },
                fake_tg,
                lambda user_id: True,
                {uid},
            )
            self.assertTrue(handled)
            self.assertNotIn(uid, forward._STATES)
            report = next(payload["text"] for method, payload in sent if method == "sendMessage")
            self.assertIn("Messages received: 4", report)
            self.assertIn("Delivered to all destinations: 3", report)
            self.assertIn("Partial/failed: 1", report)
        finally:
            forward._STATES.pop(uid, None)

if __name__ == "__main__":
    unittest.main()
