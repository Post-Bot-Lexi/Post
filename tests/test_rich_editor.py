import hashlib
import unittest
from unittest.mock import patch
import hmac
import json
import time
from urllib.parse import urlencode

from pathlib import Path

import bot


def _init_data(token, user_id, auth_date=None, signature="third-party-signature"):
    fields = {
        "auth_date": str(auth_date if auth_date is not None else int(time.time())),
        "query_id": "AAE-test-query",
        "signature": signature,
        "user": json.dumps({"id": user_id, "first_name": "Post Admin"}, separators=(",", ":")),
    }
    check_string = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret_key = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret_key, check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    return urlencode(fields)


def test_post_editor_auth_accepts_valid_admin_and_signature(monkeypatch):
    token = "123456:unit-test-token"
    monkeypatch.setattr(bot, "BOT_TOKEN", token)
    monkeypatch.setattr(bot, "ADMIN_IDS", {987654321})

    assert bot._post_editor_auth(_init_data(token, 987654321)) == 987654321


def test_post_editor_auth_rejects_tampering_and_non_admin(monkeypatch):
    token = "123456:unit-test-token"
    monkeypatch.setattr(bot, "BOT_TOKEN", token)
    monkeypatch.setattr(bot, "ADMIN_IDS", {987654321})

    valid = _init_data(token, 987654321)
    assert bot._post_editor_auth(valid.replace("Post+Admin", "Other+User")) is None
    assert bot._post_editor_auth(_init_data(token, 123456789)) is None


def test_post_editor_auth_rejects_expired_session(monkeypatch):
    token = "123456:unit-test-token"
    monkeypatch.setattr(bot, "BOT_TOKEN", token)
    monkeypatch.setattr(bot, "ADMIN_IDS", {987654321})

    expired = _init_data(token, 987654321, auth_date=int(time.time()) - 86401)
    assert bot._post_editor_auth(expired) is None


def test_post_editor_page_is_served():
    response = bot.app.test_client().get("/post-editor")
    assert response.status_code == 200
    assert b"Rich Text Editor" in response.data
    assert response.headers.get("Cache-Control", "").startswith("no-store")



def test_rich_payload_keeps_formatted_title(monkeypatch):
    monkeypatch.setattr(bot, "_button_state_sync", lambda draft: None)
    monkeypatch.setattr(bot, "build_published_keyboard", lambda rows, fmt=None: None)
    draft = {
        "id": "b2_test",
        "rich_title_format": "html",
        "rich_title_title_html": "<b>Formatted title</b>",
        "rich_title_content": "<p>Body</p>",
        "title": "Formatted title",
        "buttons": [],
        "rich_media": [],
    }

    method, payload = bot._rich_post_payload(draft, "-1001234567890")
    assert method == "sendRichMessage"
    assert payload["rich_message"]["html"] == "<h1><b>Formatted title</b></h1><p>Body</p>"


def test_rich_payload_wraps_inline_keyboard_markup(monkeypatch):
    keyboard = [[{"text": "Open", "url": "https://example.com"}]]
    monkeypatch.setattr(bot, "_button_state_sync", lambda draft: None)
    monkeypatch.setattr(bot, "build_published_keyboard", lambda rows, fmt=None: keyboard)
    draft = {
        "id": "b2_test",
        "rich_title_format": "html",
        "rich_title_content": "<p>Preview</p>",
        "buttons": [[{"text": "Open", "kind": "url", "url": "https://example.com"}]],
        "rich_media": [],
    }

    method, payload = bot._rich_post_payload(draft, "-1001234567890")

    assert method == "sendRichMessage"
    assert payload["reply_markup"] == {"inline_keyboard": keyboard}


def test_rich_payload_attaches_uploaded_media_by_reference(monkeypatch):
    monkeypatch.setattr(bot, "_button_state_sync", lambda draft: None)
    monkeypatch.setattr(bot, "build_published_keyboard", lambda rows, fmt=None: None)
    draft = {
        "id": "b2_test",
        "rich_title_format": "html",
        "rich_title_content": '<p>Photo</p><img src="tg://photo?id=rmi_1234567890abcdef"/>',
        "buttons": [],
        "rich_media": [{
            "id": "rmi_1234567890abcdef",
            "type": "photo",
            "file_id": "telegram-file-id",
        }],
    }

    method, payload = bot._rich_post_payload(draft, "-1001234567890")
    assert method == "sendRichMessage"
    assert payload["rich_message"]["media"] == [{
        "id": "rmi_1234567890abcdef",
        "media": {"type": "photo", "media": "telegram-file-id"},
    }]



def test_uploaded_media_preview_url_is_signed_and_same_origin(monkeypatch):
    token = "123456:unit-test-token"
    monkeypatch.setattr(bot, "BOT_TOKEN", token)
    monkeypatch.setattr(bot, "WEBHOOK_URL", "https://post.example.com/")
    url = bot._post_editor_media_preview_url(987654321, "b2_test", "rmi_test")
    assert url.startswith("https://post.example.com/api/post-editor/media-preview?token=")
    signed = url.split("token=", 1)[1]
    encoded, signature = signed.split(".", 1)
    expected = hmac.new(token.encode(), encoded.encode(), hashlib.sha256).hexdigest()
    assert hmac.compare_digest(expected, signature)



def test_rich_button_mode_renders_buttons_inside_rich_message(monkeypatch):
    button = {"text": "Open", "kind": "url", "url": "https://example.com", "style": "primary"}
    monkeypatch.setattr(bot, "_button_state_sync", lambda draft: [[button]])
    monkeypatch.setattr(bot, "_button_items_get", lambda draft: [button])
    monkeypatch.setattr(bot, "build_published_keyboard", lambda rows, fmt=None: (_ for _ in ()).throw(AssertionError("Inline keyboard must not be used in Rich mode")))
    draft = {
        "id": "b2_test",
        "title": "Post title",
        "rich_title_format": "html",
        "rich_title_content": "<p>Body</p>",
        "buttons_mode": "rich",
        "button_items": [button],
        "buttons": [[button]],
        "button_row_formats": [1],
        "rich_media": [],
    }

    method, payload = bot._rich_post_payload(draft, "-1001234567890")

    assert method == "sendRichMessage"
    assert '<tg-button type="url" url="https://example.com" style="primary">Open</tg-button>' in payload["rich_message"]["html"]
    assert "reply_markup" not in payload


def test_rich_button_mode_without_buttons_falls_back_to_normal_post(monkeypatch):
    draft = {"title": "Plain title", "buttons_mode": "rich", "button_items": [], "buttons": []}
    monkeypatch.setattr(bot, "_button_state_sync", lambda value: [[]])
    monkeypatch.setattr(bot, "_button_items_get", lambda value: [])
    assert bot._rich_post_payload(draft, "-1001234567890") is None


def test_title_menu_always_shows_virtual_editor_for_media_drafts(monkeypatch):
    monkeypatch.setattr(bot, "WEBHOOK_URL", "https://post.example.com")
    monkeypatch.setattr(bot, "_media_items_get", lambda draft: [{"type": "photo", "file_id": "file-id"}])
    text, rows = bot._post_title_menu("draft-1", {"id": "draft-1"})
    labels = [button["text"] for row in rows for button in row]
    callbacks = [button.get("callback_data") for row in rows for button in row]
    assert "ᴠɪʀᴛᴜᴀʟ ᴇᴅɪᴛᴏʀ" in labels
    assert "p_rich_post:draft-1" in callbacks
    assert "Remove the attached media" in text


def test_title_menu_uses_https_web_app_and_real_newlines(monkeypatch):
    monkeypatch.setattr(bot, "WEBHOOK_URL", "https://post.example.com/")
    monkeypatch.setattr(bot, "_media_items_get", lambda draft: [])
    text, rows = bot._post_title_menu("draft-2", {"id": "draft-2"})
    editor = next(button for row in rows for button in row if button["text"] == "ᴠɪʀᴛᴜᴀʟ ᴇᴅɪᴛᴏʀ")
    assert editor["web_app"]["url"] == "https://post.example.com/post-editor?draft_id=draft-2"
    assert "\\\\n" not in text
    assert "\n" in text

def test_ephemeral_keyboard_uses_private_callback_tokens_and_live_preview(monkeypatch):
    stored = []
    monkeypatch.setattr(bot, "_ephemeral_button_action_store", lambda token, button: stored.append((token, button)) or True)
    button = {"text": "Open", "kind": "url", "url": "https://example.com"}
    rows = bot._build_ephemeral_keyboard([[button]], preview=False)
    assert rows[0][0]["callback_data"].startswith("ep:")
    assert len(rows[0][0]["callback_data"].encode("utf-8")) <= 64
    assert stored[0][1]["url"] == "https://example.com"

    preview = bot._build_ephemeral_keyboard([[button]], preview=True)
    assert preview[0][0]["callback_data"].startswith("ep:preview_")
    assert len(stored) == 1


def test_ephemeral_callback_sends_url_action_only_to_clicking_user(monkeypatch):
    captured = {}
    monkeypatch.setattr(bot, "_ephemeral_button_action_load", lambda token: {
        "text": "Open", "kind": "url", "url": "https://example.com",
        "response_text": "Private link",
    })
    monkeypatch.setattr(bot, "tg", lambda method, payload: captured.update(method=method, payload=payload) or {"ok": True})
    cq = {
        "id": "callback-123",
        "data": "ep:0123456789abcdef01234567",
        "from": {"id": 12345},
        "message": {"chat": {"id": -1001234567890, "type": "supergroup"}},
    }

    bot._handle_ephemeral_button_callback(cq)

    assert captured["method"] == "sendMessage"
    payload = captured["payload"]
    assert payload["ephemeral_message_parameters"] == {"callback_query_id": "callback-123"}
    assert payload["text"] == "Private link"
    assert payload["reply_markup"]["inline_keyboard"][0][0]["url"] == "https://example.com"


def test_ephemeral_callback_rejects_channel_dm(monkeypatch):
    answered = {}
    monkeypatch.setattr(bot, "answer", lambda callback_id, text="", alert=False: answered.update(id=callback_id, text=text, alert=alert))
    monkeypatch.setattr(bot, "_ephemeral_button_action_load", lambda token: {"text": "Open", "kind": "callback"})
    bot._handle_ephemeral_button_callback({
        "id": "callback-456",
        "data": "ep:0123456789abcdef01234567",
        "message": {"chat": {"id": -10012345, "type": "supergroup", "is_direct_messages": True}},
    })
    assert answered["id"] == "callback-456"
    assert "channel direct messages" in answered["text"]


def test_ephemeral_rich_post_keeps_rich_content_and_uses_callback_keyboard(monkeypatch):
    button = {"text": "Open", "kind": "url", "url": "https://example.com"}
    monkeypatch.setattr(bot, "_button_state_sync", lambda draft: [[button]])
    monkeypatch.setattr(bot, "_button_items_get", lambda draft: [button])
    monkeypatch.setattr(bot, "_ephemeral_button_action_store", lambda token, item: True)
    draft = {
        "id": "b2_ephemeral",
        "title": "Post title",
        "rich_title_format": "html",
        "rich_title_content": "<p>Body</p>",
        "buttons_mode": "ephemeral",
        "button_items": [button],
        "buttons": [[button]],
        "rich_media": [],
    }

    method, payload = bot._rich_post_payload(draft, "-1001234567890")

    assert method == "sendRichMessage"
    assert payload["rich_message"]["html"] == "<h1>Post title</h1><p>Body</p>"
    trigger = payload["reply_markup"]["inline_keyboard"][0][0]
    assert trigger["callback_data"].startswith("ep:")
    assert "url" not in trigger

def test_ephemeral_standard_post_payload_uses_callback_buttons(monkeypatch):
    button = {"text": "Copy code", "kind": "copy", "copy_text": "ABC-123"}
    monkeypatch.setattr(bot, "_ephemeral_button_action_store", lambda token, item: True)
    draft = {
        "id": "b2_ephemeral_standard",
        "title": "Post title",
        "buttons_mode": "ephemeral",
        "button_items": [button],
        "buttons": [[button]],
        "button_row_formats": [1],
        "button_row_explicit": [True],
    }

    method, payload = bot.publish_payload(draft, "-1001234567890")

    assert method == "sendMessage"
    trigger = payload["reply_markup"]["inline_keyboard"][0][0]
    assert trigger["callback_data"].startswith("ep:")
    assert "copy_text" not in trigger


def test_buttons_menu_exposes_inline_ephemeral_toggle_and_response(monkeypatch):
    captured = {}
    monkeypatch.setattr(bot, "_builder_preview_refresh", lambda *args, **kwargs: None)
    monkeypatch.setattr(bot, "edit", lambda chat_id, mid, text, rows: captured.update(text=text, rows=rows) or {"ok": True})
    button = {"text": "Open", "kind": "url", "url": "https://example.com"}
    draft = {
        "id": "b2_menu",
        "created_by": 123,
        "buttons_mode": "ephemeral",
        "button_items": [button],
        "buttons": [[button]],
        "button_row_formats": [1],
        "button_row_explicit": [True],
    }

    bot.buttons_menu(123, 456, draft)
    labels = [item["text"] for row in captured["rows"] for item in row]
    callbacks = [item.get("callback_data") for row in captured["rows"] for item in row]
    assert "ᴇᴘʜᴇᴍᴇʀᴀʟ ʙᴜᴛᴛᴏɴꜱ" in labels
    assert any(value == "p_buttons_mode_toggle:b2_menu" for value in callbacks)
    assert "Mode: <b>Ephemeral</b>" in captured["text"]

    captured.clear()
    bot.button_settings_menu(123, 456, draft, 0)
    callbacks = [item.get("callback_data") for row in captured["rows"] for item in row]
    assert any(value == "p_btn_response:b2_menu:i:0" for value in callbacks)


def test_ephemeral_destination_accepts_channels(monkeypatch):
    monkeypatch.setattr(bot, "tg", lambda method, payload: {
        "ok": True, "result": {"type": "channel"}
    })
    assert bot._ephemeral_destination_error("-1001234567890") is None

class EphemeralButtonTests(unittest.TestCase):
    def test_ephemeral_keyboard_tokens_and_live_preview(self):
        stored = []
        button = {"text": "Open", "kind": "url", "url": "https://example.com"}
        with patch.object(bot, "_ephemeral_button_action_store", side_effect=lambda token, item: stored.append((token, item)) or True):
            rows = bot._build_ephemeral_keyboard([[button]], preview=False)
            preview = bot._build_ephemeral_keyboard([[button]], preview=True)
        self.assertTrue(rows[0][0]["callback_data"].startswith("ep:"))
        self.assertLessEqual(len(rows[0][0]["callback_data"].encode("utf-8")), 64)
        self.assertEqual(stored[0][1]["url"], "https://example.com")
        self.assertTrue(preview[0][0]["callback_data"].startswith("ep:preview_"))
        self.assertEqual(len(stored), 1)

    def test_ephemeral_callback_sends_private_url_response(self):
        captured = {}
        action = {"text": "Open", "kind": "url", "url": "https://example.com", "response_text": "Private link"}
        cq = {
            "id": "callback-123",
            "data": "ep:0123456789abcdef01234567",
            "from": {"id": 12345},
            "message": {"chat": {"id": -1001234567890, "type": "supergroup"}},
        }
        with patch.object(bot, "_ephemeral_button_action_load", return_value=action), patch.object(
            bot, "answer"
        ), patch.object(
            bot, "tg", side_effect=lambda method, payload: captured.update(method=method, payload=payload) or {"ok": True}
        ):
            bot._handle_ephemeral_button_callback(cq)
        self.assertEqual(captured["method"], "sendMessage")
        payload = captured["payload"]
        self.assertEqual(payload["ephemeral_message_parameters"], {"callback_query_id": "callback-123"})
        self.assertEqual(payload["text"], "Private link")
        self.assertEqual(payload["reply_markup"]["inline_keyboard"][0][0]["url"], "https://example.com")

    def test_ephemeral_rich_response_uses_send_rich_message(self):
        captured = {}
        action = {
            "text": "Details", "kind": "callback", "response_format": "html",
            "response_text": "<p><b>Private details</b></p>",
            "replace_callback_query_message": True,
        }
        cq = {
            "id": "callback-rich",
            "data": "ep:0123456789abcdef01234567",
            "message": {"chat": {"id": -1001234567890, "type": "supergroup"}},
        }
        with patch.object(bot, "_ephemeral_button_action_load", return_value=action), patch.object(
            bot, "answer"
        ), patch.object(
            bot, "tg", side_effect=lambda method, payload: captured.update(method=method, payload=payload) or {"ok": True}
        ):
            bot._handle_ephemeral_button_callback(cq)
        self.assertEqual(captured["method"], "sendRichMessage")
        self.assertEqual(captured["payload"]["rich_message"]["html"], "<p><b>Private details</b></p>")
        self.assertTrue(captured["payload"]["ephemeral_message_parameters"]["replace_callback_query_message"])

    def test_ephemeral_callback_can_replace_original_for_clicker(self):
        captured = {}
        action = {"text": "Close", "kind": "callback", "replace_callback_query_message": True}
        cq = {
            "id": "callback-replace",
            "data": "ep:0123456789abcdef01234567",
            "message": {"chat": {"id": -1001234567890, "type": "group"}},
        }
        with patch.object(bot, "_ephemeral_button_action_load", return_value=action), patch.object(
            bot, "answer"
        ), patch.object(
            bot, "tg", side_effect=lambda method, payload: captured.update(method=method, payload=payload) or {"ok": True}
        ):
            bot._handle_ephemeral_button_callback(cq)
        self.assertTrue(captured["payload"]["ephemeral_message_parameters"]["replace_callback_query_message"])

    def test_ephemeral_callback_rejects_channel_dm(self):
        answered = {}
        cq = {
            "id": "callback-456",
            "data": "ep:0123456789abcdef01234567",
            "message": {"chat": {"id": -10012345, "type": "supergroup", "is_direct_messages": True}},
        }
        with patch.object(bot, "answer", side_effect=lambda callback_id, text="", alert=False: answered.update(id=callback_id, text=text, alert=alert)), patch.object(
            bot, "_ephemeral_button_action_load", return_value={"text": "Open", "kind": "callback"}
        ):
            bot._handle_ephemeral_button_callback(cq)
        self.assertEqual(answered["id"], "callback-456")
        self.assertIn("channel direct messages", answered["text"])

    def test_ephemeral_rich_and_standard_payloads_use_callback_triggers(self):
        button = {"text": "Open", "kind": "url", "url": "https://example.com"}
        with patch.object(bot, "_button_state_sync", return_value=[[button]]), patch.object(
            bot, "_button_items_get", return_value=[button]
        ), patch.object(bot, "_ephemeral_button_action_store", return_value=True):
            draft = {
                "id": "b2_ephemeral", "title": "Post title", "rich_title_format": "html",
                "rich_title_content": "<p>Body</p>", "buttons_mode": "ephemeral",
                "button_items": [button], "buttons": [[button]], "rich_media": [],
            }
            method, payload = bot._rich_post_payload(draft, "-1001234567890")
            self.assertEqual(method, "sendRichMessage")
            trigger = payload["reply_markup"]["inline_keyboard"][0][0]
            self.assertTrue(trigger["callback_data"].startswith("ep:"))
            self.assertNotIn("url", trigger)

        copy_button = {"text": "Copy code", "kind": "copy", "copy_text": "ABC-123"}
        with patch.object(bot, "_ephemeral_button_action_store", return_value=True):
            method, payload = bot.publish_payload({
                "id": "b2_ephemeral_standard", "title": "Post title", "buttons_mode": "ephemeral",
                "button_items": [copy_button], "buttons": [[copy_button]],
                "button_row_formats": [1], "button_row_explicit": [True],
            }, "-1001234567890")
        self.assertEqual(method, "sendMessage")
        trigger = payload["reply_markup"]["inline_keyboard"][0][0]
        self.assertTrue(trigger["callback_data"].startswith("ep:"))
        self.assertNotIn("copy_text", trigger)

    def test_buttons_menu_exposes_mode_toggle_and_ephemeral_response(self):
        captured = {}
        button = {"text": "Open", "kind": "url", "url": "https://example.com"}
        draft = {
            "id": "b2_menu", "created_by": 123, "buttons_mode": "ephemeral",
            "button_items": [button], "buttons": [[button]],
            "button_row_formats": [1], "button_row_explicit": [True],
        }
        with patch.object(bot, "_builder_preview_refresh"), patch.object(
            bot, "edit", side_effect=lambda chat_id, mid, text, rows: captured.update(text=text, rows=rows) or {"ok": True}
        ):
            bot.buttons_menu(123, 456, draft)
            labels = [item["text"] for row in captured["rows"] for item in row]
            callbacks = [item.get("callback_data") for row in captured["rows"] for item in row]
            self.assertIn("ᴇᴘʜᴇᴍᴇʀᴀʟ ʙᴜᴛᴛᴏɴꜱ", labels)
            self.assertIn("p_buttons_mode_toggle:b2_menu", callbacks)
            self.assertIn("Mode: <b>Ephemeral</b>", captured["text"])
            captured.clear()
            bot.button_settings_menu(123, 456, draft, 0)
            callbacks = [item.get("callback_data") for row in captured["rows"] for item in row]
            self.assertIn("p_btn_response:b2_menu:i:0", callbacks)
            self.assertIn("p_btn_response_format:b2_menu:i:0", callbacks)
            self.assertIn("p_btn_ephemeral_replace:b2_menu:i:0", callbacks)

    def test_ephemeral_callback_webhook_bypasses_background_queue(self):
        payload = {
            "id": "callback-fast",
            "data": "ep:0123456789abcdef01234567",
            "from": {"id": 12345},
            "message": {"chat": {"id": -1001234567890, "type": "supergroup"}},
        }
        fake_query = type("FakeQuery", (), {"model_dump": lambda self, **kwargs: payload})()
        fake_update = type("FakeUpdate", (), {
            "callback_query": fake_query, "message": None, "channel_post": None, "edited_channel_post": None,
        })()
        calls = []
        with patch.object(bot, "REQUIRE_WEBHOOK_SECRET", False), patch.object(
            bot, "_ensure_aiogram_transport", return_value=True
        ), patch.object(bot.AiogramUpdate, "model_validate", return_value=fake_update), patch.object(
            bot, "answer", side_effect=lambda callback_id: calls.append(("ack", callback_id))
        ), patch.object(
            bot, "_handle_ephemeral_button_callback", side_effect=lambda cq: calls.append(("ephemeral",))
        ):
            response = bot.app.test_client().post("/webhook", json={"update_id": 999, "callback_query": payload})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(calls, [("ephemeral",)])

    def test_ephemeral_destination_accepts_channels(self):
        with patch.object(bot, "tg", return_value={"ok": True, "result": {"type": "channel"}}):
            self.assertIsNone(bot._ephemeral_destination_error("-1001234567890"))


def test_rich_markdown_buttons_preserve_markdown_format(monkeypatch):
    button={"text":"Open","kind":"url","url":"https://example.com"}
    monkeypatch.setattr(bot,"_button_state_sync",lambda draft:[[button]])
    monkeypatch.setattr(bot,"_button_items_get",lambda draft:[button])
    draft={"id":"b2_markdown_buttons","title":"Post title","rich_title_format":"markdown",
           "rich_title_content":"**Body**","buttons_mode":"rich","button_items":[button],
           "buttons":[[button]],"rich_media":[]}
    method,payload=bot._rich_post_payload(draft,"-1001234567890")
    assert method=="sendRichMessage"
    assert "markdown" in payload["rich_message"] and "html" not in payload["rich_message"]
    assert "**Body**" in payload["rich_message"]["markdown"]
    assert '<tg-button type="url" url="https://example.com">Open</tg-button>' in payload["rich_message"]["markdown"]


def test_rich_message_count_variables_are_replaced_in_body():
    draft={"id":"b2_rich_count","title":"Naruto Shippuden","rich_title_format":"html",
           "rich_title_content":"<p>Episode {395count}</p>","buttons_mode":"inline",
           "button_items":[],"buttons":[[]],"rich_media":[],"title_count":0}
    method,payload=bot.publish_payload(draft,"-1001234567890",count_value=1)
    assert method=="sendRichMessage"
    assert "Episode 395" in payload["rich_message"]["html"]
    assert "{395count}" not in payload["rich_message"]["html"]


def test_rich_delivery_edit_uses_edit_message_text_without_deleting_original(monkeypatch):
    calls=[]
    monkeypatch.setattr(bot,"tg",lambda method,payload:calls.append((method,payload)) or {"ok":True})
    result=bot._edit_delivery_message(
        {"method":"sendRichMessage","target":"-1001234567890","message_id":77},
        ("sendRichMessage",{"chat_id":"-1001234567890","rich_message":{"html":"<p>Updated</p>"}}))
    assert result["ok"] is True and len(calls)==1
    assert calls[0][0]=="editMessageText"
    assert calls[0][1]["message_id"]==77
    assert calls[0][1]["rich_message"]=={"html":"<p>Updated</p>"}
    assert calls[0][1]["reply_markup"]=={"inline_keyboard":[]}


def test_virtual_editor_uses_safe_editable_rich_html_controls():
    source = Path("features/rich_editor.html").read_text(encoding="utf-8")
    assert 'id="applyRawHtml"' in source
    assert "function sanitizeMarkup(" in source
    assert "walk(child);" in source
    assert "data-highlight" not in source
    assert "function insertHTML(html)" in source
    assert "new URL(url)" in source


class RichMessageRegressionTests(unittest.TestCase):
    def test_markdown_rich_buttons_keep_markdown_payload(self):
        button = {"text": "Open", "kind": "url", "url": "https://example.com"}
        with patch.object(bot, "_button_state_sync", return_value=[[button]]), \
             patch.object(bot, "_button_items_get", return_value=[button]):
            method, payload = bot._rich_post_payload({
                "id": "b2_markdown_ci", "title": "Heading",
                "rich_title_format": "markdown", "rich_title_content": "**Body**",
                "buttons_mode": "rich", "button_items": [button],
                "buttons": [[button]], "rich_media": [],
            }, "-1001234567890")
        self.assertEqual(method, "sendRichMessage")
        self.assertIn("markdown", payload["rich_message"])
        self.assertNotIn("html", payload["rich_message"])
        self.assertIn("**Body**", payload["rich_message"]["markdown"])
        self.assertIn("<tg-button-row", payload["rich_message"]["markdown"])

    def test_rich_body_counter_is_replaced(self):
        method, payload = bot.publish_payload({
            "id": "b2_count_ci", "title": "Naruto",
            "rich_title_format": "html", "rich_title_content": "<p>Episode {395count}</p>",
            "buttons_mode": "inline", "buttons": [[]], "button_items": [],
            "rich_media": [], "title_count": 0,
        }, "-1001234567890", count_value=1)
        self.assertEqual(method, "sendRichMessage")
        self.assertIn("Episode 395", payload["rich_message"]["html"])
        self.assertNotIn("{395count}", payload["rich_message"]["html"])

    def test_rich_delivery_edit_never_deletes_existing_message(self):
        calls = []
        with patch.object(bot, "tg", side_effect=lambda method, payload: calls.append((method, payload)) or {"ok": True}):
            result = bot._edit_delivery_message(
                {"method": "sendRichMessage", "target": "-1001234567890", "message_id": 77},
                ("sendRichMessage", {"rich_message": {"html": "<p>Updated</p>"}}),
            )
        self.assertTrue(result["ok"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "editMessageText")
        self.assertEqual(calls[0][1]["message_id"], 77)
        self.assertEqual(calls[0][1]["reply_markup"], {"inline_keyboard": []})

    def test_virtual_editor_html_tools_are_safe_and_editable(self):
        source = Path("features/rich_editor.html").read_text(encoding="utf-8")
        self.assertIn('id="applyRawHtml"', source)
        self.assertIn("walk(child);", source)
        self.assertNotIn("data-highlight", source)
        self.assertIn("new URL(url)", source)
