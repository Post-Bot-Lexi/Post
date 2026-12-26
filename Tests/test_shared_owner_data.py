import unittest
from types import SimpleNamespace
from unittest.mock import patch

import bot


class FakeQuery:
    def __init__(self, storage, table):
        self.storage = storage
        self.table = table
        self.filters = {}
        self.operation = "select"
        self.payload = {}
        self.sort_field = None
        self.desc = False
        self.limit_count = None

    def select(self, *_args, **_kwargs):
        self.operation = "select"
        return self

    def update(self, payload):
        self.operation = "update"
        self.payload = dict(payload)
        return self

    def upsert(self, payload, on_conflict=None):
        self.operation = "upsert"
        self.payload = dict(payload)
        return self

    def delete(self):
        self.operation = "delete"
        return self

    def eq(self, field, value):
        self.filters[field] = value
        return self

    def in_(self, field, values):
        self.filters[field] = {"$in": list(values)}
        return self

    def order(self, field, desc=False):
        self.sort_field, self.desc = field, desc
        return self

    def limit(self, count):
        self.limit_count = count
        return self

    def _matches(self, row):
        for field, expected in self.filters.items():
            value = row.get(field)
            if isinstance(expected, dict) and "$in" in expected:
                if value not in expected["$in"]:
                    return False
            elif value != expected:
                return False
        return True

    def execute(self):
        rows = self.storage.collections.setdefault(self.table, [])
        if self.operation == "update":
            changed = 0
            for row in rows:
                if self._matches(row):
                    row.update(self.payload)
                    changed += 1
            return SimpleNamespace(data=[], count=changed)
        if self.operation == "upsert":
            key = self.payload.get("id")
            for row in rows:
                if row.get("id") == key:
                    row.update(self.payload)
                    break
            else:
                rows.append(dict(self.payload))
            return SimpleNamespace(data=[dict(self.payload)], count=1)
        if self.operation == "delete":
            kept = [row for row in rows if not self._matches(row)]
            removed = len(rows) - len(kept)
            self.storage.collections[self.table] = kept
            return SimpleNamespace(data=[], count=removed)
        result = [dict(row) for row in rows if self._matches(row)]
        if self.sort_field:
            result.sort(key=lambda row: row.get(self.sort_field) or "", reverse=self.desc)
        if self.limit_count is not None:
            result = result[:self.limit_count]
        return SimpleNamespace(data=result, count=len(result))


class FakeStorage:
    def __init__(self, **collections):
        self.collections = collections

    def table(self, name):
        return FakeQuery(self, name)


class SharedOwnerDraftTests(unittest.TestCase):
    def setUp(self):
        bot._SHARED_OWNER_MIGRATED_TABLES.clear()
        bot.DRAFT_CACHE.clear()
        self.storage = FakeStorage(
            drafts=[
                {"id": "owner-a", "admin_id": 111, "data": {"name": "A"}, "updated_at": "3"},
                {"id": "owner-b", "admin_id": 222, "data": {"name": "B"}, "updated_at": "2"},
                {"id": "regular-user", "admin_id": 333, "data": {"name": "Private"}, "updated_at": "1"},
            ],
            b2_post_templates=[
                {"id": "template-a", "admin_id": 111, "name": "A", "data": {}},
                {"id": "template-b", "admin_id": 222, "name": "B", "data": {}},
            ],
        )
        self.storage_context = patch.object(bot, "supabase", self.storage)
        self.storage_context.start()
        self.owners_context = patch.object(bot, "OWNER_IDS", {111, 222})
        self.admins_context = patch.object(bot, "ADMIN_IDS", {111, 222})
        self.owners_context.start()
        self.admins_context.start()

    def tearDown(self):
        self.admins_context.stop()
        self.owners_context.stop()
        self.storage_context.stop()
        bot._SHARED_OWNER_MIGRATED_TABLES.clear()
        bot.DRAFT_CACHE.clear()

    def test_existing_owner_drafts_are_merged_but_regular_user_data_stays_private(self):
        first_owner = bot._drafts_load(111)
        second_owner = bot._drafts_load(222)

        self.assertEqual({item["id"] for item in first_owner}, {"owner-a", "owner-b"})
        self.assertEqual({item["id"] for item in second_owner}, {"owner-a", "owner-b"})
        self.assertTrue(all(item["created_by"] == 111 for item in first_owner))
        self.assertTrue(all(item["created_by"] == 222 for item in second_owner))
        docs = self.storage.collections["drafts"]
        self.assertEqual({row["admin_id"] for row in docs if row["id"].startswith("owner-")}, {0})
        self.assertEqual(next(row for row in docs if row["id"] == "regular-user")["admin_id"], 333)

    def test_future_owner_gets_the_existing_shared_drafts_and_legacy_data(self):
        bot._drafts_load(111)
        bot._SHARED_OWNER_MIGRATED_TABLES.clear()
        with patch.object(bot, "OWNER_IDS", {111, 222, 444}), patch.object(bot, "ADMIN_IDS", {111, 222, 444}):
            self.storage.collections["drafts"].append(
                {"id": "future-owner-old", "admin_id": 444, "data": {"name": "Legacy"}, "updated_at": "4"}
            )
            drafts = bot._drafts_load(444)

        self.assertEqual({item["id"] for item in drafts}, {"owner-a", "owner-b", "future-owner-old"})
        self.assertTrue(all(item["created_by"] == 444 for item in drafts))

    def test_owner_templates_are_shared_and_legacy_templates_are_migrated(self):
        a = bot._templates_load(111)
        b = bot._templates_load(222)
        self.assertEqual({row["id"] for row in a}, {"template-a", "template-b"})
        self.assertEqual({row["id"] for row in b}, {"template-a", "template-b"})
        self.assertEqual({row["admin_id"] for row in self.storage.collections["b2_post_templates"]}, {0})

    def test_owner_draft_cache_is_shared_but_loaded_actor_identity_is_local(self):
        draft = {"id": "new-shared", "created_by": 111, "name": "Shared"}
        with patch.object(bot, "_media_items_get", return_value=[]), patch.object(bot, "_button_state_sync"):
            self.assertTrue(bot.draft_save(draft))

        stored = next(row for row in self.storage.collections["drafts"] if row["id"] == "new-shared")
        self.assertEqual(stored["admin_id"], 0)
        loaded = bot.draft_load("new-shared", 222)
        self.assertEqual(loaded["name"], "Shared")
        self.assertEqual(loaded["created_by"], 222)

    def test_regular_users_keep_their_own_draft_scope(self):
        user_rows = bot._drafts_load(333)
        self.assertEqual([row["id"] for row in user_rows], ["regular-user"])


if __name__ == "__main__":
    unittest.main()
