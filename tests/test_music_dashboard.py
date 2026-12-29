import json
import unittest
from pathlib import Path

from music.dashboard import aggregate, dashboard


def fixture():
    track = {
        "id": "synthetic-id",
        "title": "Сигнал А",
        "artist": "Автор А",
        "album": "Сборник А",
        "duration": 100,
        "yandexId": "private-id",
    }
    catalog = {"tracks": [track], "history": [{}], "yandex": {"history": [{}, {}]}}
    events = []
    for i, (mode, kind, start, end) in enumerate(
        [("manual", "seek", 0, 20), ("repeat", "end", 0, 10), ("auto", "skip", 0, 1)]
    ):
        base = {
            "track": track["id"],
            "session": f"{i:032x}",
            "mode": mode,
            "offset": 180,
        }
        for seq, (action, a, b) in enumerate(
            [("start", 0, 0), (kind, start, end)]
            + ([("close", 5, 20)] if i == 0 else []),
            1,
        ):
            events.append(
                dict(
                    base,
                    seq=seq,
                    kind=action,
                    at=1736110800000 + 1000 * [-10, 10, 25][seq - 1] + i * 3600000,
                    **{"from": a, "to": b, "position": b},
                )
            )
    metric = {
        "seconds": 46,
        "starts": 3,
        "qualified": 1,
        "skips": 1,
        "repeats": 1,
        "completion": 31 / 300,
        "manual": 1,
        "auto": 1,
    }
    stats = {
        "version": 1,
        "total": metric,
        "tracks": [
            dict(
                metric,
                id=track["id"],
                name=track["title"],
                bins=[6, 5, 7.5, 7.5, 5, 5, 5, 5] + [0] * 32,
            )
        ],
        "artists": [dict(metric, name="Автор А")],
        "albums": [dict(metric, name="Сборник А")],
    }
    return catalog, {"version": 1, "events": events}, stats


class Check(unittest.TestCase):
    def test_intervals(self):
        c, l, s = fixture()
        daily, weeks, heat, durations, sources, first, seeks, missing = aggregate(
            c, l, s
        )
        self.assertEqual(next(iter(weeks.values()))["manual"], 25)
        self.assertEqual(len(daily), 2)
        self.assertEqual(heat, {(6, 23): 10, (0, 0): 25, (0, 1): 10, (0, 2): 1})
        self.assertEqual(durations, {1: 1, 2: 1, 3: 1})
        self.assertEqual(sources, {"Яндекс": 46})
        self.assertEqual((len(first), seeks, missing), (1, 1, 0))
        result = dashboard(c, l, s)
        data = json.dumps(result)
        for private in ["synthetic-id", "private-id", "0" * 32, "http://", "https://"]:
            self.assertNotIn(private, data)
        self.assertTrue(
            all(p["datasource"]["uid"] == "grafana" for p in result["panels"])
        )

    def test_mismatch(self):
        c, l, s = fixture()
        l["events"].pop()
        with self.assertRaises(ValueError):
            dashboard(c, l, s)
        l["version"] = 2
        with self.assertRaises(ValueError):
            dashboard(c, l, s)

    def test_empty(self):
        result = dashboard(
            {"tracks": []},
            {"version": 1, "events": []},
            {
                "version": 1,
                "total": {"starts": 0, "seconds": 0, "qualified": 0},
                "tracks": [],
                "artists": [],
                "albums": [],
            },
        )
        self.assertFalse(any(p["targets"] for p in result["panels"]))

    def test_example(self):
        self.assertEqual(
            json.loads(
                (
                    Path(__file__).resolve().parents[1] / "music" / "example.json"
                ).read_text()
            ),
            json.loads(json.dumps(dashboard(*fixture()))),
        )

    def test_partial_sources_and_unheard_tracks(self):
        c, log, stats = fixture()
        c.pop("yandex")
        c["tracks"].append({"id": "unheard", "duration": 30})
        log["events"].append({"track": "deleted"})
        log["events"].reverse()
        result = dashboard(c, log, stats)
        coverage = result["panels"][-2]["targets"][0]["snapshot"][0]["data"]["values"]
        self.assertEqual(coverage[1:], [(1, 0), (0, 1)])
        note = result["panels"][-1]["options"]["content"]
        self.assertIn("Яндекса — нет данных", note)
        self.assertIn("вне каталога — 1", note)
