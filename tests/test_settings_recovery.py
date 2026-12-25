import asyncio
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, patch

from features import destination_picker as picker, ongoing_format


class Selection(unittest.TestCase):
    def test_visible_origin_requires_manage_chat(self):
        state = {}
        row = picker.keyboard(state)["keyboard"][0]
        for i, (origin, key, kind) in enumerate([
                ("channel", "chat", "channel"), ("chat", "sender_chat", "supergroup")]):
            request = row[i]["request_chat"]
            self.assertTrue(request["user_administrator_rights"]["can_manage_chat"])
            message = {"forward_origin": {"type": origin, key: {"id": -10021, "type": kind}}}
            tg = Mock(return_value=dict(ok=True, result=dict(status="member")))
            with self.assertRaises(ValueError):
                picker.selection(tg, 42, state, message)
            tg.return_value["result"] = dict(status="administrator", can_manage_chat=True)
            selected = picker.selection(tg, 42, state, message)
            tg.assert_called_with("getChatMember", {"chat_id": -10021, "user_id": 42})
            self.assertEqual(selected["request_id"], request["request_id"])
        with self.assertRaises(ValueError):
            picker.selection(tg, 42, state, {"forward_origin": {"type":"hidden_user"}})

    def test_ongoing_values(self):
        fields = ongoing_format.fields("‣ Show\n💬 𝐀ᴜᴅɪᴏ: Dual\n━━━\nJoin @Example")
        self.assertEqual(fields, dict(name="Show", audio="Dual", divider="━━━", branding="@Example"))
        self.assertEqual(ongoing_format.fields("Visit https://t.me/Example")["branding"], "https://t.me/Example")


class Recovery(unittest.IsolatedAsyncioTestCase):
    async def test_disconnect_during_forward_does_not_duplicate(self):
        from features import anime_autolinks as links
        client = AsyncMock()
        async def messages(*args, **kwargs):
            yield Obj(id=13, text="Episode 01")
            yield Obj(id=14, text="Episode 02")
        client.iter_messages = messages
        client.get_messages.return_value = []
        client.forward_messages.side_effect = [True, ConnectionResetError()]
        def status(text):
            pass
        def store(value):
            status.progress_state = value
        status.save_progress = store
        cfg = {"helpers": ["XBot"], "forward_delay_ms": 0}
        with patch.object(links, "_start_collecting", return_value=(1, True)) as start:
            with self.assertRaises(RuntimeError) as error:
                await links._run(client, 9, 13, 14, 12, status, cfg=cfg)
            self.assertTrue(links.connection_failure(error.exception))
            self.assertEqual(status.progress_state["counts"], {"XBot": 1})
            button = Obj(text="Generate Links", click=AsyncMock())
            panel = Obj(buttons=[[button]])
            with patch.object(links, "_find_count_panel", return_value=(panel, 2)), patch.object(
                    links, "_wait_generation", side_effect=ConnectionError()):
                for _ in range(2):
                    with self.assertRaises(ConnectionError):
                        await links._run(client, 9, 13, 14, 12, status, cfg=cfg)
            button.click.assert_awaited_once()
            start.assert_awaited_once()
            self.assertEqual(client.forward_messages.await_count, 2)

    async def test_verification_checks_new_link(self):
        from features import owner_settings as setup
        client = AsyncMock()
        button = Obj(text="Generate Links", click=AsyncMock())
        client.send_message.side_effect = [Obj(id=i) for i in [1, 3, 4, 6]]
        client.get_messages.side_effect = [
            [Obj(id=2, text="Send me the anime")], [Obj(id=5, text="Send me the anime")],
            [Obj(id=7, text="Files added: 1", buttons=[[button]])], [Obj(id=90)],
            [Obj(id=8, text="Anime links completed: 1/1")],
            [Obj(id=91, text="https://t.me/TestBot?start=abc")]]
        await asyncio.wait_for(setup._probe_one(client, 1, 2, "TestBot"), 2)
        self.assertEqual([c.args[1] for c in client.send_message.await_args_list[:3]], ["/anime","/cancel","/anime"])
        button.click.assert_awaited_once()
