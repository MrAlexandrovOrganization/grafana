import json
import tempfile
import unittest
from pathlib import Path

from music.refresh import DEST, FOLDER, UID, publish, snapshot


class Refresh(unittest.TestCase):
    def setUp(self):
        space = tempfile.TemporaryDirectory()
        self.addCleanup(space.cleanup)
        self.root = Path(space.name).resolve() / "dashboards"
        self.root.mkdir()
        self.file = self.root / FOLDER / DEST.name
        self.policy = {
            "org": {"id": 1},
            "org/users": [{"userId": 1, "role": "Admin", "login": "admin"}],
            "users": [{"id": 1, "isAdmin": True}],
            "admin/settings": {
                "auth.anonymous": {"enabled": "false"},
                "auth.proxy": {"enabled": "false"},
                "users": {"allow_sign_up": "false"},
            },
            "org/invites": [],
            "auth/keys": [],
            "serviceaccounts/search": {"totalCount": 0},
            "dashboards/public-dashboards": {"totalCount": 0},
            "search?dashboardUIDs=" + UID: [],
            "search?type=dash-folder&limit=1000": [],
        }
        self.api = self.policy.__getitem__
        self.data = {
            "catalog?archive": {
                "tracks": [{"id": "private", "duration": 12}],
                "yandex": {
                    "history": [
                        {"timestamp": "2026-01-02T00:01:00+03:00", "title": "secret"},
                        {},
                    ]
                },
            },
            "v1/listening": {"version": 1, "events": []},
            "v1/stats": {
                "version": 1,
                "total": {"starts": 0, "seconds": 0, "qualified": 0},
                "tracks": [],
                "artists": [],
                "albums": [],
            },
        }

    def render(self):
        return snapshot(self.data.__getitem__)

    def test_update(self):
        obj = self.render()
        self.assertTrue(publish(self.api, obj, self.root))
        self.assertEqual(json.loads(self.file.read_bytes()), obj)
        self.assertNotIn("secret", self.file.read_text())
        self.assertIn("01.01.26", self.file.read_text())
        self.assertFalse(publish(self.api, self.render(), self.root))
        self.data["catalog?archive"]["tracks"].append({"id": "next", "duration": 5})
        self.assertTrue(publish(self.api, self.render(), self.root))
        self.assertNotEqual(json.loads(self.file.read_bytes()), obj)

    def test_fail_closed(self):
        publish(self.api, self.render(), self.root)
        self.policy["org/users"].append({"role": "Viewer"})
        with self.assertRaises(PermissionError):
            publish(self.api, self.render(), self.root)
        self.assertFalse(self.file.exists())

    def test_collision(self):
        self.policy["search?dashboardUIDs=" + UID].append({"uid": UID})
        with self.assertRaises(FileExistsError):
            publish(self.api, self.render(), self.root)
        self.file.parent.mkdir()
        self.file.write_text("{}")
        with self.assertRaises(FileExistsError):
            publish(self.api, self.render(), self.root)
        self.assertEqual(self.file.read_text(), "{}")

    def test_concurrent_playback(self):
        calls = []

        def read(path):
            calls.append(path)
            if path == "v1/stats":
                return dict(self.data[path], generation=len(calls))
            return self.data[path]

        with self.assertRaises(RuntimeError):
            snapshot(read)
        self.assertEqual(calls.count("v1/listening"), 3)
