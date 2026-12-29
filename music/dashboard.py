"""Offline compiler for private, bounded Grafana snapshots."""

import argparse
import json
import math
import os
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

SOURCE = {"type": "grafana", "uid": "grafana"}
MODES = ["manual", "auto", "repeat"]
COLORS = ["#55C9B0", "#7198FA", "#FFB357", "#C596FF"]


def aggregate(catalog, log, stats):
    if log["version"] != 1 or stats["version"] != 1:
        raise ValueError("Нужен экспорт listening и stats v1")
    tracks = {t["id"]: t for t in catalog["tracks"] or []}
    sessions = defaultdict(list)
    heat, durations, sources = Counter(), Counter(), Counter()
    daily = defaultdict(Counter)
    weeks = defaultdict(Counter)
    first = {}
    seeks = missing = 0
    for e in log["events"] or []:
        tid = e["track"]
        if tid not in tracks:
            missing += 1
            continue
        sessions[tid, e["session"]].append(e)
        seeks += e["kind"] == "seek"
    heard = Counter()
    for (tid, _), events in sessions.items():
        events.sort(key=lambda e: e["seq"])
        start = events[0]
        amount = 0
        for e in events:
            seconds = min(tracks[tid]["duration"], e["to"]) - max(0, e["from"])
            if seconds <= 0:
                continue
            amount += seconds
            end = datetime.fromtimestamp(e["at"] / 1000, UTC) + timedelta(
                minutes=e["offset"]
            )
            while seconds > 0:
                hour = (end - timedelta(microseconds=1)).replace(
                    minute=0, second=0, microsecond=0
                )
                part = min(seconds, (end - hour).total_seconds())
                day = hour.date()
                daily[day][e["mode"]] += part
                weeks[day - timedelta(days=day.weekday())][e["mode"]] += part
                heat[day.weekday(), hour.hour] += part
                seconds -= part
                end = hour
        if not amount and start["kind"] != "start":
            continue
        durations[sum(amount >= n for n in (1e-12, 10, 30, 120, 300))] += 1
        if amount:
            heard[tid] += amount
            first[tid] = min(first.get(tid, start["at"]), start["at"])
            sources["Яндекс" if tracks[tid].get("yandexId") else "Без ID Яндекса"] += (
                amount
            )
    total = stats["total"]
    if (
        sum(durations.values()) != total["starts"]
        or not math.isclose(sum(heard.values()), total["seconds"], abs_tol=0.001)
        or any(
            t["id"] not in tracks
            or not math.isclose(heard[t["id"]], t["seconds"], abs_tol=0.001)
            for t in stats["tracks"]
        )
    ):
        raise ValueError("Экспорты расходятся. Повторите выгрузку без воспроизведения.")
    return daily, weeks, heat, durations, sources, first, seeks, missing


def dashboard(catalog, log, stats):
    daily, weeks, heat, durations, sources, first, seeks, missing = aggregate(
        catalog, log, stats
    )
    total = stats["total"]
    panels = []
    y = 0

    def add(kind, title, h, x=0, w=24, options=None, config=None, targets=None):
        nonlocal y
        panels.append(
            {
                "id": len(panels) + 1,
                "type": kind,
                "title": title,
                "gridPos": {"x": x, "y": y, "w": w, "h": h},
                "options": options or {},
                "fieldConfig": config or {},
                "targets": targets or [],
                "datasource": SOURCE,
            }
        )
        if x + w == 24:
            y += h

    def note(title, body, h=4):
        add("text", title, h, options={"mode": "markdown", "content": body})

    def chart(
        title, columns, rows, unit="short", x=0, w=12, h=9, vertical=False, matrix=False
    ):
        if not rows and not total["starts"]:
            return
        if not rows:
            add(
                "text",
                title,
                h,
                x,
                w,
                {"mode": "markdown", "content": "Нет данных за этот период."},
            )
            return
        fields = [
            {"name": name, "type": "number" if i else "string"}
            for i, name in enumerate(columns)
        ]
        frame = {
            "schema": {"refId": "A", "fields": fields},
            "data": {"values": list(zip(*rows))},
        }
        targets = [
            {
                "refId": "A",
                "queryType": "snapshot",
                "datasource": SOURCE,
                "snapshot": [frame],
            }
        ]
        overrides = [
            {
                "matcher": {"id": "byName", "options": columns[0]},
                "properties": [{"id": "unit", "value": "string"}],
            }
        ]
        for i, name in enumerate(columns[1:]):
            overrides.append(
                {
                    "matcher": {"id": "byName", "options": name},
                    "properties": [
                        {
                            "id": "color",
                            "value": {"mode": "fixed", "fixedColor": COLORS[i % 4]},
                        }
                    ],
                }
            )
        defaults = {"unit": unit, "decimals": 1 if unit in ("s", "percentunit") else 0}
        if unit == "percentunit":
            defaults.update(min=0, max=1)
        options = {
            "orientation": "vertical" if vertical else "horizontal",
            "stacking": "normal",
            "showValue": "never" if vertical else "auto",
            "barRadius": 0.04,
            "xTickLabelRotation": -45 if vertical else 0,
            "legend": {
                "showLegend": len(columns) > 2,
                "placement": "bottom",
                "displayMode": "list",
            },
            "tooltip": {"mode": "multi"},
            "xField": columns[0],
        }
        if matrix:
            defaults = {
                "custom": {
                    "width": 64 if len(columns) == 5 else 80,
                    "cellOptions": {"type": "color-background", "mode": "basic"},
                },
                "color": {"mode": "continuous-BlPu"},
                "min": 0,
                "max": max(heat.values()) / 60,
                "decimals": 2,
            }
            overrides = [
                {
                    "matcher": {"id": "byName", "options": "Час"},
                    "properties": [
                        {"id": "custom.cellOptions", "value": {"type": "auto"}}
                    ],
                }
            ]
            options = {"showHeader": True, "cellHeight": "sm"}
        add(
            "table" if matrix else "barchart",
            title,
            h,
            x,
            w,
            options,
            {"defaults": defaults, "overrides": overrides},
            targets,
        )

    archive = (catalog.get("yandex") or {}).get("history")
    imported = Counter()
    for entry in archive or []:
        try:
            stamp = datetime.fromisoformat(entry["timestamp"])
        except (ValueError, KeyError, TypeError):
            continue
        if stamp.tzinfo:
            imported[stamp.astimezone(UTC).date()] += 1
    dates = sorted(daily)
    span = f"{dates[0]} — {dates[-1]}" if dates else "Нет измеренных интервалов"
    note(
        "Фонотека   /   " + span,
        f"Звучание **{timedelta(seconds=round(total['seconds']))}** · треков **{len(first)}** · "
        f"**{total['qualified']}** зачтено из **{total['starts']}** сессий · перемоток **{seeks}**.  \n"
        "Снимок журнала v1. Время по местным часам плеера. Паузы и скачки позиции исключены, повторные интервалы учтены.",
        5,
    )
    if imported:
        chart(
            "Яндекс · записи архива по дням (UTC)",
            ["День", "Записи"],
            [
                [day.strftime("%d.%m.%y"), imported[day]]
                for day in sorted(imported)[-14:]
            ],
            w=24,
            vertical=True,
        )
    if not total["starts"]:
        note(
            "Журнал плеера пока пуст",
            "Архив не сообщает время звучания. После первого запуска здесь появятся сессии, пропуски и повторы. "
            "Для рейтингов по времени, карты часов и любимых участков нужны интервалы плеера.",
            6,
        )
    for data, title, limit in [
        (daily, "Дни", 14),
        (weeks, "Недели с пн", 12),
    ]:
        chart(
            title + f" · до {limit} периодов",
            ["Дата", "Вручную", "Авто", "Повтор"],
            [
                [d.strftime("%d.%m.%y")] + [round(data[d][m], 3) for m in MODES]
                for d in sorted(data)[-limit:]
            ],
            "s",
            0 if data is daily else 12,
            vertical=True,
        )
    for start, stop, x in [(0, 4, 0), (4, 7, 12)]:
        days = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"][start:stop]
        chart(
            f"Ритм недели · {days[0]}–{days[-1]} · минуты",
            ["Час", *days],
            [
                [f"{hour:02}"]
                + [
                    heat[d, hour] / 60 if (d, hour) in heat else None
                    for d in range(start, stop)
                ]
                for hour in range(24)
            ]
            if heat
            else [],
            h=26,
            x=x,
            matrix=True,
        )
    chart(
        "Сессии по времени звучания",
        ["Время", "Сессии"],
        [
            [name, durations[i]]
            for i, name in enumerate(
                ["0 с", "<10 с", "10–29 с", "30–119 с", "2–5 мин", "≥5 мин"]
            )
        ]
        if total["starts"]
        else [],
        w=12,
    )
    repeats = Counter(min(t["repeats"], 4) for t in stats["tracks"])
    chart(
        "Повторные запуски на трек",
        ["Повторы", "Треки"],
        [[str(i) if i < 4 else "4+", repeats[i]] for i in range(5)] if repeats else [],
        x=12,
    )
    if total["starts"]:
        note(
            "Как читать рейтинги",
            "Первые пять по времени. Зачёт от 30 с или половины трека, если она короче. Пропуск — skip до зачёта. "
            "Охват — средняя доля уникальных участков за сессию. Повтор одного места не увеличивает охват.",
            5,
        )
    for group, title in [
        ("tracks", "Треки"),
        ("artists", "Исполнители"),
        ("albums", "Альбомы"),
    ]:
        top = stats[group][:5]
        labels = [f"№{i + 1} · {m['name'][:24]}" for i, m in enumerate(top)]
        chart(
            title + " · время",
            ["Место", "Звучание"],
            [[n, m["seconds"]] for n, m in zip(labels, top)],
            "s",
            w=8,
        )
        chart(
            title + " · сессии",
            ["Место", "Зачёт", "Пропуск", "Прочие"],
            [
                [
                    f"№{i + 1}",
                    m["qualified"],
                    m["skips"],
                    m["starts"] - m["qualified"] - m["skips"],
                ]
                for i, m in enumerate(top)
            ],
            x=8,
            w=8,
        )
        chart(
            title + " · охват",
            ["Место", "Охват"],
            [[f"№{i + 1}", m["completion"]] for i, m in enumerate(top)],
            "percentunit",
            x=16,
            w=8,
        )
    cutoff = 0
    if first:
        cutoff = max(
            e["at"]
            for e in log["events"]
            if e["track"] in first and e["to"] > e["from"]
        )
    recent = {
        e["track"]
        for e in log["events"] or []
        if e["track"] in first
        and e["to"] > e["from"]
        and e["at"] > cutoff - 7 * 86400000
    }
    new = sum(first[t] > cutoff - 7 * 86400000 for t in recent)
    chart(
        "7 суток до последнего интервала",
        ["Выборка", "Впервые в журнале", "Знакомые"],
        [["Треки", new, len(recent) - new]] if recent else [],
        w=24,
        h=6,
    )
    lengths = {t["id"]: t["duration"] for t in catalog["tracks"] or []}
    fragments = []
    for i, t in enumerate(stats["tracks"][:5]):
        if t["seconds"] > 0:
            bins = t["bins"]
            index = bins.index(max(bins))
            step = lengths[t["id"]] / len(bins)
            fragments.append(
                [f"№{i + 1} · {index * step:.1f}–{(index + 1) * step:.1f} с", max(bins)]
            )
    chart(
        "Пик звучания · № трека",
        ["Участок", "Звучание"],
        fragments,
        "s",
    )
    chart(
        "Звучание по привязке трека",
        ["Каталог", "Время"],
        list(sources.items()),
        "s",
        x=12,
    )
    coverage = defaultdict(Counter)
    for t in catalog["tracks"] or []:
        source = "Яндекс ID" if t.get("yandexId") else "Без ID Яндекса"
        coverage[source][t["id"] in first] += 1
    chart(
        "Покрытие каталога · треки",
        ["Источник", "Звучали", "Нет интервалов"],
        [[name, counts[True], counts[False]] for name, counts in coverage.items()],
        w=24,
        h=7,
    )
    history = sum(not e.get("session") for e in catalog.get("history") or [])
    note(
        "Границы данных",
        f"Выгрузка истории Яндекса — {len(archive) if isinstance(archive, list) else 'нет данных'}. "
        "На графике до 14 последних дат архива с известным часовым поясом. "
        f"Старых запусков без сессии в выборке — {history}. Событий вне каталога — {missing}. "
        "Эти записи исключены. Привязка Яндекса не указывает, где играл трек. "
        "Повтор — отдельная сессия repeat. Участок — одна из 40 равных частей, при равенстве первая. "
        "Пустая ячейка означает отсутствие интервалов. История до начала регистрации неизвестна.",
        8,
    )
    return {
        "uid": "music-private-v1",
        "title": "Фонотека · прослушивания",
        "editable": False,
        "schemaVersion": 41,
        "timepicker": {"hidden": True},
        "refresh": "",
        "panels": panels,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("catalog", "listening", "stats", "output"):
        parser.add_argument(key, type=Path)
    args = parser.parse_args()
    result = dashboard(
        *(
            json.loads(p.read_bytes())
            for p in (args.catalog, args.listening, args.stats)
        )
    )
    with os.fdopen(
        os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w"
    ) as out:
        json.dump(result, out, ensure_ascii=False, indent=2)
        out.write("\n")
