import asyncio
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

from features import anime
from features import anime_autolinks


class AnimeAutoLinkDistributionTests(unittest.TestCase):
    def test_range_distribution_forwards_source_ids_with_their_source_peer(self):
        source_peer = object()
        calls = []

        class FakeClient:
            async def forward_messages(self, destination, message_id, from_peer=None):
                calls.append((destination, message_id, from_peer))
                return "forwarded"

        result = asyncio.run(
            anime_autolinks._forward_range_message(FakeClient(), "HelperBot", source_peer, 321)
        )

        self.assertEqual(result, "forwarded")
        self.assertEqual(calls, [("HelperBot", 321, source_peer)])


class AnimeRangeApprovalTests(unittest.TestCase):
    def test_range_report_with_contiguous_complete_links_has_done(self):
        state={
            "posts":[{"text":"Episode {count}","reply_markup":{"inline_keyboard":[[{"text":"480p"}]]}}],
            "button_refs":[{"text":"480p"}],
            "range_episode_links":{1:{"480":"https://a.example"},2:{"480":"https://b.example"},3:{"480":"https://c.example"}},
            "count_start":1,
        }
        with patch.object(anime,"_bulk_count_spec",return_value=(1,1)):
            report,episodes,complete,missing=anime._anime_range_report_text(state)
        self.assertTrue(complete)
        self.assertEqual(episodes,[1,2,3])
        self.assertEqual(missing,[])
        self.assertIn("Press Done",report)

    def test_range_report_blocks_done_when_middle_episode_missing(self):
        state={
            "posts":[{"text":"Episode {count}","reply_markup":{"inline_keyboard":[[{"text":"480p"}]]}}],
            "button_refs":[{"text":"480p"}],
            "range_episode_links":{1:{"480":"https://a.example"},3:{"480":"https://c.example"}},
            "count_start":1,
        }
        with patch.object(anime,"_bulk_count_spec",return_value=(1,1)):
            report,episodes,complete,missing=anime._anime_range_report_text(state)
        self.assertFalse(complete)
        self.assertEqual(episodes,[1,2,3])
        self.assertEqual(missing,[(2,["480"])])
        self.assertIn("Missing links: 2 (480)",report)


    def test_range_report_blocks_done_when_scan_issues_exist_even_for_manual_scan(self):
        state = {
            "posts":[{"text":"Episode {count}", "reply_markup":{"inline_keyboard":[[{"text":"480p"}]]}}],
            "button_refs":[{"text":"480p"}],
            "range_episode_links":{1:{"480":"https://a.example"}},
            "range_scan_issues":["Conflicting duplicate link for Episode 1 480"],
        }
        report, episodes, complete, missing = anime._anime_range_report_text(state)
        self.assertEqual(episodes, [1])
        self.assertEqual(missing, [])
        self.assertFalse(complete)
        self.assertIn("Link detection issues", report)
        self.assertNotIn("Press Done", report)

    def test_bare_manual_url_maps_to_first_expected_slot_when_scan_found_nothing(self):
        state = {
            "posts": [{
                "text": "Episode {0count}",
                "reply_markup": {"inline_keyboard": [[{"text": "720p"}]]},
            }],
            "button_refs": [{"text": "720p"}],
            "range_episode_links": {},
            "range_scan_failed_ids": [100],
            "range_scan_issues": ["Source message 100: link not detected"],
        }

        episode, quality, error = anime._manual_range_link_target(
            state, "https://t.me/FileBot?start=episode1",
        )

        self.assertEqual((episode, quality, error), (1, "720", ""))

    def test_bare_manual_url_advances_episode_after_current_link_is_filled(self):
        state = {
            "posts": [{
                "text": "Episode {0count}",
                "reply_markup": {"inline_keyboard": [[{"text": "720p"}]]},
            }],
            "button_refs": [{"text": "720p"}],
            "range_episode_links": {1: {"720": "https://t.me/FileBot?start=one"}},
        }

        episode, quality, error = anime._manual_range_link_target(
            state, "https://t.me/FileBot?start=two",
        )

        self.assertEqual((episode, quality, error), (2, "720", ""))

    def test_manual_link_without_count_requires_explicit_episode_when_none_found(self):
        state = {
            "posts": [{
                "text": "Special",
                "reply_markup": {"inline_keyboard": [[{"text": "720p"}]]},
            }],
            "button_refs": [{"text": "720p"}],
            "range_episode_links": {},
        }

        episode, quality, error = anime._manual_range_link_target(
            state, "https://t.me/FileBot?start=one",
        )

        self.assertIsNone(episode)
        self.assertIsNone(quality)
        self.assertIn("Include the episode number", error)


class AnimeCountTests(unittest.TestCase):
    def test_count_ordinal_starts_at_one_and_token_sets_its_own_start(self):
        cases = [
            ("{count}", 1),
            ("{5count}", 1),
            ("{04count}", 1),
            ("{0count}", 1),
        ]
        for token, expected in cases:
            with self.subTest(token=token):
                start, error = anime._count_start([{"text": "Episode " + token}])
                self.assertEqual(start, expected)
                self.assertEqual(error, "")

    def test_count_padding_matches_main_post_builder(self):
        self.assertEqual(anime._replace_count("{count}", 5), "5")
        self.assertEqual(anime._replace_count("{5count}", 5), "9")
        self.assertEqual(anime._replace_count("{04count}", 5), "08")
        self.assertEqual(anime._replace_count("{0count}", 5), "05")

    def test_three_digit_count_token_uses_main_builder_start_rules(self):
        start, error = anime._count_start([{"caption": "Episode {010count}"}])
        self.assertEqual(start, 1)
        self.assertEqual(error, "")
        self.assertEqual(anime._replace_count("Episode {010count}", 1), "Episode 010")

    def test_count_replacement_preserves_bold_italic_and_monospace_entities(self):
        text = "😀 Episode {04count}!"
        token_start = len("😀 Episode ".encode("utf-16-le")) // 2
        token_length = len("{04count}".encode("utf-16-le")) // 2
        entities = [
            {"type": "bold", "offset": token_start, "length": token_length},
            {"type": "italic", "offset": token_start, "length": token_length},
            {"type": "code", "offset": token_start, "length": token_length},
        ]
        rendered, updated = anime._replace_count_entities(text, entities, 5)
        self.assertEqual(rendered, "😀 Episode 08!")
        self.assertEqual([item["type"] for item in updated], ["bold", "italic", "code"])
        self.assertTrue(all(item["offset"] == token_start and item["length"] == 2 for item in updated))

    def test_count_replacement_accepts_spaces_inside_token(self):
        self.assertEqual(anime._replace_count("{ 04 count }", 5), "08")

    def test_setting_anime_button_url_preserves_style_and_icon(self):
        post = {
            "reply_markup": {
                "inline_keyboard": [[{
                    "text": "Watch",
                    "callback_data": "old-action",
                    "style": "success",
                    "icon_custom_emoji_id": "123456",
                }]]
            }
        }
        self.assertTrue(anime._set_button_url(post, {"row": 0, "index": 0, "text": "Watch"}, "tg://resolve?domain=example"))
        button = post["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(button["url"], "tg://resolve?domain=example")
        self.assertEqual(button["style"], "success")
        self.assertEqual(button["icon_custom_emoji_id"], "123456")
        self.assertTrue(button["_preserve_button_content"])
        self.assertEqual(button["text"], "Watch")
        self.assertNotIn("callback_data", button)

    def test_prepare_links_initializes_counter_before_first_round(self):
        state = {
            "posts": [{"text": "Episode {5count}", "reply_markup": {"inline_keyboard": []}}],
            "count": 0,
        }
        error = anime._prepare_links(state)
        self.assertEqual(error, "")
        self.assertEqual(state["count"], 0)
        self.assertEqual(state["step"], "links")



    def test_starting_at_final_quality_keeps_1080p_without_quality_shift(self):
        state = {
            "posts": [{"text": "{quality}"}],
            "destinations": [{"id": -100123, "title": "Target"}],
            "count": 0,
            "quality_start": 2,
            "quality_shift": 0,
            "quality_count": 0,
            "button_refs": [],
        }
        stages = []
        def fake_send(tg, destination, post, count_value, quality_stage=0):
            stages.append(quality_stage)
            return {"ok": True, "result": {"message_id": 777}}
        with patch.object(anime, "_send_post_with_retry", side_effect=fake_send), patch.object(anime, "_persist_state", return_value=True), patch.object(anime, "_delete_saved_state"):
            anime._send_round(lambda method, payload: {"ok": True}, 12345, state)
        self.assertEqual(stages, [2])


    def test_reset_clears_all_per_post_count_and_quality_counters(self):
        uid = 12345
        state = {
            "step": "links",
            "posts": [{"text": "One"}, {"text": "Two"}],
            "count": 5,
            "quality_count": 3,
            "post_counts": [5, 5],
            "post_quality_counts": [3, 3],
            "round_deliveries": {},
            "prompt_ids": [],
        }
        anime._STATES[uid] = state
        try:
            with patch.object(anime, "_persist_state", return_value=True), \
                 patch.object(anime, "_delete"), \
                 patch.object(anime, "_send_prompt"):
                handled = anime.handle_message(
                    {"chat": {"id": uid, "type": "private"}, "from": {"id": uid}, "message_id": 91, "text": "/reset"},
                    lambda method, payload: {"ok": True}, lambda user_id: True, {uid},
                )
            self.assertTrue(handled)
            self.assertEqual(state["count"], 0)
            self.assertEqual(state["quality_count"], 0)
            self.assertEqual(state["post_counts"], [0, 0])
            self.assertEqual(state["post_quality_counts"], [0, 0])
        finally:
            anime._STATES.pop(uid, None)

    def test_cancel_button_stops_anime_destination_picker(self):
        uid = 12345
        calls = []
        state = {"step": "destination", "prompt_ids": [88], "destinations": []}
        anime._STATES[uid] = state
        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True, "result": {"message_id": 99}}
        try:
            handled = anime.handle_message(
                {"chat": {"id": uid, "type": "private"}, "from": {"id": uid}, "message_id": 90, "text": "Cancel"},
                fake_tg, lambda user_id: True, {uid},
            )
            self.assertTrue(handled)
            self.assertNotIn(uid, anime._STATES)
            self.assertTrue(any(m == "sendMessage" and p.get("text") == "Anime process cancelled." for m, p in calls))
        finally:
            anime._STATES.pop(uid, None)


    def test_cancel_command_deletes_active_and_queued_starter_messages(self):
        uid = 12345
        calls = []
        active = {
            "step": "queue_confirm", "queue_mode": True, "prompt_ids": [88],
            "animeT_starter_messages": [{"chat_id": uid, "message_id": 101}],
        }
        anime._STATES[uid] = active
        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True, "result": {"message_id": 99}}
        try:
            with patch.object(anime, "_anime_queue_delete_starters", return_value=True) as cleanup_queued_starters, \
                 patch.object(anime, "_anime_queue_clear", return_value=True):
                handled = anime.handle_message(
                    {"chat": {"id": uid, "type": "private"}, "from": {"id": uid},
                     "message_id": 90, "text": "/cancel"},
                    fake_tg, lambda user_id: True, {uid},
                )
            self.assertTrue(handled)
            deleted = [p["message_id"] for m, p in calls if m == "deleteMessage"]
            self.assertIn(101, deleted)
            self.assertNotIn(202, deleted)
            cleanup_queued_starters.assert_called_once_with(fake_tg, uid)
            self.assertNotIn(uid, anime._STATES)
            self.assertTrue(any(m == "sendMessage" and p.get("text") == "Anime process cancelled." for m, p in calls))
        finally:
            anime._STATES.pop(uid, None)

    def test_partial_destination_delivery_stops_anime_before_next_round(self):
        state = {
            "posts": [{"text": "post", "reply_markup": {"inline_keyboard": [[{"text": "Open", "url": "https://example.com"}]]}}],
            "destinations": [{"id": -1001, "title": "First"}, {"id": -1002, "title": "Second"}],
            "count": 0,
            "quality_start": 0,
            "quality_shift": 0,
            "quality_count": 0,
            "button_refs": [{"post_index": 0, "row": 0, "index": 0, "text": "Open"}],
        }
        calls = []
        def fake_send(tg, destination, post, count_value, quality_stage=0):
            return {"ok": destination == -1001, "result": {"message_id": 77}, "description": "blocked" if destination != -1001 else ""}
        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True, "result": {"message_id": 88}}
        with patch.object(anime, "_send_post_with_retry", side_effect=fake_send), patch.object(anime, "_persist_state", return_value=True), patch.object(anime, "_delete_saved_state") as delete_state, patch.object(anime, "_ask_link") as ask_link:
            anime._send_round(fake_tg, 12345, state)
        delete_state.assert_not_called()
        ask_link.assert_not_called()
        self.assertEqual(state["step"], "paused_delivery")
        self.assertIn("-1001:0", state["round_deliveries"])
        reports = [payload["text"] for method, payload in calls if method == "sendMessage"]
        self.assertTrue(any("delivery paused" in report.lower() for report in reports))


    def test_each_anime_post_has_an_independent_count(self):
        state = {
            "posts": [{"text": "First {count}"}, {"text": "Second {count}"}],
            "destinations": [{"id": -1001, "title": "Target"}],
            "count": 0,
            "quality_start": 0,
            "quality_shift": 0,
            "quality_count": 0,
            "button_refs": [],
        }
        values = []
        def fake_send(tg, destination, post, count_value, quality_stage=0):
            values.append(count_value)
            return {"ok": True, "result": {"message_id": 700 + len(values)}}
        with patch.object(anime, "_send_post_with_retry", side_effect=fake_send), patch.object(anime, "_persist_state", return_value=True), patch.object(anime.time, "sleep"), patch.object(anime, "_delete_saved_state"):
            anime._send_round(lambda method, payload: {"ok": True}, 12345, state)
            self.assertEqual(values, [1, 1])
            values.clear()
            anime._send_round(lambda method, payload: {"ok": True}, 12345, state)
        self.assertEqual(values, [2, 2])
        self.assertEqual(state["post_counts"], [2, 2])

    def test_multiple_qualities_sends_all_qualities_per_episode_before_advancing_count(self):
        state = {
            "posts": [{"text": "Episode {full0count} {quality}", "reply_markup": {"inline_keyboard": [[{"text": "Open", "url": "https://example.com"}]]}}],
            "destinations": [{"id": -1001, "title": "Target"}],
            "count": 0,
            "quality_start": 0,
            "quality_final": 2,
            "quality_mode": "multiple",
            "button_refs": [{"post_index": 0, "row": 0, "index": 0, "text": "Open"}],
            "round_deliveries": {},
            "prompt_ids": [],
        }
        sent = []
        def fake_send(tg, destination, post, count_value, quality_stage=0):
            sent.append((count_value, quality_stage))
            return {"ok": True, "result": {"message_id": 900 + len(sent)}}
        with patch.object(anime, "_send_post_with_retry", side_effect=fake_send), \
             patch.object(anime, "_persist_state", return_value=True), \
             patch.object(anime, "_cleanup_prompt"), \
             patch.object(anime, "_ask_link"), \
             patch.object(anime.time, "sleep"):
            anime._send_round(lambda method, payload: {"ok": True}, 12345, state)
            anime._send_round(lambda method, payload: {"ok": True}, 12345, state)
        self.assertEqual(sent, [(1, 0), (1, 1), (1, 2), (2, 0), (2, 1), (2, 2)])
        self.assertEqual(state["post_counts"], [2])
        self.assertEqual(state["count"], 2)
        self.assertEqual(state["round_deliveries"], {})
        rendered, _ = anime._replace_count_entities("{fullcountx2}", [], 2)
        self.assertEqual(rendered, "𝐄ᴘɪsᴏᴅᴇ: 4")

    def test_multiple_qualities_retry_skips_already_delivered_quality(self):
        state = {
            "posts": [{"text": "Episode {count} {quality}", "reply_markup": {"inline_keyboard": [[{"text": "Open", "url": "https://example.com"}]]}}],
            "destinations": [{"id": -1001, "title": "Target"}],
            "count": 0,
            "quality_start": 0,
            "quality_final": 2,
            "quality_mode": "multiple",
            "button_refs": [{"post_index": 0, "row": 0, "index": 0, "text": "Open"}],
            "round_deliveries": {"-1001:0:0": {"message_id": 901}},
            "prompt_ids": [],
        }
        sent = []
        def fake_send(tg, destination, post, count_value, quality_stage=0):
            sent.append((count_value, quality_stage))
            return {"ok": True, "result": {"message_id": 910 + len(sent)}}
        with patch.object(anime, "_send_post_with_retry", side_effect=fake_send), \
             patch.object(anime, "_persist_state", return_value=True), \
             patch.object(anime, "_cleanup_prompt"), \
             patch.object(anime, "_ask_link"), \
             patch.object(anime.time, "sleep"):
            anime._send_round(lambda method, payload: {"ok": True}, 12345, state)
        self.assertEqual(sent, [(1, 1), (1, 2)])
        self.assertEqual(state["post_counts"], [1])

    def test_each_anime_post_tracks_quality_shift_independently(self):
        state = {
            "posts": [{"text": "{quality} {count}"}, {"text": "{quality} {count}"}],
            "destinations": [{"id": -1001, "title": "Target"}],
            "count": 0,
            "quality_start": 0,
            "quality_shift": 2,
            "quality_count": 0,
            "post_counts": [0, 0],
            "post_quality_counts": [0, 0],
            "button_refs": [],
        }
        sent = []
        def fake_send(tg, destination, post, count_value, quality_stage=0):
            sent.append((count_value, quality_stage))
            return {"ok": True, "result": {"message_id": 800 + len(sent)}}
        with patch.object(anime, "_send_post_with_retry", side_effect=fake_send), patch.object(anime, "_persist_state", return_value=True), patch.object(anime.time, "sleep"), patch.object(anime, "_delete_saved_state"):
            anime._send_round(lambda method, payload: {"ok": True}, 12345, state)
        self.assertEqual(sent, [(1, 0), (1, 0)])
        self.assertEqual(state["post_quality_counts"], [1, 1])


    def test_anime_sends_same_post_to_destinations_in_parallel(self):
        destinations = [
            {"id": -1001, "title": "First"},
            {"id": -1002, "title": "Second"},
        ]
        post = {"text": "Same post"}
        sent = []
        def fake_send(tg, destination, payload, count_value, quality_stage=0):
            sent.append((destination, payload, count_value, quality_stage))
            return {"ok": True, "result": {"message_id": destination}}
        with patch.object(anime, "_send_post_with_retry", side_effect=fake_send):
            results = anime._send_destinations_parallel(
                lambda method, payload: {"ok": True}, destinations, post, 3, 2
            )
        self.assertEqual([item[1] for item in results], [-1001, -1002])
        self.assertEqual([item[0] for item in sent], [-1001, -1002])
        self.assertTrue(all(item[1] == post and item[2:] == (3, 2) for item in sent))

    def test_anime_retries_telegram_errors_every_twenty_seconds(self):
        results = [
            {"ok": False, "error_code": 429, "parameters": {"retry_after": 7}},
            {"ok": False, "error_code": 500, "description": "server error"},
            {"ok": False, "description": "Read timed out"},
            {"ok": True, "result": {"message_id": 55}},
        ]
        with patch.object(anime, "_send_post", side_effect=results) as send_post, patch.object(anime, "_wait_destination_send_slot"), patch.object(anime.time, "sleep") as sleep:
            result = anime._send_post_with_retry(lambda method, payload: {}, -100123, {"text": "post"}, 1)
        self.assertTrue(result["ok"])
        self.assertEqual(send_post.call_count, 4)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [20, 20, 20])

    def test_anime_full_count_and_quality_variables_cover_all_formats(self):
        self.assertEqual(anime._replace_count("{fullcount}", 3), "𝐄ᴘɪsᴏᴅᴇ: 3")
        self.assertEqual(anime._replace_count("{full0count}", 1), "𝐄ᴘɪsᴏᴅᴇ: 01")
        self.assertEqual(anime._replace_count("{full12count}", 1), "𝐄ᴘɪsᴏᴅᴇ: 12")
        self.assertEqual(anime._replace_count("{fullcountx2}", 3), "𝐄ᴘɪsᴏᴅᴇ: 6")
        self.assertEqual(anime._replace_count("{full0countx2}", 3), "𝐄ᴘɪsᴏᴅᴇ: 05")
        rendered, _ = anime._replace_count_entities(
            "{fullquality} | {fullqualityd}", [], 1, 1
        )
        self.assertEqual(rendered, "𝐐ᴜᴀʟɪᴛʏ: 720p | 𝐐ᴜᴀʟɪᴛʏ: 720p [HD]")
        rendered, _ = anime._replace_count_entities("{fullqualityd}", [], 1, 3)
        self.assertEqual(rendered, "𝐐ᴜᴀʟɪᴛʏ: 4K [UHD]")

    def test_one_by_one_uses_reply_metadata_for_exact_quality_button(self):
        uid = 98765
        state = {
            "step": "links",
            "posts": [{"text": "Episode {0count}", "reply_markup": {"inline_keyboard": [[
                {"text": "480p SD", "url": "https://old/480"},
                {"text": "720p HD", "url": "https://old/720"},
                {"text": "1080p FHD", "url": "https://old/1080"},
            ]]}}],
            "button_refs": [
                {"post_index": 0, "row": 0, "index": 0, "text": "480p SD"},
                {"post_index": 0, "row": 0, "index": 1, "text": "720p HD"},
                {"post_index": 0, "row": 0, "index": 2, "text": "1080p FHD"},
            ],
            "link_received_indices": [],
            "link_index": 0,
            "count": 0,
            "prompt_ids": [],
        }
        anime._STATES[uid] = state
        msg = {
            "chat": {"id": uid, "type": "private"},
            "from": {"id": uid},
            "message_id": 501,
            "text": "https://t.me/filebot?start=abc",
            "reply_to_message": {"caption": "𝐄ᴘɪsᴏᴅᴇ: 01\n𝐐ᴜᴀʟɪᴛʏ: 720p [HD]"},
        }
        try:
            with patch.object(anime, "_persist_state", return_value=True), \
                 patch.object(anime, "_cleanup_prompt"), \
                 patch.object(anime, "_ask_link"):
                handled = anime.handle_message(msg, lambda method, payload: {"ok": True}, lambda user_id: True, {uid})
            self.assertTrue(handled)
            buttons = state["posts"][0]["reply_markup"]["inline_keyboard"][0]
            self.assertEqual(buttons[0]["url"], "https://old/480")
            self.assertEqual(buttons[1]["url"], "https://t.me/filebot?start=abc")
            self.assertEqual(buttons[2]["url"], "https://old/1080")
        finally:
            anime._STATES.pop(uid, None)

    def test_one_by_one_rejects_episode_mismatch_without_mapping_link(self):
        uid = 98766
        state = {
            "step": "links",
            "posts": [{"text": "Episode {0count}", "reply_markup": {"inline_keyboard": [[
                {"text": "720p HD", "url": "https://old/720"},
            ]]}}],
            "button_refs": [{"post_index": 0, "row": 0, "index": 0, "text": "720p HD"}],
            "link_received_indices": [],
            "count": 0,
            "prompt_ids": [],
        }
        anime._STATES[uid] = state
        msg = {
            "chat": {"id": uid, "type": "private"},
            "from": {"id": uid},
            "message_id": 502,
            "text": "https://t.me/filebot?start=abc",
            "reply_to_message": {"caption": "Episode: 02\nQuality: 720p"},
        }
        try:
            with patch.object(anime, "_persist_state", return_value=True), \
                 patch.object(anime, "_send_prompt") as prompt:
                handled = anime.handle_message(msg, lambda method, payload: {"ok": True}, lambda user_id: True, {uid})
            self.assertTrue(handled)
            self.assertEqual(state["posts"][0]["reply_markup"]["inline_keyboard"][0][0]["url"], "https://old/720")
            prompt.assert_called_once()
        finally:
            anime._STATES.pop(uid, None)

    def test_bulk_parser_accepts_styled_episode_and_quality_without_aliases(self):
        caption = "𝐄ᴘɪsᴏᴅᴇ: 012  |  𝐐ᴜᴀʟɪᴛʏ: 720p"
        self.assertEqual(anime._bulk_detect_episode(caption), 12)
        self.assertEqual(anime._bulk_detect_quality(caption), "720")
        self.assertEqual(anime._bulk_detect_quality("Episode 3 - 1080p"), "1080")
        self.assertEqual(anime._bulk_detect_quality("EP 04 4K UHD"), "4k")
        self.assertEqual(anime._bulk_detect_quality("Episode 1 - 480p"), "480")

    def test_bulk_link_extracts_url_and_reply_caption(self):
        msg = {
            "text": "https://t.me/filebot?start=abc",
            "reply_to_message": {"caption": "Episode: 05\nQuality: 720p"},
        }
        url, metadata = anime._bulk_extract_link(msg)
        self.assertEqual(url, "https://t.me/filebot?start=abc")
        self.assertEqual(anime._bulk_detect_episode(metadata), 5)
        self.assertEqual(anime._bulk_detect_quality(metadata), "720")

    def test_bulk_link_extracts_metadata_below_url_in_same_message(self):
        msg = {
            "text": "https://t.me/filebot?start=episode05\n\nEpisode: 05\nQuality: 720p",
        }
        url, metadata = anime._bulk_extract_link(msg)
        self.assertEqual(url, "https://t.me/filebot?start=episode05")
        self.assertEqual(anime._bulk_detect_episode(metadata), 5)
        self.assertEqual(anime._bulk_detect_quality(metadata), "720")

    def test_bulk_extracts_each_inline_button_url_with_its_own_quality(self):
        message = {
            "caption": "Episode 12",
            "reply_markup": {"inline_keyboard": [[
                {"text": "480p", "url": "https://t.me/FileBot?start=ep12_480"},
                {"text": "720p", "url": "https://telegram.me/FileBot?start=ep12_720"},
                {"text": "1080p", "url": "https://example.com/get?id=ep12_1080"},
                {"text": "4K", "url": "tg://resolve?domain=FileBot&start=ep12_4k"},
            ]]},
        }
        links = anime._bulk_extract_links(message)
        self.assertEqual(len(links), 4)
        self.assertEqual(
            [(anime._bulk_detect_episode(meta), anime._bulk_detect_quality(meta)) for _, meta in links],
            [(12, "480"), (12, "720"), (12, "1080"), (12, "4k")],
        )

    def test_bulk_extracts_multiple_urls_from_text_and_bare_domains(self):
        message = {
            "text": "Episode 7 720p\nhttps://t.me/FileBot?start=one\nexample.org/file?id=two",
        }
        links = anime._bulk_extract_links(message)
        self.assertEqual([url for url, _ in links], [
            "https://t.me/FileBot?start=one", "https://example.org/file?id=two",
        ])

    def test_bulk_extracts_hidden_text_link_label_as_quality(self):
        message = {
            "text": "Episode 8 1080p",
            "entities": [{"type": "text_link", "offset": 10, "length": 5,
                          "url": "https://drive.google.com/file/d/abc"}],
        }
        links = anime._bulk_extract_links(message)
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0][0], "https://drive.google.com/file/d/abc")
        self.assertEqual(anime._bulk_detect_quality(links[0][1]), "1080")

    def test_bulk_count_start_skips_earlier_episodes_and_maps_x2_sequence(self):
        state = {
            "posts": [{"text": "Episode {101count}"}],
            "bulk_expected_qualities": ["720"],
            "bulk_links": {},
        }
        early = {
            "message_id": 801,
            "forward_origin": {"type": "channel", "chat": {"id": -1001}, "message_id": 80},
            "text": "https://t.me/filebot/80\nEpisode: 100\nQuality: 720p",
        }
        current = {
            "message_id": 802,
            "forward_origin": {"type": "channel", "chat": {"id": -1001}, "message_id": 81},
            "text": "https://t.me/filebot/81\nEpisode: 101\nQuality: 720p",
        }
        with patch.object(anime, "_persist_state", return_value=True):
            self.assertFalse(anime._bulk_collect_link(early, lambda method, payload: {"ok": True}, 98765, state, quiet=True))
            self.assertTrue(anime._bulk_collect_link(current, lambda method, payload: {"ok": True}, 98765, state, quiet=True))
        self.assertNotIn("100", state["bulk_links"])
        self.assertIn("101", state["bulk_links"])
        self.assertEqual(anime._bulk_episode_ordinal(state, 101), 1)
        self.assertEqual(anime._bulk_episode_ordinal(state, 102), 2)

        stepped = {"posts": [{"text": "Episode {countx2}"}]}
        self.assertIsNone(anime._bulk_episode_ordinal(stepped, 1))
        self.assertEqual(anime._bulk_episode_ordinal(stepped, 2), 1)
        self.assertEqual(anime._bulk_episode_ordinal(stepped, 4), 2)
        self.assertEqual(anime._bulk_episode_ordinal(stepped, 6), 3)

    def test_bulk_quality_detection_rejects_ambiguous_quality_caption(self):
        self.assertIsNone(anime._bulk_detect_quality("Quality: 720p / 1080p"))
        self.assertEqual(anime._bulk_detect_quality("Quality: 720p [HD]"), "720")
        self.assertEqual(anime._bulk_detect_quality("Quality: 4K UHD"), "4k")

    def test_bulk_validation_requires_each_template_quality_for_every_episode(self):
        state = {
            "bulk_expected_qualities": ["480", "720", "1080"],
            "bulk_links": {"1": {"480": {"url": "https://a.example"}, "720": {"url": "https://b.example"}}},
        }
        self.assertIn("missing 1080", anime._bulk_validate_links(state))
        state["bulk_links"]["1"]["1080"] = {"url": "https://c.example"}
        self.assertEqual(anime._bulk_validate_links(state), "")

    def test_bulk_delivery_uses_sorted_episode_order_for_count_and_deletes_per_episode(self):
        state = {
            "posts": [{"text": "Episode {full2count}", "reply_markup": {"inline_keyboard": [[
                {"text": "480p SD", "url": "https://old/480"},
                {"text": "720p HD", "url": "https://old/720"},
            ]]}}],
            "destinations": [{"id": -1001, "title": "Target"}],
            "bulk_button_map": {
                "480": {"row": 0, "index": 0, "text": "480p SD"},
                "720": {"row": 0, "index": 1, "text": "720p HD"},
            },
            "bulk_expected_qualities": ["480", "720"],
            "bulk_links": {
                "2": {
                    "480": {"url": "https://file.example/2/480", "dm_message_ids": [9201], "source_message_ids": [201]},
                    "720": {"url": "https://file.example/2/720", "dm_message_ids": [9202], "source_message_ids": [202]},
                },
                "3": {
                    "480": {"url": "https://file.example/3/480", "dm_message_ids": [9301], "source_message_ids": [301]},
                    "720": {"url": "https://file.example/3/720", "dm_message_ids": [9302], "source_message_ids": [302]},
                },
            },
            "bulk_deliveries": {},
            "bulk_deleted_episodes": [],
            "prompt_ids": [],
        }
        sent_counts, sent_urls, deleted = [], [], []
        def fake_send(tg, destination, post, count_value, quality_stage=0):
            sent_counts.append(count_value)
            buttons = post.get("reply_markup", {}).get("inline_keyboard", [[]])[0]
            sent_urls.append([button.get("url") for button in buttons])
            return {"ok": True, "result": {"message_id": 700 + len(sent_counts)}}
        with patch.object(anime, "_send_post_with_retry", side_effect=fake_send), \
             patch.object(anime, "_persist_state", return_value=True), \
             patch.object(anime, "_delete", side_effect=lambda tg, uid, mid: deleted.append((uid, mid)) or True), \
             patch.object(anime, "_cleanup_prompt"), \
             patch.object(anime, "_delete_saved_state"), \
             patch.object(anime.threading.Thread, "start", return_value=None):
            anime._bulk_process(lambda method, payload: {"ok": True}, 12345, state)
        # Preserve source episode numbers and bind each episode's own URLs.
        self.assertEqual(sent_counts, [1, 2])
        self.assertEqual(sent_urls, [
            ["https://file.example/2/480", "https://file.example/2/720"],
            ["https://file.example/3/480", "https://file.example/3/720"],
        ])
        self.assertEqual(deleted, [(12345, 9201), (12345, 9202), (12345, 9301), (12345, 9302)])
        self.assertEqual(state["bulk_deleted_episodes"], [2, 3])

    def test_bulk_delivery_does_not_delete_episode_links_until_all_destinations_succeed(self):
        state = {
            "posts": [{"text": "Episode {count}", "reply_markup": {"inline_keyboard": [[{"text": "480p SD", "url": "https://old"}]]}}],
            "destinations": [{"id": -1001, "title": "First"}, {"id": -1002, "title": "Second"}],
            "bulk_button_map": {"480": {"row": 0, "index": 0, "text": "480p SD"}},
            "bulk_expected_qualities": ["480"],
            "bulk_links": {"1": {"480": {"url": "https://file.example/1", "message_ids": [301]}}},
            "bulk_deliveries": {},
            "bulk_deleted_episodes": [],
            "prompt_ids": [],
        }
        deleted = []
        def fake_send(tg, destination, post, count_value, quality_stage=0):
            return {"ok": destination == -1001, "description": "blocked"}
        with patch.object(anime, "_send_post_with_retry", side_effect=fake_send), \
             patch.object(anime, "_persist_state", return_value=True), \
             patch.object(anime, "_delete", side_effect=lambda tg, uid, mid: deleted.append(mid) or True):
            anime._bulk_process(lambda method, payload: {"ok": True, "result": {"message_id": 99}}, 12345, state)
        self.assertEqual(deleted, [])
        self.assertEqual(state["step"], "bulk_paused")

    def test_bulk_delivery_resume_skips_episodes_already_sent(self):
        state = {
            "step": "bulk_processing",
            "posts": [{"text": "Episode {full0count}", "reply_markup": {"inline_keyboard": [[
                {"text": "480p SD", "url": "https://old/480"},
                {"text": "720p HD", "url": "https://old/720"},
            ]]}}],
            "destinations": [{"id": -1001, "title": "First"}, {"id": -1002, "title": "Second"}],
            "bulk_button_map": {
                "480": {"row": 0, "index": 0, "text": "480p SD"},
                "720": {"row": 0, "index": 1, "text": "720p HD"},
            },
            "bulk_expected_qualities": ["480", "720"],
            "bulk_links": {"1": {
                "480": {"url": "https://file.example/480", "message_ids": [101]},
                "720": {"url": "https://file.example/720", "message_ids": [102]},
            }},
            "bulk_deliveries": {"-1001:1": {"message_id": 501}},
            "prompt_ids": [],
        }
        sent_destinations = []
        def fake_send(tg, destination, post, count_value, quality_stage=0):
            sent_destinations.append(destination)
            return {"ok": True, "result": {"message_id": 600}}
        with patch.object(anime, "_send_post_with_retry", side_effect=fake_send), \
             patch.object(anime, "_persist_state", return_value=True), \
             patch.object(anime, "_delete"), \
             patch.object(anime, "_cleanup_prompt"), \
             patch.object(anime, "_delete_saved_state"):
            anime._bulk_process(lambda method, payload: {"ok": True, "result": {"message_id": 700}}, 12345, state)
        self.assertEqual(sent_destinations, [-1002])


class AnimeBulkSourceMigrationTests(unittest.TestCase):
    def test_old_bulk_source_picker_migrates_to_direct_first_last_links(self):
        uid = 12345
        state = {
            "step": "bulk_source",
            "prompt_ids": [77],
            "posts": [{"text": "saved post"}],
            "bulk_source_request_base": 500,
        }
        anime._STATES[uid] = state
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": 90}}

        try:
            with patch.object(anime, "_persist_state", return_value=True):
                handled = anime.handle_message(
                    {
                        "chat": {"id": uid, "type": "private"},
                        "from": {"id": uid},
                        "message_id": 88,
                        "text": "old picker input",
                    },
                    fake_tg, lambda user_id: True, {uid},
                )
            self.assertTrue(handled)
            self.assertEqual(state["step"], "bulk_collect_group")
            self.assertTrue(any(
                method == "sendMessage" and payload.get("reply_markup", {}).get("remove_keyboard")
                for method, payload in calls
            ))
            prompts = [payload.get("text", "") for method, payload in calls if method == "sendMessage"]
            self.assertTrue(any("FIRST link message" in value for value in prompts))
            self.assertFalse(any("Select the source channel/group" in value for value in prompts))
        finally:
            anime._STATES.pop(uid, None)


class AnimeDestinationPickerTests(unittest.TestCase):
    def test_picker_edits_existing_message_and_keeps_keyboard_attached(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True, "result": {"message_id": 77}}

        state = {
            "destination_prompt_id": 77,
            "destination_keyboard_message_id": 78,
            "prompt_ids": [77, 78],
            "destinations": [{"id": -1001, "title": "Anime Channel"}],
        }
        with patch.object(anime, "_persist_state", return_value=True):
            result = anime._show_destination_picker(
                fake_tg, 12345, state, "Destination added.", incoming_mid=88
            )

        self.assertTrue(result["ok"])
        self.assertEqual([method for method, _ in calls], ["deleteMessage", "editMessageText"])
        edit_payload = calls[-1][1]
        self.assertEqual(edit_payload["message_id"], 77)
        self.assertIn("Anime Channel", edit_payload["text"])
        self.assertNotIn("reply_markup", edit_payload)
        self.assertEqual(state["prompt_ids"], [77, 78])

    def test_destination_keyboard_keeps_request_ids_and_confirm_button_stable(self):
        state = {"request_ids": {"channel": 123, "group": 124}}
        first = anime._destination_keyboard(state)
        second = anime._destination_keyboard(state)

        self.assertEqual(first, second)
        self.assertEqual(state["request_ids"], {"channel": 123, "group": 124})
        labels = [button["text"] for row in first["keyboard"] for button in row]
        self.assertEqual(labels, ["CHANNEL", "GROUP", "CONFIRM"])

    def test_target_validation_reuses_bot_id_and_avoids_duplicate_lookups(self):
        calls = []
        def fake_tg(method, payload):
            calls.append(method)
            if method == "getChat":
                return {"ok": True, "result": {"type": "channel", "title": "Anime"}}
            if method == "getChatMember":
                return {"ok": True, "result": {"status": "administrator", "can_post_messages": True}}
            return {"ok": True, "result": {"id": 999}}

        ok, error, chat, bot_id = anime._validate_target(fake_tg, -100123, 999)

        self.assertTrue(ok)
        self.assertEqual(error, "")
        self.assertEqual(chat["title"], "Anime")
        self.assertEqual(bot_id, 999)
        self.assertEqual(calls, ["getChat", "getChatMember"])



class AnimeBulkSourceRangeTests(unittest.TestCase):
    def tearDown(self):
        anime._STATES.clear()

    def test_parse_private_channel_message_link(self):
        parsed = anime._bulk_parse_message_link(
            {"text": "https://t.me/c/123456789/456"},
            lambda method, payload: {"ok": True},
        )
        self.assertEqual(parsed, (-100123456789, 456))

    def test_range_forwards_each_message_and_maps_caption_link(self):
        uid = 98765
        state = {
            "step": "bulk_fetching",
            "bulk_expected_qualities": ["720", "1080"],
            "bulk_button_map": {},
        }
        anime._STATES[uid] = state
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            if method == "forwardMessage":
                source_id = payload["message_id"]
                if source_id == 501:
                    return {"ok": True, "result": {
                        "message_id": 9001,
                        "forward_origin": {
                            "type": "channel",
                            "chat": {"id": -100123456789},
                            "message_id": 501,
                        },
                        "caption": "https://t.me/filebot/777\nEpisode 12\nQuality: 720p",
                    }}
                if source_id == 502:
                    return {"ok": True, "result": {
                        "message_id": 9002,
                        "forward_origin": {
                            "type": "channel",
                            "chat": {"id": -100123456789},
                            "message_id": 502,
                        },
                        "text": "https://t.me/filebot/888 Episode 12 1080p",
                    }}
            return {"ok": True, "result": {"message_id": 7000}}
        with patch.object(anime, "_persist_state", return_value=True), \
             patch.object(anime, "_send_prompt"), patch.object(anime, "_bulk_prompt"), \
             patch.object(anime.time, "sleep"):
            anime._bulk_scan_source_range(fake_tg, uid, state, 501, 502, source_chat_id=-100123456789)
        forward_calls = [payload for method, payload in calls if method == "forwardMessage"]
        self.assertEqual([p["message_id"] for p in forward_calls], [501, 502])
        self.assertEqual(state["bulk_links"]["12"]["720"]["url"], "https://t.me/filebot/777")
        self.assertEqual(state["bulk_links"]["12"]["1080"]["url"], "https://t.me/filebot/888")
        self.assertEqual(state["bulk_links"]["12"]["720"]["dm_message_ids"], [9001])
        self.assertEqual(state["step"], "bulk_collect")

    def test_bulk_range_report_counts_complete_rounds_and_missing_quality_links(self):
        state = {
            "posts": [{"text": "Episode {10count}"}],
            "bulk_expected_qualities": ["720", "1080"],
            "bulk_links": {
                "10": {"720": {"url": "a"}, "1080": {"url": "b"}},
                "11": {"720": {"url": "c"}},
                "13": {"720": {"url": "d"}, "1080": {"url": "e"}},
            },
        }
        report = anime._bulk_range_report(state, 100, 150, 45, 5)
        self.assertIn("Complete episodes: 2", report)
        self.assertIn("Missing qualities: 3", report)
        self.assertIn("11 (missing 1080)", report)
        self.assertIn("Missing episode numbers: 12", report)

    def test_forwarded_range_boundary_extracts_original_chat_and_message_ids(self):
        first = {
            "forward_origin": {
                "type": "channel",
                "chat": {"id": -100123456789, "title": "Anime"},
                "message_id": 400,
            },
        }
        last = {
            "forward_origin": {
                "type": "channel",
                "chat": {"id": -100123456789, "title": "Anime"},
                "message_id": 499,
            },
        }
        self.assertEqual(anime._forward_source(first), (-100123456789, 400))
        self.assertEqual(anime._forward_source(last), (-100123456789, 499))

    def test_bulk_link_collector_detects_url_episode_and_quality_in_one_caption(self):
        uid = 98765
        state = {"bulk_expected_qualities": ["720"], "bulk_links": {}}
        message = {
            "message_id": 700,
            "forward_origin": {"type": "channel", "chat": {"id": -100123456789}, "message_id": 700},
            "caption": "https://t.me/filebot?start=episode12\nEpisode 12\nQuality: 720p",
        }
        with patch.object(anime, "_persist_state", return_value=True):
            self.assertTrue(anime._bulk_collect_link(message, lambda method, payload: {"ok": True}, uid, state, quiet=True))
        saved = state["bulk_links"]["12"]["720"]
        self.assertEqual(saved["url"], "https://t.me/filebot?start=episode12")
        self.assertEqual(saved["dm_message_ids"], [700])
        self.assertEqual(saved["source_message_ids"], [700])


    def test_bulk_detection_issue_keeps_original_source_message_id_and_reason(self):
        uid = 98765
        state = {"bulk_expected_qualities": ["720"], "bulk_links": {}}
        message = {
            "message_id": 9001,
            "forward_origin": {
                "type": "channel", "chat": {"id": -100123456789},
                "message_id": 501,
            },
            "caption": "https://t.me/filebot/777\nQuality: 720p",
        }
        with patch.object(anime, "_persist_state", return_value=True):
            self.assertFalse(anime._bulk_collect_link(
                message, lambda method, payload: {"ok": True}, uid, state,
                quiet=True, persist=False,
            ))
        issue = state["bulk_detection_issues"][0]
        self.assertEqual(issue["source_message_id"], 501)
        self.assertEqual(issue["forwarded_message_id"], 9001)
        self.assertIn("episode number", issue["reason"].lower())

    def test_bulk_range_report_lists_exact_failed_and_undetected_source_ids(self):
        state = {
            "bulk_expected_qualities": ["720", "1080"],
            "bulk_links": {"10": {"720": {"url": "a"}}},
            "bulk_detection_issues": [{
                "source_message_id": 105, "reason": "Could not parse episode number."
            }],
            "bulk_forward_failures": [{
                "source_message_id": 106, "error": "Message can't be forwarded"
            }],
        }
        report = anime._bulk_range_report(state, 100, 110, 9, 1)
        self.assertIn("Message 105: Could not parse episode number.", report)
        self.assertIn("Message 106: Message can't be forwarded", report)
        self.assertIn("10 (missing 1080)", report)

    def test_bulk_range_retries_transient_server_error_and_records_permanent_failure(self):
        uid = 98766
        state = {
            "step": "bulk_fetching",
            "bulk_expected_qualities": ["720"],
            "bulk_links": {},
        }
        anime._STATES[uid] = state
        calls = []
        def fake_tg(method, payload):
            if method == "forwardMessage":
                source_id = payload["message_id"]
                calls.append(source_id)
                if source_id == 501 and calls.count(501) == 1:
                    return {"ok": False, "error_code": 500, "description": "Internal server error"}
                if source_id == 501:
                    return {"ok": True, "result": {
                        "message_id": 9001,
                        "forward_origin": {
                            "type": "channel", "chat": {"id": -100123456789},
                            "message_id": 501,
                        },
                        "caption": "https://t.me/filebot/777\nEpisode 12\nQuality: 720p",
                    }}
                return {"ok": False, "error_code": 400, "description": "Message can't be forwarded"}
            return {"ok": True, "result": {"message_id": 7000}}
        with patch.object(anime, "_persist_state", return_value=True), \
             patch.object(anime, "_send_prompt"), patch.object(anime, "_bulk_prompt"), \
             patch.object(anime.time, "sleep"):
            anime._bulk_scan_source_range(
                fake_tg, uid, state, 501, 502, source_chat_id=-100123456789
            )
        self.assertEqual(calls, [501, 501, 502])
        self.assertEqual(state["bulk_links"]["12"]["720"]["dm_message_ids"], [9001])
        self.assertEqual(state["bulk_forward_failures"][0]["source_message_id"], 502)

if __name__ == "__main__":
    unittest.main()


class FixedAnimeDestinationTests(unittest.TestCase):
    def test_anime_starts_directly_at_mode_with_fixed_destinations(self):
        uid = 54322
        anime._STATES.pop(uid, None)
        with (
            patch.object(anime, "_FIXED_DESTINATIONS", (-1003953020663,)),
            patch.object(anime, "_get_state", return_value=None),
            patch.object(anime, "_delete_saved_state"),
            patch.object(anime, "_persist_state", return_value=True),
            patch.object(anime, "_delete"),
            patch.object(anime, "_anime_queue_count", return_value=0),
            patch.object(anime, "_anime_queue_clear", return_value=True),
            patch.object(anime, "_animeT_starters_prompt") as starter_prompt,
            patch.object(anime, "_validate_target", return_value=(True, "", {"title": "First Channel"}, 123)) as validate_target,
        ):
            handled = anime.handle_message(
                {
                    "chat": {"id": uid, "type": "private"},
                    "from": {"id": uid},
                    "message_id": 702,
                    "text": "/anime",
                },
                lambda method, payload: {"ok": True, "result": {"message_id": 703}},
                lambda user_id: True,
                {uid},
            )
        try:
            self.assertTrue(handled)
            state = anime._STATES[uid]
            self.assertEqual(state["step"], "animeT_starters")
            self.assertEqual(state["destination_ids"], [-1003953020663])
            self.assertEqual([item["id"] for item in state["destinations"]], [-1003953020663])
            self.assertTrue(state["queue_mode"])
            self.assertTrue(state["animeT_process"])
            starter_prompt.assert_called_once()
            self.assertEqual(validate_target.call_count, 1)
        finally:
            anime._STATES.pop(uid, None)

    def test_anime_initial_prompt_is_direct_posts_collection(self):
        state = {}
        captured = {}
        def fake_tg(method, payload):
            captured.update(payload)
            return {"ok": True}
        anime._send_prompt(fake_tg, 54322, state, "0 Messages saved. Send next post, or tap Done.", done=True)
        self.assertEqual(captured["text"], "<i>0 Messages saved. Send next post, or tap Done.</i>")
        self.assertEqual(captured["reply_markup"]["inline_keyboard"], [])

    def test_anime_post_prompt_has_cancel_until_fifth_and_done_only_at_five(self):
        captured = {}
        def fake_tg(method, payload):
            captured.update(payload)
            return {"ok": True}
        anime._send_prompt(fake_tg, 54322, {"posts": [{"text": "Saved"}]}, "4 Messages saved. Send next post, or tap Done.", done=True, done_cancel=True)
        self.assertEqual([row[0]["text"] for row in captured["reply_markup"]["inline_keyboard"]], ["Done", "Cancel"])
        captured.clear()
        anime._send_prompt(fake_tg, 54322, {"posts": [{"text": "Saved"}]}, "5 Messages saved. Tap Done to continue.", done=True, done_cancel=False)
        self.assertEqual([row[0]["text"] for row in captured["reply_markup"]["inline_keyboard"]], ["Done"])



class AnimeSessionBsonKeyTests(unittest.TestCase):
    def test_nested_numeric_keys_are_stringified_for_bson(self):
        state = {"range_episode_links": {1: {"720": "https://a.example"}, 12: {"1080": "https://b.example"}}}
        safe = anime._bson_safe_state(state)
        self.assertEqual(list(safe["range_episode_links"].keys()), ["1", "12"])
        self.assertEqual(safe["range_episode_links"]["1"]["720"], "https://a.example")

    def test_episode_keys_restore_after_database_load(self):
        loaded = {"range_episode_links": {"1": {"720": "https://a.example"}, "12": {"1080": "https://b.example"}}}
        restored = anime._restore_session_state(loaded)
        self.assertIn(1, restored["range_episode_links"])
        self.assertIn(12, restored["range_episode_links"])
        self.assertEqual(restored["range_episode_links"][12]["1080"], "https://b.example")

    def test_round_trip_preserves_range_report_link_lookup(self):
        state = {"posts": [{"text": "Episode {count}", "reply_markup": {"inline_keyboard": [[{"text": "720p"}]]}}],
                 "button_refs": [{"text": "720p"}],
                 "range_episode_links": {1: {"720": "https://a.example"}, 2: {"720": "https://b.example"}},
                 "count_start": 1}
        saved = anime._bson_safe_state(state)
        loaded = anime._restore_session_state(saved)
        with patch.object(anime, "_bulk_count_spec", return_value=(1, 1)):
            report, episodes, complete, missing = anime._anime_range_report_text(loaded)
        self.assertTrue(complete)
        self.assertEqual(episodes, [1, 2])
        self.assertEqual(missing, [])
    def test_normalized_range_state_is_bson_encodable(self):
        from bson import BSON
        state = {"range_episode_links": {1: {"720": "https://a.example"}, 12: {"1080": "https://b.example"}},
                 "round_deliveries": {"-100:0:0": {"message_id": 123}}}
        BSON.encode(anime._bson_safe_state(state))


class AnimeButtonLabelPreservationTests(unittest.TestCase):
    def test_saved_inline_button_labels_are_marked_without_changing_text(self):
        post = {"reply_markup": {"inline_keyboard": [[
            {"text": "Watch Episode", "url": "https://example.test"},
            {"text": "720p HD", "callback_data": "x"},
        ]]}}
        anime._preserve_saved_button_labels(post)
        buttons = post["reply_markup"]["inline_keyboard"][0]
        self.assertEqual(buttons[0]["text"], "Watch Episode")
        self.assertEqual(buttons[1]["text"], "720p HD")
        self.assertTrue(buttons[0]["_preserve_button_content"])
        self.assertTrue(buttons[1]["_preserve_button_content"])

    def test_non_keyboard_post_is_unchanged(self):
        post = {"text": "Episode text"}
        self.assertIs(anime._preserve_saved_button_labels(post), post)
        self.assertEqual(post, {"text": "Episode text"})


class FakeAnimeQueueCursor(list):
    def sort(self, key, direction):
        self[:] = sorted(self, key=lambda record: record.get(key, 0), reverse=direction < 0)
        return self


class FakeAnimeQueueCollection:
    def __init__(self):
        self.headers = {}
        self.items = {}
        self.database = self
        self.name = "anime_task_queues"

    def __getitem__(self, name):
        return self

    def create_index(self, *args, **kwargs):
        return None

    def find_one(self, query, sort=None):
        if "uid" not in query:
            return self.headers.get(query["_id"])
        records = [
            record for record in self.items.values()
            if all(record.get(key) == value for key, value in query.items())
        ]
        if sort and records:
            key, direction = sort[0]
            records.sort(key=lambda record: record.get(key, 0), reverse=direction < 0)
        return dict(records[0]) if records else None

    def find_one_and_update(self, query, update, **kwargs):
        header = self.headers.setdefault(query["_id"], {"_id": query["_id"]})
        for key, value in update.get("$inc", {}).items():
            header[key] = int(header.get(key) or 0) + value
        return dict(header)

    def find(self, query, projection=None):
        return FakeAnimeQueueCursor([
            dict(record) for record in self.items.values()
            if record.get("uid") == query["uid"]
        ])

    def count_documents(self, query):
        return sum(record.get("uid") == query["uid"] for record in self.items.values())

    def update_one(self, query, update, upsert=False):
        is_item = (
            "uid" in query
            or any(key in update.get("$set", {}) for key in ("uid", "sequence", "task"))
        )
        if not is_item:
            header = self.headers.setdefault(query["_id"], {"_id": query["_id"]})
            for key, value in update.get("$set", {}).items():
                header[key] = value
            for key in update.get("$unset", {}):
                header.pop(key, None)
            return SimpleNamespace(matched_count=1)
        item = self.items.setdefault(query["_id"], {"_id": query["_id"]})
        item.update(update.get("$set", {}))
        return SimpleNamespace(matched_count=1)

    def delete_one(self, query):
        if "uid" not in query:
            found = self.headers.pop(query["_id"], None)
        else:
            found = self.items.pop(query["_id"], None)
        return SimpleNamespace(deleted_count=int(found is not None))

    def delete_many(self, query):
        ids = [key for key, record in self.items.items() if record.get("uid") == query["uid"]]
        for key in ids:
            del self.items[key]
        return SimpleNamespace(deleted_count=len(ids))


class AnimeTQueueTests(unittest.TestCase):
    def setUp(self):
        anime._ANIME_QUEUE_RUNNING.clear()
        anime._ANIME_QUEUE_TOTALS.clear()
        anime._ANIME_QUEUE_PANEL_IDS.clear()
        anime._STATES.clear()

    def tearDown(self):
        anime._ANIME_QUEUE_RUNNING.clear()
        anime._ANIME_QUEUE_TOTALS.clear()
        anime._ANIME_QUEUE_PANEL_IDS.clear()
        anime._STATES.clear()

    def test_queue_saves_process_snapshots_in_order(self):
        uid = 12345
        state = {"step": "links", "queue_mode": True, "animeT_panel_id": 98,
                 "posts": [{"text": "First"}], "prompt_ids": [98]}
        calls = []
        def tg(method, payload):
            calls.append((method, payload))
            return {"ok": True, "result": {"message_id": 99}}
        with patch.object(anime, "_persist_state", return_value=True), \
             patch.object(anime, "_anime_queue_count", return_value=0), \
             patch.object(anime, "_anime_queue_append", return_value=True) as append, \
             patch.object(anime, "_cleanup_prompt"):
            anime._anime_queue_save_task(tg, uid, state)
        queue = [append.call_args.args[1]]
        self.assertEqual(queue[0]["posts"][0]["text"], "First")
        self.assertFalse(queue[0]["queue_mode"])
        self.assertEqual(anime._STATES[uid]["step"], "queue_confirm")
        self.assertNotIn("animeT_queue_tasks", state)
        self.assertEqual(queue[0]["animeT_details_message_id"], 98)
        self.assertEqual(queue[0]["animeT_process_message_id"], 98)
        self.assertEqual(queue[0]["animeT_queue_panel_id"], 98)
        report_edit = next(
            payload for method, payload in calls
            if method == "editMessageText" and "Process 1 · Saved" in payload.get("text", "")
        )
        self.assertEqual(report_edit["message_id"], 98)
        self.assertEqual(report_edit["reply_markup"], {"inline_keyboard": []})
        queue_control = next(
            payload for method, payload in calls
            if method == "sendMessage" and "Start" in str(payload.get("reply_markup", ""))
        )
        self.assertEqual(
            queue_control["reply_markup"]["inline_keyboard"],
            [[
                {"text": "Start", "callback_data": "animeT:queue:start"},
                {"text": "No Starters", "callback_data": "animeT:queue:no-starters"},
            ]],
        )
        self.assertNotIn("Next Process", str(queue_control["reply_markup"]))
        self.assertFalse(any(
            method == "sendMessage" and not str(payload.get("text") or "").strip()
            for method, payload in calls
        ))

    def test_queue_no_starters_creates_a_new_process_on_its_own_panel(self):
        uid = 12356
        state = {
            "step": "queue_confirm", "queue_mode": True, "animeT_process": True,
            "queue_control_panel_id": 991,
            "destinations": [{"id": -1001, "title": "Destination"}],
            "destination_ids": [-1001], "destination_id": -1001,
            "prompt_ids": [991],
        }
        anime._STATES[uid] = state
        with patch.object(anime, "_persist_state", return_value=True), \
             patch.object(anime, "_send_prompt") as send_prompt:
            handled = anime.handle_callback(
                {
                    "data": "animeT:queue:no-starters",
                    "from": {"id": uid},
                    "message": {"chat": {"id": uid, "type": "private"}, "message_id": 991},
                },
                lambda method, payload: {"ok": True, "result": {"message_id": 991}},
                lambda user_id: True, {uid},
            )
        self.assertTrue(handled)
        fresh = anime._STATES[uid]
        self.assertEqual(fresh["step"], "posts")
        self.assertEqual(fresh["animeT_starter_messages"], [])
        self.assertTrue(fresh["animeT_starters_configured"])
        self.assertEqual(fresh["animeT_process_message_id"], 991)
        self.assertEqual(fresh["anime_posts_panel_id"], 991)
        send_prompt.assert_called_once()
        self.assertTrue(send_prompt.call_args.kwargs["done"])
        self.assertEqual(send_prompt.call_args.kwargs["done_label"], "Save Process")

    def test_process_panel_edit_prefers_its_own_saved_message_id(self):
        calls = []
        state = {
            "animeT_process_message_id": 777,
            "animeT_details_message_id": 666,
            "animeT_status_message_id": 555,
        }
        result = anime._anime_process_panel_edit(
            lambda method, payload: calls.append((method, dict(payload))) or {"ok": True},
            12345, state, "Process report",
        )
        self.assertTrue(result)
        self.assertEqual(calls[0][0], "editMessageText")
        self.assertEqual(calls[0][1]["message_id"], 777)

    def test_queue_control_starts_next_process_from_direct_starter_message(self):
        uid = 12355
        state = {
            "step": "queue_confirm",
            "queue_mode": True,
            "animeT_process": True,
            "queue_control_panel_id": 990,
            "destinations": [{"id": -1001, "title": "Destination"}],
            "destination_ids": [-1001],
            "destination_id": -1001,
            "prompt_ids": [990],
        }
        anime._STATES[uid] = state
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": payload.get("message_id", 990)}}

        message = {
            "chat": {"id": uid, "type": "private"},
            "from": {"id": uid},
            "message_id": 321,
            "text": "Starter message",
        }
        with patch.object(anime, "_anime_queue_count", return_value=1), \
             patch.object(anime, "_persist_state", return_value=True), \
             patch.object(anime, "_delete", return_value=True):
            self.assertTrue(
                anime.handle_message(message, fake_tg, lambda user_id: True, {uid})
            )

        self.assertEqual(anime._STATES[uid]["step"], "animeT_starters")
        self.assertEqual(
            anime._STATES[uid]["animeT_starter_messages"][0]["content"]["text"],
            "Starter message",
        )
        self.assertEqual(anime._STATES[uid]["animeT_panel_id"], 990)
        self.assertTrue(any(
            method == "editMessageText" and payload.get("message_id") == 990
            for method, payload in calls
        ))
        self.assertFalse(any(
            "Next Process" in str(payload.get("reply_markup", ""))
            for _, payload in calls
        ))

    def test_queue_enforces_maximum_of_100_processes(self):
        uid = 12345
        state = {"step": "links", "queue_mode": True, "posts": [{"text": "Extra"}], "prompt_ids": []}
        with patch.object(anime, "_persist_state", return_value=True), \
             patch.object(anime, "_anime_queue_count", return_value=100), \
             patch.object(anime, "_cleanup_prompt"):
            handled = anime._anime_queue_save_task(lambda m, p: {"ok": True}, uid, state)
        self.assertTrue(handled)
        self.assertEqual(state["step"], "queue_confirm")

    def test_queue_runner_invokes_tasks_sequentially(self):
        uid = 12345
        queue = [
            {"mode": "single", "animeT_task_id": "task-a", "posts": [{"text": "A"}]},
            {"mode": "single", "animeT_task_id": "task-b", "posts": [{"text": "B"}]},
        ]
        collection = FakeAnimeQueueCollection()
        order = []

        def fake_send_round(tg, user_id, state):
            order.append(state["posts"][0]["text"])
            anime._anime_queue_task_finished(tg, user_id, state)

        with patch.object(anime, "_send_round", side_effect=fake_send_round), \
             patch.object(anime, "_persist_state", return_value=True), \
             patch.object(anime, "_anime_queue_collection", return_value=collection), \
             patch.object(anime, "_anime_queue_items_collection", return_value=collection), \
             patch.object(anime, "_cleanup_prompt"), \
             patch.object(anime, "_delete_saved_state"):
            for task in queue:
                self.assertTrue(anime._anime_queue_append(uid, task))
            self.assertTrue(anime._anime_queue_append(uid, queue[0]))
            self.assertEqual(anime._anime_queue_count(uid), 2)
            self.assertEqual(
                sorted(record["sequence"] for record in collection.items.values()),
                [1, 2],
            )
            anime._anime_queue_run_next(lambda m, p: {"ok": True}, uid)

        self.assertEqual(order, ["A", "B"])
        self.assertNotIn(uid, anime._ANIME_QUEUE_RUNNING)

    def test_queue_head_recovers_after_process_memory_is_cleared(self):
        collection = FakeAnimeQueueCollection()
        queued = {"animeT_task_id": "saved-task", "posts": [{"text": "Saved task"}], "source_first_id": 10}
        with patch.object(anime, "_anime_queue_collection", return_value=collection), \
             patch.object(anime, "_anime_queue_items_collection", return_value=collection):
            self.assertTrue(anime._anime_queue_append(12345, queued))
            self.assertEqual(anime._anime_queue_count(12345), 1)
            self.assertEqual(anime._anime_queue_peek(12345), queued)

    def test_legacy_queue_is_migrated_to_ordered_task_documents(self):
        uid = 12350
        collection = FakeAnimeQueueCollection()
        collection.headers[str(uid)] = {
            "_id": str(uid),
            "tasks": [
                {"animeT_task_id": "first", "posts": [{"text": "A"}]},
                {"animeT_task_id": "second", "posts": [{"text": "B"}]},
            ],
        }
        with patch.object(anime, "_anime_queue_collection", return_value=collection), \
             patch.object(anime, "_anime_queue_items_collection", return_value=collection):
            self.assertEqual(anime._anime_queue_count(uid), 2)
            self.assertEqual(
                [anime._anime_queue_peek(uid)["animeT_task_id"],
                 collection.items[f"{uid}:second"]["task"]["animeT_task_id"]],
                ["first", "second"],
            )
        self.assertNotIn("tasks", collection.headers[str(uid)])

    def test_cancel_cleanup_reads_starter_references_without_loading_queue_snapshots(self):
        uid = 12352
        collection = FakeAnimeQueueCollection()
        collection.items = {
            "12352:first": {
                "_id": "12352:first", "uid": uid,
                "task": {"animeT_starter_messages": [{"chat_id": uid, "message_id": 201}]},
            },
            "12352:second": {
                "_id": "12352:second", "uid": uid,
                "task": {"animeT_starter_messages": [{"chat_id": uid, "message_id": 202}]},
            },
        }
        deleted = []
        with patch.object(anime, "_anime_queue_items_collection", return_value=collection), \
             patch.object(anime, "_anime_queue_migrate_legacy", return_value=True), \
             patch.object(anime, "_animeT_delete_starters", side_effect=lambda tg, user_id, task: deleted.extend(
                 item["message_id"] for item in task.get("animeT_starter_messages", [])
             )):
            self.assertTrue(anime._anime_queue_delete_starters(lambda m, p: {"ok": True}, uid))
        self.assertEqual(deleted, [201, 202])

    def test_active_task_remains_persisted_until_it_finishes(self):
        uid = 12346
        collection = FakeAnimeQueueCollection()
        task = {"mode": "single", "animeT_task_id": "task-durable", "posts": [{"text": "Durable"}]}

        def finish_task(tg, user_id, state):
            persisted = anime._anime_queue_peek(user_id)
            self.assertEqual(persisted["posts"], task["posts"])
            self.assertEqual(collection.find_one({"_id": str(uid)})["active_task_id"], "task-durable")
            anime._anime_queue_task_finished(tg, user_id, state)

        with patch.object(anime, "_anime_queue_collection", return_value=collection), \
             patch.object(anime, "_anime_queue_items_collection", return_value=collection), \
             patch.object(anime, "_send_round", side_effect=finish_task), \
             patch.object(anime, "_persist_state", return_value=True), \
             patch.object(anime, "_cleanup_prompt"), \
             patch.object(anime, "_delete_saved_state"):
            self.assertTrue(anime._anime_queue_append(uid, task))
            anime._anime_queue_run_next(lambda method, payload: {"ok": True}, uid)

        self.assertNotIn(str(uid), collection.headers)
        self.assertEqual(collection.items, {})

    def test_active_range_task_recovers_from_persisted_cursor(self):
        uid = 12347
        task = {
            "queue_task_active": True,
            "animeT_task_id": "task-active",
            "step": "range_processing",
            "range_complete_episodes": [1, 2, 3],
            "range_delivery_cursor": 2,
            "animeT_queue_total": 3,
        }
        queue = [{"posts": [{"text": "Saved task"}]}]
        queue[0]["animeT_task_id"] = "task-active"
        with patch.object(anime, "_anime_queue_count", return_value=1), \
             patch.object(anime, "_anime_queue_peek", return_value=queue[0]), \
             patch.object(anime, "_anime_queue_collection", return_value=SimpleNamespace(
                 find_one=lambda query: {"active_task_id": "task-active"}
             )), \
             patch.object(anime.threading, "Thread") as thread:
            handled = anime._anime_queue_recover_active(lambda method, payload: {"ok": True}, uid, task)
        self.assertTrue(handled)
        self.assertIn(uid, anime._ANIME_QUEUE_RUNNING)
        self.assertEqual(thread.call_args.kwargs["target"], anime._anime_range_delivery_worker)
        self.assertEqual(thread.call_args.kwargs["args"][-2:], ([1, 2, 3], True))

    def test_auto_error_recovery_returns_to_manual_link_and_skip_controls(self):
        uid = 12354
        task = {
            "animeT_task_id": "task-error",
            "queue_task_active": True,
            "step": "auto_error",
            "auto_error": "File Bot timeout",
            "animeT_process": True,
            "animeT_status_message_id": 990,
            "range_panel_id": 990,
            "posts": [{
                "text": "Episode {count}",
                "reply_markup": {"inline_keyboard": [[{"text": "720p"}]]},
            }],
            "button_refs": [{"text": "720p"}],
            "range_episode_links": {},
        }
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": 990}}

        with patch.object(anime, "_anime_queue_count", return_value=1), \
             patch.object(anime, "_anime_queue_peek", return_value=task), \
             patch.object(anime, "_anime_queue_collection", return_value=SimpleNamespace(
                 find_one=lambda query: {"active_task_id": "task-error"}
             )), \
             patch.object(anime, "_persist_state", return_value=True):
            self.assertTrue(anime._anime_queue_recover_active(fake_tg, uid, task))

        self.assertEqual(task["step"], "range_incomplete")
        self.assertFalse(task["range_manual_mode"])
        self.assertEqual(
            calls[-1][1]["reply_markup"]["inline_keyboard"],
            [
                [{"text": "Add Manual Links", "callback_data": "anime:range_manual"}],
                [{"text": "Skip Process", "callback_data": "anime:range_skip"}],
            ],
        )
        self.assertIn(uid, anime._ANIME_QUEUE_RUNNING)
        anime._ANIME_QUEUE_RUNNING.discard(uid)

    def test_startup_offers_recovery_for_mongo_marked_active_anime_queue(self):
        class FakeCollection:
            def __init__(self, record):
                self.record = record

            def find_one(self, query):
                return self.record

        uid = 12349
        task = {"animeT_task_id": "task-active", "queue_task_active": True}
        record = {"running": True, "task_count": 1,
                  "active_task_id": "task-active"}
        state = {
            "queue_task_active": True,
            "animeT_task_id": "task-active",
            "animeT_status_message_id": 990,
        }
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True}

        with patch.object(anime, "_anime_queue_collection", return_value=FakeCollection(record)), \
             patch.object(anime, "_anime_queue_count", return_value=1), \
             patch.object(anime, "_anime_queue_peek", return_value=task), \
             patch.object(anime, "_get_state", return_value=state), \
             patch.object(anime, "_persist_state", return_value=True), \
             patch.object(anime, "_anime_queue_recover_active", return_value=True) as recover:
            anime.recover_queued_tasks(fake_tg, lambda user_id: True, {uid})
        recover.assert_not_called()
        self.assertTrue(state["queue_recovery_pending"])
        self.assertEqual(calls[0][0], "editMessageText")
        self.assertEqual(calls[0][1]["message_id"], 990)
        self.assertEqual(
            calls[0][1]["reply_markup"]["inline_keyboard"],
            [
                [{"text": "Continue", "callback_data": "animeT:queue:continue"}],
                [{"text": "Clear Queue", "callback_data": "animeT:queue:clear"}],
            ],
        )

    def test_completed_animeT_report_stays_immutable_during_recovery_choice(self):
        uid = 12353
        task = {
            "animeT_task_id": "task-complete",
            "queue_task_active": True,
            "step": "range_complete",
        }
        record = {"running": True, "active_task_id": "task-complete", "task_count": 1}
        state = {
            **task,
            "animeT_status_message_id": 990,
            "animeT_details_message_id": 990,
            "range_panel_id": 990,
            "animeT_process": True,
            "prompt_ids": [990],
        }
        anime._STATES[uid] = state
        calls = []

        class FakeCollection:
            def find_one(self, query):
                return record

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": 991}}

        with patch.object(anime, "_anime_queue_collection", return_value=FakeCollection()), \
             patch.object(anime, "_anime_queue_count", return_value=1), \
             patch.object(anime, "_anime_queue_peek", return_value=task), \
             patch.object(anime, "_get_state", return_value=state), \
             patch.object(anime, "_persist_state", return_value=True):
            anime.recover_queued_tasks(fake_tg, lambda user_id: True, {uid})

        self.assertTrue(state["queue_recovery_separate_panel"])
        self.assertEqual(state["queue_recovery_saved_step"], "range_complete")
        self.assertFalse(any(
            method == "editMessageText" and payload.get("message_id") == 990
            for method, payload in calls
        ))
        self.assertTrue(any(
            method == "sendMessage" and payload.get("message_id") is None
            for method, payload in calls
        ))

        callback = {
            "from": {"id": uid},
            "data": "animeT:queue:continue",
            "message": {
                "message_id": 991,
                "chat": {"id": uid, "type": "private"},
            },
        }
        with patch.object(anime, "_persist_state", return_value=True), \
             patch.object(anime, "_anime_queue_recover_active", return_value=True) as recover:
            self.assertTrue(
                anime.handle_callback(
                    callback, fake_tg, lambda user_id: True, {uid},
                )
            )
        self.assertEqual(recover.call_args.args[2]["step"], "range_complete")
        self.assertFalse(any(
            method == "editMessageText" and payload.get("message_id") == 990
            for method, payload in calls
        ))
        anime._STATES.pop(uid, None)

    def test_startup_does_not_replay_active_task_without_saved_progress_state(self):
        uid = 12351
        record = {"running": True, "active_task_id": "task-active", "task_count": 1}
        calls = []

        class FakeCollection:
            def find_one(self, query):
                return record

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": 990}}

        with patch.object(anime, "_anime_queue_collection", return_value=FakeCollection()), \
             patch.object(anime, "_anime_queue_count", return_value=1), \
             patch.object(anime, "_anime_queue_peek", return_value={"animeT_task_id": "task-active"}), \
             patch.object(anime, "_get_state", return_value=None), \
             patch.object(anime, "_persist_state", return_value=True), \
             patch.object(anime, "_anime_queue_run_next") as run_next:
            anime.recover_queued_tasks(fake_tg, lambda user_id: True, {uid})

        self.assertTrue(anime._STATES[uid]["queue_recovery_blocked"])
        self.assertEqual(
            calls[0][1]["reply_markup"]["inline_keyboard"],
            [[{"text": "Clear Queue", "callback_data": "animeT:queue:clear"}]],
        )
        run_next.assert_not_called()
        anime._STATES.pop(uid, None)

    def test_superseding_workflow_does_not_clear_saved_queue(self):
        uid = 12348
        anime._STATES[uid] = {
            "step": "queue_confirm", "queue_mode": True, "animeT_process": True,
            "prompt_ids": [], "posts": [],
        }
        with patch.object(anime, "_cleanup_prompt"), \
             patch.object(anime, "_delete_saved_state"), \
             patch.object(anime, "_anime_queue_clear") as clear_queue:
            handled = anime.handle_message(
                {"message_id": 0, "from": {"id": uid}, "chat": {"id": uid, "type": "private"},
                 "text": "/cancel", "superseding_workflow": True},
                lambda method, payload: {"ok": True}, lambda user_id: True, {uid},
            )
        self.assertTrue(handled)
        clear_queue.assert_not_called()


class AnimeTStarterAndDirectLinkTrackingTests(unittest.TestCase):
    def test_generated_link_batches_are_written_to_mongo(self):
        class FakeOperation:
            def __init__(self, query, update, upsert=False):
                self.query = query
                self.update = update
                self.upsert = upsert

        class FakeCollection:
            def bulk_write(self, operations, ordered=False):
                self.operations = list(operations)
                self.ordered = ordered

        collection = FakeCollection()
        state = {"animeT_task_id": "task-3"}
        payloads = [
            {"message_id": 41, "text": "Episode 1 720p"},
            {"message_id": 42, "text": "Episode 2 720p"},
        ]
        with patch.object(anime, "_anime_generated_link_collection", return_value=collection), \
             patch.object(anime, "UpdateOne", FakeOperation):
            anime._anime_generated_links_store_batch(54325, state, payloads)
        self.assertEqual(len(collection.operations), 2)
        self.assertEqual(collection.operations[0].query, {"_id": "54325:task-3:41"})
        self.assertEqual(collection.operations[0].update["$set"]["payload"], payloads[0])
        self.assertFalse(collection.ordered)

    def test_filebot_links_are_detected_from_hidden_telegram_url_entities(self):
        message = SimpleNamespace(
            message="Open File Bot",
            entities=[SimpleNamespace(url="https://t.me/ExampleBot?start=episode12")],
        )
        self.assertEqual(anime_autolinks._link_messages([message], "@ExampleBot"), [message])
        payload_text = anime_autolinks._generated_link_text(
            message, SimpleNamespace(message="Episode 12 720p")
        )
        url, metadata = anime._bulk_extract_link({"text": payload_text})
        self.assertEqual(url, "https://t.me/ExampleBot?start=episode12")
        self.assertEqual(anime._bulk_detect_episode(metadata), 12)
        self.assertEqual(anime._bulk_detect_quality(metadata), "720")

    def test_generated_filebot_payload_separates_original_episode_metadata(self):
        link_message = SimpleNamespace(message="https://t.me/ExampleBot?start=one")
        source_message = SimpleNamespace(message="Episode 12 720p")
        payload_text = anime_autolinks._generated_link_text(link_message, source_message)
        url, metadata = anime._bulk_extract_link({"text": payload_text})
        self.assertEqual(url, "https://t.me/ExampleBot?start=one")
        self.assertEqual(anime._bulk_detect_episode(metadata), 12)
        self.assertEqual(anime._bulk_detect_quality(metadata), "720")

    def test_bulk_link_extracts_filebot_button_url_with_caption_metadata(self):
        message = {
            "caption": "Episode 12 720p",
            "reply_markup": {"inline_keyboard": [[
                {"text": "Open File Bot", "url": "https://t.me/ExampleBot?start=episode12"},
            ]]},
        }
        url, metadata = anime._bulk_extract_link(message)
        self.assertEqual(url, "https://t.me/ExampleBot?start=episode12")
        self.assertEqual(anime._bulk_detect_episode(metadata), 12)
        self.assertEqual(anime._bulk_detect_quality(metadata), "720")

    def test_inline_button_url_formats_normalize_and_extract(self):
        cases = [
            ("https://files.example.com/path?id=1", "https://files.example.com/path?id=1"),
            ("http://files.example.com/path", "http://files.example.com/path"),
            ("www.files.example.com/path", "https://www.files.example.com/path"),
            ("files.example.com/path?token=a", "https://files.example.com/path?token=a"),
            ("t.me/FileBot?start=one", "https://t.me/FileBot?start=one"),
            ("telegram.me/FileBot?start=one", "https://telegram.me/FileBot?start=one"),
            ("telegram.dog/FileBot?start=one", "https://telegram.dog/FileBot?start=one"),
            ("tg://resolve?domain=FileBot", "tg://resolve?domain=FileBot"),
        ]
        for raw_url, expected in cases:
            with self.subTest(raw_url=raw_url):
                message = {
                    "caption": "Episode 1 720p",
                    "reply_markup": {"inline_keyboard": [[
                        {"text": "720p", "url": raw_url},
                    ]]},
                }
                links = anime._bulk_extract_links(message)
                self.assertEqual(links[0][0], expected)
                self.assertTrue(anime._valid_url(raw_url))

    def test_inline_button_extractor_skips_unsupported_scheme_and_keeps_next_valid_url(self):
        message = {
            "reply_markup": {"inline_keyboard": [[
                {"text": "Invalid", "url": "javascript:alert(1)"},
                {"text": "Valid", "url": "https://files.example.com/file"},
            ]]},
        }
        links = anime._bulk_extract_links(message)
        self.assertEqual(links[0][0], "https://files.example.com/file")
        self.assertFalse(anime._valid_url("javascript:alert(1)"))

    def test_starter_prompt_has_continue_not_done_and_accepts_media_saving(self):
        captured = {}
        state = {"animeT_starter_messages": [], "prompt_ids": []}
        def fake_tg(method, payload):
            captured.update(payload)
            return {"ok": True, "result": {"message_id": 800}}
        anime._animeT_starters_prompt(fake_tg, 54321, state)
        labels = [row[0]["text"] for row in captured["reply_markup"]["inline_keyboard"]]
        self.assertEqual(labels, ["No Starters"])
        self.assertEqual(state["step"], "animeT_starters")

    def test_starter_message_content_is_persisted_before_dm_original_deletion(self):
        uid = 54321
        state = {"step": "animeT_starters", "animeT_starter_messages": [], "prompt_ids": []}
        message = {"chat": {"id": uid, "type": "private"}, "from": {"id": uid},
                   "message_id": 321, "date": 123, "text": "Intro", "entities": []}
        fake_tg = lambda method, payload: {"ok": True}
        with patch.object(anime, "_get_state", return_value=state), \
             patch.object(anime, "_persist_state", return_value=True) as persist, \
             patch.object(anime, "_delete", return_value=True) as delete, \
             patch.object(anime, "_animeT_starters_prompt"):
            handled = anime.handle_message(message, fake_tg, lambda user_id: True, {uid})
        self.assertTrue(handled)
        starter = state["animeT_starter_messages"][0]
        self.assertEqual(starter["content"]["text"], "Intro")
        self.assertNotIn("message_id", starter["content"])
        self.assertTrue(starter["original_deleted"])
        delete.assert_called_once_with(fake_tg, uid, 321)
        self.assertGreaterEqual(persist.call_count, 2)

    def test_saved_starter_media_is_sent_from_database_payload(self):
        content = {"photo": [{"file_id": "abc", "file_unique_id": "xyz"}],
                   "caption": "Poster", "caption_entities": []}
        with patch.object(anime, "_send_post_with_retry", return_value={"ok": True}) as send:
            result = anime._send_animeT_starter(lambda m, p: {"ok": True}, -1001, content)
        self.assertTrue(result["ok"])
        send.assert_called_once_with(send.call_args.args[0], -1001, content, 0, 0)

    def test_saved_starter_contact_uses_send_contact(self):
        calls = []
        content = {"contact": {"phone_number": "123", "first_name": "Test", "last_name": "User"}}
        result = anime._send_animeT_starter(lambda m, p: calls.append((m, p)) or {"ok": True}, -1001, content)
        self.assertTrue(result["ok"])
        self.assertEqual(calls[0][0], "sendContact")
        self.assertEqual(calls[0][1]["first_name"], "Test")

    def test_starter_continue_callback_advances_to_posts(self):
        uid = 54321
        state = {"step": "animeT_starters", "queue_mode": True, "animeT_process": True,
                 "animeT_starter_messages": [{"chat_id": uid, "message_id": 12}], "prompt_ids": []}
        with patch.object(anime, "_get_state", return_value=state), \
             patch.object(anime, "_cleanup_prompt"), \
             patch.object(anime, "_persist_state", return_value=True), \
             patch.object(anime, "_send_prompt") as prompt:
            handled = anime.handle_callback(
                {"data": "animeT:starter:continue", "from": {"id": uid},
                 "message": {"message_id": 100, "chat": {"id": uid, "type": "private"}}},
                lambda method, payload: {"ok": True}, lambda user_id: True, {uid}
            )
        self.assertTrue(handled)
        self.assertEqual(state["step"], "posts")
        prompt.assert_called_once()
        self.assertIn("Anime posts", prompt.call_args.args[3])

    def test_generated_channel_payloads_are_mapped_without_dm_forwarding(self):
        uid = 54321
        state = {
            "step": "links_range_scanning",
            "button_refs": [{"text": "720p"}],
            "posts": [{"text": "Episode {count}", "reply_markup": {"inline_keyboard": [[{"text": "720p"}]]}}],
        }
        anime._STATES[uid] = state
        calls = []
        direct = [
            {"message_id": 41, "caption": "Episode 1 720p", "caption_entities": [
                {"type": "text_link", "offset": 0, "length": 9, "url": "https://t.me/ExampleBot?start=one"},
            ]},
            {"message_id": 42, "caption": "Episode 2 720p https://t.me/ExampleBot?start=two"},
        ]
        with patch.object(anime, "_persist_state", return_value=True), \
             patch.object(anime, "_cleanup_prompt"), \
             patch.object(anime, "_anime_range_panel"), \
             patch.object(anime, "_anime_range_delivery_worker") as deliver, \
             patch.object(anime.time, "sleep"):
            anime._anime_links_range_worker(
                lambda method, payload: calls.append((method, payload)) or {"ok": True},
                uid, state, 41, 42, -1005822555597, [41, 42], direct
            )
        try:
            self.assertEqual(state["range_episode_links"], {
                1: {"720": "https://t.me/ExampleBot?start=one"},
                2: {"720": "https://t.me/ExampleBot?start=two"},
            })
            self.assertEqual(calls, [])
            self.assertEqual(state["range_scan_failed_ids"], [])
            deliver.assert_called_once()
        finally:
            anime._STATES.pop(uid, None)

    def test_generated_channel_payloads_are_loaded_in_batches_from_mongo(self):
        uid = 54322
        state = {
            "step": "links_range_scanning",
            "animeT_task_id": "task-1",
            "button_refs": [{"text": "720p"}],
            "posts": [{"text": "Episode {count}", "reply_markup": {"inline_keyboard": [[{"text": "720p"}]]}}],
        }
        anime._STATES[uid] = state
        records = {
            41: {"message_id": 41, "text": "https://t.me/ExampleBot?start=one\nEpisode 1 720p"},
        }
        with patch.object(anime, "_persist_state", return_value=True), \
             patch.object(anime, "_cleanup_prompt"), \
             patch.object(anime, "_anime_generated_links_load", return_value=records) as load_links, \
             patch.object(anime, "_anime_generated_links_clear", return_value=True) as clear_links, \
             patch.object(anime, "_anime_range_delivery_worker") as deliver, \
             patch.object(anime.time, "sleep"):
            anime._anime_links_range_worker(
                lambda method, payload: self.fail("database-backed links must not be forwarded"),
                uid, state, 41, 41, -1005822555597, [41], True,
            )
        try:
            load_links.assert_called_once_with(uid, state, [41])
            self.assertEqual(state["range_episode_links"], {
                1: {"720": "https://t.me/ExampleBot?start=one"},
            })
            clear_links.assert_called_once_with(uid, state)
            deliver.assert_called_once()
        finally:
            anime._STATES.pop(uid, None)

    def test_auto_range_worker_persists_payload_batches_without_session_snapshot(self):
        uid = 54323
        state = {
            "step": "auto_generating",
            "animeT_task_id": "task-2",
            "animeT_process": True,
            "posts": [],
        }
        anime._STATES[uid] = state
        payload = {"message_id": 41, "text": "Episode 1 720p https://t.me/ExampleBot?start=one"}

        async def fake_run_range(source_chat, first_id, last_id, status, payload_callback=None):
            payload_callback(payload)
            return -1005822555597, 41, 41, -1005822555597, [41], []

        with patch.object(anime, "_anime_generated_link_collection", return_value=object()), \
             patch.object(anime, "_anime_generated_links_clear", return_value=True), \
             patch.object(anime, "_anime_generated_links_store_batch") as store_batch, \
             patch.object(anime, "_persist_state", return_value=True), \
             patch.object(anime, "_get_state", return_value=state), \
             patch.object(anime, "_anime_start_links_range", return_value=True) as start_scan, \
             patch.object(anime_autolinks, "run_range", side_effect=fake_run_range):
            anime._anime_auto_range_worker(lambda method, body: {"ok": True}, uid, state, -1001, 1, 1)
        try:
            store_batch.assert_called_once_with(uid, state, [payload])
            self.assertNotIn("auto_link_payloads", state)
            start_scan.assert_called_once()
            self.assertIs(start_scan.call_args.kwargs["direct_messages"], True)
        finally:
            anime._STATES.pop(uid, None)

    def test_completed_animeT_report_is_the_last_edit_to_its_process_panel(self):
        uid = 54324
        state = {
            "step": "range_processing",
            "animeT_process": True,
            "animeT_process_number": 1,
            "animeT_task_id": "task-final",
            "animeT_status_message_id": 800,
            "range_panel_id": 800,
            "range_processing": True,
            "range_delivery_cursor": 0,
            "range_complete_episodes": [1],
            "posts": [{"text": "Episode {count}"}],
            "button_refs": [],
            "range_episode_links": {},
        }
        anime._STATES[uid] = state
        calls = []

        def fake_send_round(tg, user_id, active_state):
            active_state["range_delivery_cursor"] = 1
            active_state["range_processing"] = True
            active_state["step"] = "range_processing"

        with patch.object(anime, "_persist_state", return_value=True), \
             patch.object(anime, "_send_round", side_effect=fake_send_round), \
             patch.object(anime, "_anime_queue_task_finished", return_value=True), \
             patch.object(anime, "_anime_process_identity", return_value=("Title", "")):
            anime._anime_range_delivery_worker(
                lambda method, payload: calls.append((method, dict(payload))) or {"ok": True},
                uid, state, [1],
            )
        try:
            final_edits = [
                (index, payload) for index, (method, payload) in enumerate(calls)
                if method == "editMessageText"
                and payload.get("message_id") == 800
                and "Delivery complete." in payload.get("text", "")
            ]
            self.assertEqual(len(final_edits), 1)
            self.assertEqual(final_edits[0][1]["message_id"], 800)
            self.assertEqual(final_edits[0][0], len(calls) - 1)
            self.assertEqual(state["step"], "range_complete")
        finally:
            anime._STATES.pop(uid, None)

    def test_range_report_orders_qualities_by_tier_not_alphabetically(self):
        state = {
            "posts": [{"text": "Episode {count}"}],
            "button_refs": [{"text": "1080p"}, {"text": "480p"}, {"text": "720p"}],
            "range_episode_links": {1: {}},
        }
        report, _episodes, complete, missing = anime._anime_range_report_text(state)
        self.assertFalse(complete)
        self.assertEqual(missing, [(1, ["480", "720", "1080"])])
        self.assertIn("1 (480/720/1080)", report)


class AnimeRangeCountModeRegressionTests(unittest.TestCase):
    def test_no_count_token_uses_sparse_detected_episode_ids(self):
        state = {
            "posts": [{"text": "Movie title", "reply_markup":{"inline_keyboard":[[
                {"text":"480p"}, {"text":"720p"}, {"text":"1080p"}]]}}],
            "button_refs":[{"text":"480p"},{"text":"720p"},{"text":"1080p"}],
            "range_episode_links":{12:{"480":"a","720":"b","1080":"c"}},
        }
        report, episodes, complete, missing = anime._anime_range_report_text(state)
        self.assertEqual(episodes, [12])
        self.assertTrue(complete)
        self.assertEqual(missing, [])
        self.assertIn("Detected episodes: 12", report)

    def test_no_count_token_sparse_episode_with_partial_quality_only_reports_that_quality(self):
        state = {
            "posts":[{"text":"Special", "reply_markup":{"inline_keyboard":[[
                {"text":"480p"},{"text":"720p"},{"text":"1080p"}]]}}],
            "button_refs":[{"text":"480p"},{"text":"720p"},{"text":"1080p"}],
            "range_episode_links":{12:{"480":"a","1080":"c"}},
        }
        report, episodes, complete, missing = anime._anime_range_report_text(state)
        self.assertEqual(episodes,[12])
        self.assertEqual(missing,[(12,["720"])])
        self.assertIn("12 (720)",report)

    def test_count_token_reports_entire_missing_episodes_and_partial_quality_separately(self):
        state = {
            "posts":[{"text":"Episode {0count}", "reply_markup":{"inline_keyboard":[[
                {"text":"480p"},{"text":"720p"},{"text":"1080p"}]]}}],
            "button_refs":[{"text":"480p"},{"text":"720p"},{"text":"1080p"}],
            "range_episode_links":{1:{"480":"a","720":"b","1080":"c"},3:{"480":"x","1080":"z"},4:{"480":"a","720":"b","1080":"c"}},
        }
        report, episodes, complete, missing = anime._anime_range_report_text(state)
        self.assertEqual(episodes,[1,2,3,4])
        self.assertEqual(missing,[(2,["480","720","1080"]),(3,["720"])])
        self.assertIn("2 (480/720/1080)",report)
        self.assertIn("3 (720)",report)

    def test_count_start_token_only_validates_from_its_start(self):
        state = {
            "posts":[{"text":"Episode {03count}", "reply_markup":{"inline_keyboard":[[
                {"text":"480p"}]]}}],
            "button_refs":[{"text":"480p"}],
            "range_episode_links":{1:{"480":"skip1"},2:{"480":"skip2"},3:{"480":"a"},4:{"480":"b"}},
        }
        report, episodes, complete, missing = anime._anime_range_report_text(state)
        self.assertEqual(episodes,[3,4])
        self.assertTrue(complete)
        self.assertEqual(missing,[])


class AnimeManualRecoveryTests(unittest.TestCase):
    def tearDown(self):
        anime._STATES.clear()

    def test_incomplete_scan_accepts_bare_manual_url_and_persists_before_delete(self):
        uid = 776601
        state = {
            "step": "range_incomplete",
            "posts": [{
                "text": "Episode {0count}",
                "reply_markup": {"inline_keyboard": [[{"text": "720p"}]]},
            }],
            "button_refs": [{"text": "720p"}],
            "range_episode_links": {},
            "range_scan_failed_ids": [501],
            "range_scan_issues": ["Source message 501: link not detected"],
            "range_panel_id": 990,
            "prompt_ids": [990],
        }
        anime._STATES[uid] = state
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": 990}}

        with patch.object(anime, "_persist_state", return_value=True) as persist:
            handled = anime.handle_message(
                {
                    "chat": {"id": uid, "type": "private"},
                    "from": {"id": uid},
                    "message_id": 991,
                    "text": "https://t.me/FileBot?start=episode1",
                },
                fake_tg, lambda user_id: True, {uid},
            )

        self.assertTrue(handled)
        self.assertEqual(
            state["range_episode_links"],
            {1: {"720": "https://t.me/FileBot?start=episode1"}},
        )
        self.assertTrue(state["range_manual_mode"])
        self.assertEqual(state["step"], "range_incomplete")
        delete_index = next(i for i, (method, _) in enumerate(calls) if method == "deleteMessage")
        self.assertGreaterEqual(persist.call_count, 2)
        self.assertIn("Finish Manual Links", str(calls[delete_index + 1:]))

    def test_single_link_prompt_maps_bare_url_to_the_exact_requested_button(self):
        uid = 776606
        state = {
            "step": "links",
            "posts": [{
                "text": "Episode {count}",
                "reply_markup": {"inline_keyboard": [[{"text": "720p", "url": "https://old.example"}]]},
            }],
            "button_refs": [{"post_index": 0, "row": 0, "index": 0, "text": "720p"}],
            "link_index": 0,
            "link_received_indices": [],
            "prompt_ids": [],
        }
        anime._STATES[uid] = state

        with patch.object(anime, "_persist_state", return_value=True), \
             patch.object(anime, "_cleanup_prompt"), \
             patch.object(anime, "_animeT_setup_complete", return_value=True) as setup:
            handled = anime.handle_message(
                {
                    "chat": {"id": uid, "type": "private"},
                    "from": {"id": uid},
                    "message_id": 997,
                    "text": "https://t.me/FileBot?start=episode1",
                },
                lambda method, payload: {"ok": True},
                lambda user_id: True, {uid},
            )

        self.assertTrue(handled)
        self.assertEqual(
            state["posts"][0]["reply_markup"]["inline_keyboard"][0][0]["url"],
            "https://t.me/FileBot?start=episode1",
        )
        self.assertEqual(state["link_received_indices"], [0])
        setup.assert_called_once()

    def test_manual_finish_acknowledges_scan_failures_only_after_links_complete(self):
        uid = 776602
        state = {
            "step": "range_incomplete",
            "range_manual_mode": True,
            "auto_generated_links": True,
            "animeT_process": True,
            "queue_task_active": True,
            "animeT_starters_configured": True,
            "posts": [{
                "text": "Episode {0count}",
                "reply_markup": {"inline_keyboard": [[{"text": "720p"}]]},
            }],
            "button_refs": [{"text": "720p"}],
            "range_episode_links": {1: {"720": "https://t.me/FileBot?start=episode1"}},
            "range_scan_failed_ids": [501],
            "range_scan_issues": ["Source message 501: link not detected"],
            "range_panel_id": 992,
        }
        anime._STATES[uid] = state
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": 992}}

        with patch.object(anime, "_persist_state", return_value=True):
            handled = anime.handle_callback(
                {
                    "data": "anime:range_manual_done",
                    "from": {"id": uid},
                    "message": {"chat": {"id": uid, "type": "private"}, "message_id": 992},
                },
                fake_tg, lambda user_id: True, {uid},
            )

        self.assertTrue(handled)
        self.assertEqual(state["step"], "range_ready")
        self.assertEqual(state["range_complete_episodes"], [1])
        self.assertEqual(state["range_scan_failed_ids"], [])
        self.assertEqual(state["range_scan_issues"], [])
        self.assertEqual(
            state["range_manual_skipped_scan_issues"]["failed_ids"],
            [501],
        )
        self.assertTrue(any(
            method == "editMessageText" and payload.get("message_id") == 992
            and payload.get("reply_markup", {}).get("inline_keyboard") == [[
                {"text": "Done", "callback_data": "anime:range_done"}
            ]]
            for method, payload in calls
        ))

    def test_queue_skip_requires_confirmation_and_finishes_on_process_panel(self):
        uid = 776603
        state = {
            "step": "range_incomplete",
            "queue_task_active": True,
            "animeT_process": True,
            "animeT_process_number": 2,
            "animeT_task_id": "task-2",
            "animeT_status_message_id": 993,
            "posts": [{"text": "Episode {count}"}],
        }
        anime._STATES[uid] = state
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": 993}}

        with patch.object(anime, "_persist_state", return_value=True), \
             patch.object(anime, "_anime_queue_task_finished", return_value=True) as finish:
            anime.handle_callback(
                {
                    "data": "anime:range_skip",
                    "from": {"id": uid},
                    "message": {"chat": {"id": uid, "type": "private"}, "message_id": 993},
                },
                fake_tg, lambda user_id: True, {uid},
            )
            self.assertEqual(state["step"], "range_skip_confirm")
            finish.assert_not_called()
            anime.handle_callback(
                {
                    "data": "anime:range_skip_confirm",
                    "from": {"id": uid},
                    "message": {"chat": {"id": uid, "type": "private"}, "message_id": 993},
                },
                fake_tg, lambda user_id: True, {uid},
            )

        finish.assert_called_once_with(fake_tg, uid, state)
        self.assertEqual(state["step"], "range_skip_confirm")
        self.assertEqual(
            [payload["message_id"] for method, payload in calls if method == "editMessageText"],
            [993, 993],
        )
        self.assertIn("No posts from it were sent", calls[-1][1]["text"])

    def test_interrupted_incomplete_link_mapping_recovers_to_same_process_panel(self):
        uid = 776607
        task = {
            "step": "range_incomplete",
            "queue_task_active": True,
            "animeT_process": True,
            "animeT_starters_configured": True,
            "animeT_task_id": "task-7",
            "animeT_process_number": 1,
            "animeT_queue_total": 1,
            "animeT_status_message_id": 998,
            "animeT_details_message_id": 998,
            "range_panel_id": 998,
            "posts": [{
                "text": "Episode {0count}",
                "reply_markup": {"inline_keyboard": [[{"text": "720p"}]]},
            }],
            "button_refs": [{"text": "720p"}],
            "range_episode_links": {},
            "range_scan_issues": ["Source message 501: link not detected"],
        }
        anime._ANIME_QUEUE_RUNNING.discard(uid)
        calls = []

        class FakeQueue:
            def find_one(self, query):
                return {"active_task_id": "task-7"}

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": 998}}

        with patch.object(anime, "_anime_queue_count", return_value=1), \
             patch.object(anime, "_anime_queue_peek", return_value=task), \
             patch.object(anime, "_anime_queue_collection", return_value=FakeQueue()), \
             patch.object(anime, "_persist_state", return_value=True):
            handled = anime._anime_queue_recover_active(fake_tg, uid, task)

        self.assertTrue(handled)
        self.assertEqual(task["step"], "range_incomplete")
        self.assertTrue(any(
            method == "editMessageText"
            and payload.get("message_id") == 998
            and "Add Manual Links" in str(payload.get("reply_markup"))
            and "Skip Process" in str(payload.get("reply_markup"))
            for method, payload in calls
        ))
        anime._ANIME_QUEUE_RUNNING.discard(uid)

    def test_autolink_starter_prompt_edits_existing_animeT_process_panel(self):
        uid = 776604
        state = {
            "animeT_process": True,
            "animeT_status_message_id": 994,
            "animeT_details_message_id": 994,
            "prompt_ids": [994],
        }
        calls = []
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": 994}}

        with patch.object(anime, "_persist_state", return_value=True):
            anime._anime_auto_prompt_range(fake_tg, uid, state)

        self.assertEqual([method for method, _ in calls], ["editMessageText"])
        self.assertEqual(calls[0][1]["message_id"], 994)
        self.assertEqual(calls[0][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"], "anime:auto:manual")

    def test_manual_link_prompt_reuses_animeT_process_panel(self):
        state = {
            "animeT_process": True,
            "animeT_status_message_id": 993,
            "animeT_details_message_id": 993,
            "count": 2,
            "button_refs": [{
                "post_index": 0, "row": 0, "index": 0, "text": "720p",
            }],
            "prompt_ids": [993],
        }
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": 993}}

        anime._ask_link(fake_tg, 776608, state)

        self.assertEqual([method for method, _ in calls], ["editMessageText"])
        self.assertEqual(calls[0][1]["message_id"], 993)
        self.assertIn("Set link for Post 1", calls[0][1]["text"])
        self.assertEqual(state["link_index"], 0)

    def test_small_caps_done_text_uses_same_setup_completion_as_done_button(self):
        uid = 776605
        state = {
            "step": "posts",
            "posts": [{"text": "Title"}],
            "anime_posts_panel_id": 995,
            "prompt_ids": [995],
        }
        anime._STATES[uid] = state

        with patch.object(anime, "_cleanup_prompt"), \
             patch.object(anime, "_prepare_links", return_value=""), \
             patch.object(anime, "_persist_state", return_value=True), \
             patch.object(anime, "_animeT_setup_complete", return_value=True) as setup:
            handled = anime.handle_message(
                {
                    "chat": {"id": uid, "type": "private"},
                    "from": {"id": uid},
                    "message_id": 996,
                    "text": "ᴅᴏɴᴇ",
                },
                lambda method, payload: {"ok": True, "result": {"message_id": 995}},
                lambda user_id: True, {uid},
            )

        self.assertTrue(handled)
        setup.assert_called_once()
        self.assertEqual(len(state["posts"]), 1, "Small Caps Done must not be saved as a post")

    def test_small_caps_done_callback_completes_posts_setup(self):
        uid = 776610
        state = {
            "step": "posts",
            "posts": [{"text": "Title"}],
            "anime_posts_panel_id": 995,
            "prompt_ids": [995],
        }
        anime._STATES[uid] = state

        with patch.object(anime, "_cleanup_prompt"), \
             patch.object(anime, "_prepare_links", return_value=""), \
             patch.object(anime, "_persist_state", return_value=True), \
             patch.object(anime, "_animeT_setup_complete", return_value=True) as setup:
            handled = anime.handle_callback(
                {
                    "data": "ᴅᴏɴᴇ",
                    "from": {"id": uid},
                    "message": {
                        "chat": {"id": uid, "type": "private"},
                        "message_id": 995,
                    },
                },
                lambda method, payload: {"ok": True},
                lambda user_id: True, {uid},
            )

        self.assertTrue(handled)
        setup.assert_called_once()
        self.assertEqual(len(state["posts"]), 1)
        anime._STATES.pop(uid, None)

    def test_text_content_is_saved_without_command_normalization(self):
        uid = 776606
        state = {"step": "posts", "posts": [], "prompt_ids": []}
        anime._STATES[uid] = state
        original = "MiXeD Case — Title"

        with patch.object(anime, "_persist_state", return_value=True), \
             patch.object(anime, "_send_prompt"), \
             patch.object(anime, "_delete"):
            handled = anime.handle_message(
                {
                    "chat": {"id": uid, "type": "private"},
                    "from": {"id": uid},
                    "message_id": 997,
                    "text": original,
                },
                lambda method, payload: {"ok": True},
                lambda user_id: True, {uid},
            )

        self.assertTrue(handled)
        self.assertEqual(state["posts"][0]["text"], original)
        anime._STATES.pop(uid, None)

    def test_small_caps_starter_continue_text_advances_starter_setup(self):
        uid = 776607
        state = {
            "step": "animeT_starters",
            "animeT_starter_messages": [],
            "prompt_ids": [],
        }
        anime._STATES[uid] = state

        with patch.object(anime, "_cleanup_prompt"), \
             patch.object(anime, "_delete"), \
             patch.object(anime, "_animeT_starters_finish", return_value=True) as finish:
            handled = anime.handle_message(
                {
                    "chat": {"id": uid, "type": "private"},
                    "from": {"id": uid},
                    "message_id": 998,
                    "text": "Cᴏɴᴛɪɴᴜᴇ",
                },
                lambda method, payload: {"ok": True},
                lambda user_id: True, {uid},
            )

        self.assertTrue(handled)
        finish.assert_called_once_with(
            unittest.mock.ANY, uid, state, none=False,
        )
        anime._STATES.pop(uid, None)


class AnimeTPanelAndIdentityTests(unittest.TestCase):
    def test_starter_prompt_shows_continue_only_after_a_starter_saved(self):
        captured = {}
        state = {"animeT_starter_messages":[{"chat_id":123,"message_id":4}],"prompt_ids":[]}
        def fake_tg(method,payload):
            captured.update(payload)
            return {"ok":True,"result":{"message_id":900}}
        anime._animeT_starters_prompt(fake_tg,123,state)
        self.assertEqual([row[0]["text"] for row in captured["reply_markup"]["inline_keyboard"]],
                         ["Continue to Posts","No Starters"])
        self.assertEqual(state["animeT_panel_id"],900)
        self.assertEqual(state["animeT_process_message_id"],900)

    def test_done_button_hidden_until_first_template_post(self):
        captured=[]
        state={"step":"posts","posts":[],"anime_posts_panel_id":901,"prompt_ids":[901]}
        def fake_tg(method,payload):
            captured.append((method,payload))
            return {"ok":True,"result":{"message_id":901}}
        anime._send_prompt(fake_tg,123,state,"Save posts",done=True,done_label="Save Process")
        self.assertEqual(captured[-1][0],"editMessageText")
        self.assertEqual(captured[-1][1]["reply_markup"],{"inline_keyboard":[]})
        state["posts"]=[{"text":"Title"}]
        anime._send_prompt(fake_tg,123,state,"Saved 1",done=True,done_label="Save Process")
        self.assertEqual(captured[-1][1]["reply_markup"]["inline_keyboard"][0][0]["text"],"Save Process")

    def test_process_identity_extracts_title_and_season(self):
        state={"posts":[{"text":"\u2022 Solo Leveling\n\u27a5 Season: 02\n\u27a5 Episode: {0count}\n\u27a5 Quality: 720p"}]}
        title,season=anime._anime_process_identity(state)
        self.assertIn("Solo Leveling",title)
        self.assertEqual(season,"Season 02")


class AnimeTSharedSetupPanelTests(unittest.TestCase):
    def test_done_with_inline_buttons_advances_using_the_same_process_panel(self):
        uid = 776609
        panel_id = 321
        state = {
            "step": "posts",
            "animeT_process": True,
            "queue_mode": True,
            "animeT_panel_id": panel_id,
            "anime_posts_panel_id": panel_id,
            "posts": [{
                "text": "Episode {count}",
                "reply_markup": {
                    "inline_keyboard": [[{"text": "720p", "callback_data": "source-button"}]],
                },
            }],
            "prompt_ids": [panel_id],
        }
        anime._STATES[uid] = state
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": panel_id}}

        try:
            with patch.object(anime, "_persist_state", return_value=True):
                handled = anime.handle_callback(
                    {
                        "data": "anime:done",
                        "from": {"id": uid},
                        "message": {
                            "message_id": panel_id,
                            "chat": {"id": uid, "type": "private"},
                        },
                    },
                    fake_tg, lambda user_id: True, {uid},
                )

            self.assertTrue(handled)
            self.assertEqual(state["step"], "auto_source_first")
            self.assertEqual(len(state["button_refs"]), 1)
            self.assertEqual([method for method, _ in calls], ["editMessageText"])
            self.assertEqual(calls[0][1]["message_id"], panel_id)
            self.assertIn("Forward the FIRST message", calls[0][1]["text"])
        finally:
            anime._STATES.pop(uid, None)

    def test_posts_panel_edits_starter_panel_instead_of_creating_new_message(self):
        state = {
            "step": "posts",
            "animeT_panel_id": 321,
            "posts": [{"text": "Template"}],
            "prompt_ids": [321],
        }
        tg = Mock(return_value={"ok": True, "result": {"message_id": 321}})
        result = anime._send_prompt(tg, 12345, state, "Save posts", done=True, done_label="Save Process")
        self.assertTrue(result["ok"])
        tg.assert_called_once()
        method, payload = tg.call_args.args
        self.assertEqual(method, "editMessageText")
        self.assertEqual(payload["message_id"], 321)
        self.assertEqual(payload["reply_markup"]["inline_keyboard"][0][0]["text"], "Save Process")
        self.assertEqual(state["anime_posts_panel_id"], 321)




class AnimeCommandRemapTests(unittest.TestCase):
    def test_anime_starts_the_existing_queue_and_starter_workflow(self):
        uid = 7654321
        anime._STATES.pop(uid, None)
        try:
            with (
                patch.object(anime, "_anime_queue_count", return_value=0),
                patch.object(anime, "_anime_queue_clear", return_value=True),
                patch.object(anime, "_persist_state", return_value=True),
                patch.object(anime, "_animeT_starters_prompt") as starter_prompt,
                patch.object(anime, "_validate_target", return_value=(True, "", {"title": "Target"}, 123)),
                patch.object(anime, "_FIXED_DESTINATIONS", [-100123]),
                patch.object(anime, "_delete"),
            ):
                handled = anime.handle_message(
                    {"chat": {"id": uid, "type": "private"}, "from": {"id": uid},
                     "message_id": 10, "text": "/anime"},
                    lambda method, payload: {"ok": True, "result": {"message_id": 99}},
                    lambda user_id: True, {uid},
                )
            self.assertTrue(handled)
            self.assertTrue(anime._STATES[uid]["queue_mode"])
            self.assertTrue(anime._STATES[uid]["animeT_process"])
            self.assertEqual(anime._STATES[uid]["step"], "animeT_starters")
            starter_prompt.assert_called_once()
        finally:
            anime._STATES.pop(uid, None)
