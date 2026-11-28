import bot


def test_buttons_menu_has_no_duplicate_format_and_exposes_rich_buttons(monkeypatch):
    draft = {"id": "draft-test", "created_by": 123, "button_items": [], "button_row_formats": [1]}
    monkeypatch.setattr(bot, "_button_state_sync", lambda value: None)
    monkeypatch.setattr(bot, "_button_items_get", lambda value: [])
    monkeypatch.setattr(bot, "_builder_preview_refresh", lambda *args, **kwargs: None)
    captured = {}
    def fake_edit(chat_id, mid, text, rows):
        captured["rows"] = rows
        return {"ok": True}
    monkeypatch.setattr(bot, "edit", fake_edit)
    bot.buttons_menu(123, 456, draft)
    callbacks = [button.get("callback_data", "") for row in captured["rows"] for button in row]
    labels = [button.get("text", "") for row in captured["rows"] for button in row]
    assert not any(value.startswith("p_btn_style:") for value in callbacks)
    assert not any("Format" in value for value in labels)
    assert any(value.startswith("p_buttons_rich_toggle:") for value in callbacks)
    assert "Rich Buttons" in labels
    assert any(value.startswith("p_button_format:") for value in callbacks)



def test_anime_releases_are_available_from_chat_menu_and_command():
    rows = bot.root_menu_rows(root_admin=True)
    callbacks = [button.get("callback_data") for row in rows for button in row]
    assert "alarms" in callbacks
    assert ("alarms", "Open anime releases and reminders") in bot.BOT_COMMANDS



def test_main_post_builder_supports_full_count_tokens_and_multiplier():
    cases = [
        ("{fullcount}", 3, "𝐄ᴘɪsᴏᴅᴇ: 3"),
        ("{full0count}", 1, "𝐄ᴘɪsᴏᴅᴇ: 01"),
        ("{full12count}", 1, "𝐄ᴘɪsᴏᴅᴇ: 12"),
        ("{fullcountx2}", 3, "𝐄ᴘɪsᴏᴅᴇ: 6"),
        ("{full0countx2}", 3, "𝐄ᴘɪsᴏᴅᴇ: 05"),
        ("{full02countx2}", 3, "𝐄ᴘɪsᴏᴅᴇ: 06"),
    ]
    for token, ordinal, expected in cases:
        rendered, _ = bot._replace_post_count(token, [], ordinal)
        assert rendered == expected


def test_main_post_builder_keeps_countx2_ordinal_math():
    rendered = [
        bot._replace_post_count("{countx2}", [], ordinal)[0]
        for ordinal in (1, 2, 3, 4)
    ]
    assert rendered == ["2", "4", "6", "8"]
