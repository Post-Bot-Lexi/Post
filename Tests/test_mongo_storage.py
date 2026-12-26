from core.mongo_storage import MongoStorage


class FakeDatabase:
    def __init__(self, name):
        self.name = name
        self.collections = {}

    def __getitem__(self, name):
        self.collections.setdefault(name, object())
        return self.collections[name]


class FakeAdmin:
    def command(self, name):
        assert name == "ping"
        return {"ok": 1}


class FakeClient:
    def __init__(self, *args, **kwargs):
        self.admin = FakeAdmin()
        self.databases = {}

    def __getitem__(self, name):
        self.databases.setdefault(name, FakeDatabase(name))
        return self.databases[name]

    def close(self):
        pass


def test_each_service_uses_its_configured_database_directly(monkeypatch):
    from core import mongo_storage

    client = FakeClient()
    monkeypatch.setattr(mongo_storage, "MongoClient", lambda *args, **kwargs: client)

    primary = MongoStorage("mongodb://example", "Post")
    secondary = MongoStorage("mongodb://example", "PostSecondary")

    assert primary.raw_db is client["Post"]
    assert primary.db["drafts"] is client["Post"]["drafts"]
    assert secondary.raw_db is client["PostSecondary"]
    assert secondary.db["drafts"] is client["PostSecondary"]["drafts"]
    assert primary.db is not secondary.db
    assert not hasattr(primary, "instance_id")
    assert not hasattr(secondary, "instance_id")


def test_same_collection_name_is_independent_across_databases(monkeypatch):
    from core import mongo_storage

    client = FakeClient()
    monkeypatch.setattr(mongo_storage, "MongoClient", lambda *args, **kwargs: client)

    primary = MongoStorage("mongodb://example", "Post")
    secondary = MongoStorage("mongodb://example", "PostSecondary")

    assert primary.db["b2_alarms"] is not secondary.db["b2_alarms"]
    assert primary.db["b2_post_drafts"] is not secondary.db["b2_post_drafts"]
    assert primary.db["scheduled_tasks"] is not secondary.db["scheduled_tasks"]
