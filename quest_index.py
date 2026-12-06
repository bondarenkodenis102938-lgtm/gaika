"""Читаемый слой над сырыми данными FTB Quests для Гайки.

Сырые таблицы (quest_definitions, quest_tasks, progress_observations) не трогаем.
Поверх них строим:
  qx_lang    - переводы {quests.xxx} -> текст (если collector смог найти lang-файл)
  qx_quest   - квест с готовым названием, главой, этапом (tier), предметами
  qx_item    - предметы из задач/наград, по одному на строку (для поиска)
  qx_dep     - зависимости квестов
  v_quest_done - вид: кто и когда реально закрыл квест (по FTB: completed -> время в мс)

Все функции отдают ТОЛЬКО человекочитаемые названия, без голых ID там, где название есть.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import posixpath
import re
from typing import Any

from world_db import connect, resolve_player

# имя файла главы (без .snbt) -> (порядок этапа, код этапа, название). None = побочная глава.
CHAPTERS = {
    "questsstoneage":  (1, "STONE", "Каменный век"),
    "questsmetallurgy": (2, "METAL", "Металлургия (TFC)"),
    "questssteam_age": (3, "STEAM", "Паровой век"),
    "lv__low_voltage": (4, "LV", "LV Low Voltage"),
    "mv__medium_voltage": (5, "MV", "MV Medium Voltage"),
    "hv__high_voltage": (6, "HV", "HV High Voltage"),
    "ev__extreme_voltage": (7, "EV", "EV Extreme Voltage"),
    "iv__insane_voltage": (8, "IV", "IV Insane Voltage"),
    "applied_energistics_2": (None, None, "Applied Energistics 2"),
    "cc": (None, None, "Компьютеры (CC)"),
    "chemical_elements": (None, None, "Химические элементы"),
    "gregtech_energy": (None, None, "Энергетика GregTech"),
    "ore_processing": (None, None, "Переработка руды"),
    "progression": (None, None, "Развитие"),
    "queststfg": (None, None, "TFG"),
    "tips__combat": (None, None, "Советы: бой"),
    "tips__tools": (None, None, "Советы: инструменты"),
}
STAGE_MIN_PERCENT = 10  # этап игрока = высший tier, где закрыто хотя бы столько % квестов

SCHEMA = """
CREATE TABLE IF NOT EXISTS qx_lang (key TEXT PRIMARY KEY, text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS qx_quest (
    quest_id TEXT PRIMARY KEY, chapter_id TEXT, chapter_file TEXT, chapter_name TEXT,
    chapter_order INTEGER, tier_order INTEGER, tier TEXT,
    title TEXT, title_source TEXT, description TEXT, items_text TEXT, task_count INTEGER
);
CREATE TABLE IF NOT EXISTS qx_item (quest_id TEXT, role TEXT, item_id TEXT, count INTEGER);
CREATE INDEX IF NOT EXISTS qx_item_q ON qx_item(quest_id);
CREATE TABLE IF NOT EXISTS qx_dep (quest_id TEXT, dep_id TEXT);
CREATE INDEX IF NOT EXISTS qx_dep_q ON qx_dep(quest_id);
CREATE INDEX IF NOT EXISTS qx_dep_d ON qx_dep(dep_id);
CREATE VIEW IF NOT EXISTS v_quest_done AS
    SELECT scope_type, scope_id, object_id AS quest_id, CAST(value_json AS INTEGER) AS done_ms
    FROM progress_observations WHERE state_kind='completed' AND object_type='quest';
"""

_KEY_RE = re.compile(r"^\{([^{}]+)\}$")
_COLOR_RE = re.compile(r"&[0-9a-fk-orA-FK-OR]")
_FILTER_ITEM_RE = re.compile(r"item\(([a-z0-9_.\-]+:[a-z0-9_/.\-]+)\)")


# ---------------------------------------------------------------- lang

def clean_text(text: str) -> str:
    return _COLOR_RE.sub("", str(text)).replace("\\n", " ").strip()


def sync_lang(sftp, root: str, db) -> int:
    """Достаёт ключи quests.* из lang-файлов сервера. Вызывается из collector.run_sync.

    Ищет kubejs/assets/<namespace>/lang/en_us.json. Нужный путь можно задать явно
    через QUEST_LANG_PATHS в .env (через запятую, относительно SFTP_ROOT).
    """
    import os
    db.executescript(SCHEMA)
    paths = [p.strip() for p in os.getenv("QUEST_LANG_PATHS", "").split(",") if p.strip()]
    if not paths:
        base = posixpath.join(root, "kubejs/assets")
        try:
            namespaces = [e.filename for e in sftp.listdir_attr(base)]
        except IOError:
            namespaces = []
        paths = [posixpath.join("kubejs/assets", ns, "lang/en_us.json") for ns in namespaces]
    found = {}
    stamps = []
    for rel in paths:
        full = posixpath.join(root, rel)
        try:
            attr = sftp.stat(full)
            with sftp.open(full, "rb") as remote:
                raw = remote.read(8_000_000)
            data = json.loads(raw.decode("utf-8", "replace"))
        except (IOError, ValueError):
            continue
        stamps.append((rel, "%s:%s" % (attr.st_size, int(attr.st_mtime or 0))))
        if isinstance(data, dict):
            for key, text in data.items():
                if isinstance(key, str) and key.startswith("quests.") and isinstance(text, (str, list)):
                    found[key] = text if isinstance(text, str) else "\n".join(map(str, text))
    signature = ";".join("%s=%s" % s for s in stamps)
    row = db.execute("SELECT content_hash FROM sync_state WHERE source_key='qx_lang'").fetchone()
    if found and not (row and row["content_hash"] == signature):
        with db:
            db.execute("DELETE FROM qx_lang")
            db.executemany("INSERT INTO qx_lang(key,text) VALUES(?,?)", found.items())
            db.execute(
                "INSERT INTO sync_state(source_key,source_path,content_hash,size_bytes,mtime,synced_at,parser_version) "
                "VALUES('qx_lang','kubejs lang',?,0,0,strftime('%s','now'),'qx-1') "
                "ON CONFLICT(source_key) DO UPDATE SET content_hash=excluded.content_hash,synced_at=excluded.synced_at",
                (signature,))
    total = db.execute("SELECT COUNT(*) FROM qx_lang").fetchone()[0]
    print("LANG keys in database:", total, flush=True)
    return total


# ---------------------------------------------------------------- построение индекса

def _pretty_item(item_id: str) -> str:
    name = item_id.split(":", 1)[-1].replace("/", " ").replace("_", " ")
    return name.strip().title()


def _slug_title(key: str) -> str:
    parts = key.split(".")
    if parts and parts[0] == "quests":
        parts = parts[1:]
    if parts and parts[-1] in ("title", "subtitle", "desc", "task", "chapter_title"):
        parts = parts[:-1]
    return " / ".join(p.replace("_", " ") for p in parts) or key


def _resolve(text: str, lang: dict) -> tuple[str | None, str]:
    """-> (текст или None, ключ). Обычный текст возвращается как есть."""
    text = str(text or "").strip()
    m = _KEY_RE.match(text)
    if not m:
        return (clean_text(text) or None), ""
    key = m.group(1)
    return (clean_text(lang[key]) if key in lang else None), key


def _items_of(entry: Any) -> list[tuple[str, int]]:
    """Предметы из задачи/награды: строка, словарь с id, или FTB smart_filter."""
    out: list[tuple[str, int]] = []
    item = entry.get("item") if isinstance(entry, dict) else None
    if isinstance(item, str):
        out.append((item, int(entry.get("count", 1) or 1)))
    elif isinstance(item, dict):
        count = int(item.get("Count", item.get("count", 1)) or 1)
        flt = ((item.get("tag") or {}).get("ftbfiltersystem:filter")) if isinstance(item.get("tag"), dict) else None
        if isinstance(flt, str):
            out.extend((i, count) for i in _FILTER_ITEM_RE.findall(flt))
        elif isinstance(item.get("id"), str):
            out.append((item["id"], count))
    return out


def _task_extra(task: dict) -> str:
    for k in ("dimension", "biome", "entity", "structure", "stage", "observe"):
        if isinstance(task.get(k), str):
            return "%s:%s" % (k, task[k])
    return ""


def _signature(db) -> str:
    h = hashlib.sha256()
    for r in db.execute("SELECT content_hash FROM sync_state WHERE source_path LIKE '%ftbquests/quests/chapters/%' ORDER BY 1"):
        h.update(str(r[0]).encode())
    h.update(str(db.execute("SELECT COUNT(*) FROM qx_lang").fetchone()[0]).encode())
    h.update(b"v1")
    return h.hexdigest()


def rebuild_index(db) -> dict:
    db.executescript(SCHEMA)
    lang = {r["key"]: r["text"] for r in db.execute("SELECT key,text FROM qx_lang")}
    chapters = db.execute("SELECT chapter_id,filename,title FROM quest_chapters ORDER BY rowid").fetchall()
    stats = {"quests": 0}
    with db:
        for t in ("qx_quest", "qx_item", "qx_dep"):
            db.execute("DELETE FROM %s" % t)
        for order, ch in enumerate(chapters):
            stem = ch["filename"].rsplit(".", 1)[0]
            tier_order, tier, fallback_name = CHAPTERS.get(stem, (None, None, stem))
            ch_title, _ = _resolve(ch["title"], lang)
            chapter_name = ch_title or fallback_name
            for q in db.execute("SELECT * FROM quest_definitions WHERE chapter_id=?", (ch["chapter_id"],)).fetchall():
                qid = q["quest_id"]
                items: list[tuple[str, str, int]] = []
                extras: list[str] = []
                tasks = db.execute("SELECT raw_json FROM quest_tasks WHERE quest_id=? ORDER BY rowid", (qid,)).fetchall()
                for row in tasks:
                    task = json.loads(row["raw_json"] or "{}")
                    items += [("task", i, c) for i, c in _items_of(task)]
                    if extra := _task_extra(task):
                        extras.append(extra)
                for row in db.execute("SELECT raw_json FROM quest_rewards WHERE quest_id=? ORDER BY rowid", (qid,)):
                    items += [("reward", i, c) for i, c in _items_of(json.loads(row["raw_json"] or "{}"))]
                title, key = _resolve(q["title"], lang)
                if title and key:
                    source = "lang"
                elif title:
                    source = "plain"
                elif key:
                    title, source = _slug_title(key), "key"
                else:
                    task_items = [i for r, i, _ in items if r == "task"]
                    if task_items:
                        title, source = _pretty_item(task_items[0]), "item"
                    elif extras:
                        title, source = extras[0], "item"
                    else:
                        title, source = "(без названия)", "none"
                stats[source] = stats.get(source, 0) + 1
                lines = []
                for d in json.loads(q["description_json"] or "[]"):
                    text, k = _resolve(d, lang)
                    if text:
                        lines.append(text)
                db.execute(
                    "INSERT INTO qx_quest VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (qid, ch["chapter_id"], stem, chapter_name, order, tier_order, tier, title, source,
                     " ".join(lines)[:700],
                     " ".join(sorted({i for _, i, _ in items})) + " " + " ".join(extras), len(tasks)),
                )
                db.executemany("INSERT INTO qx_item VALUES(?,?,?,?)", [(qid, r, i, c) for r, i, c in items])
                for dep in json.loads(q["dependencies_json"] or "[]"):
                    dep_id = dep if isinstance(dep, str) else (dep or {}).get("id")
                    if dep_id:
                        db.execute("INSERT INTO qx_dep VALUES(?,?)", (qid, str(dep_id)))
                stats["quests"] += 1
        db.execute("INSERT INTO schema_meta(key,value) VALUES('qx_signature',?) "
                   "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (_signature(db),))
    return stats


def ensure_index(db) -> None:
    """Дёшево проверяет, не устарел ли индекс (сменились главы или переводы), и пересобирает."""
    db.executescript(SCHEMA)
    row = db.execute("SELECT value FROM schema_meta WHERE key='qx_signature'").fetchone()
    have = db.execute("SELECT COUNT(*) FROM qx_quest").fetchone()[0]
    if not have or row is None or row["value"] != _signature(db):
        rebuild_index(db)


# ---------------------------------------------------------------- прогресс

def _scopes(db, player) -> tuple[dict | None, list[tuple[str, str]]]:
    p = resolve_player(player, db)
    if not p:
        return None, []
    scopes = [("player", p["uuid"])]
    for r in db.execute("SELECT team_id FROM team_memberships WHERE player_uuid=? AND active=1", (p["uuid"],)):
        scopes.append(("team", r["team_id"]))
    return dict(p), scopes


def _done_map(db, scopes) -> dict[str, int]:
    """quest_id -> время закрытия (мс). Личный и командный прогресс объединены."""
    done: dict[str, int] = {}
    for st, sid in scopes:
        for r in db.execute("SELECT quest_id,done_ms FROM v_quest_done WHERE scope_type=? AND scope_id=?", (st, sid)):
            done[r["quest_id"]] = max(done.get(r["quest_id"], 0), r["done_ms"] or 0)
    return done


def _iso(ms: int | None) -> str | None:
    return datetime.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M") if ms else None


def _short(r) -> dict:
    return {"quest_id": r["quest_id"], "title": r["title"], "chapter": r["chapter_name"],
            "tier": r["tier"]}


# ---------------------------------------------------------------- инструменты

def get_player_stage(player: str) -> dict:
    with connect() as db:
        ensure_index(db)
        p, scopes = _scopes(db, player)
        if not p:
            return {"found": False, "player": str(player)[:64]}
        done = _done_map(db, scopes)
        rows = db.execute("SELECT quest_id,chapter_name,chapter_order,tier_order,tier,title FROM qx_quest").fetchall()
        by_ch: dict[int, dict] = {}
        for r in rows:
            c = by_ch.setdefault(r["chapter_order"], {"chapter": r["chapter_name"], "tier": r["tier"],
                                                      "tier_order": r["tier_order"], "done": 0, "total": 0})
            c["total"] += 1
            c["done"] += r["quest_id"] in done
        chapters = sorted(by_ch.values(), key=lambda c: (c["tier_order"] is None, c["tier_order"] or 0, c["chapter"]))
        for c in chapters:
            c["percent"] = round(100 * c["done"] / c["total"]) if c["total"] else 0
        tiered = [c for c in chapters if c["tier_order"]]
        reached = [c for c in tiered if c["percent"] >= STAGE_MIN_PERCENT and c["done"] >= 3]
        stage = reached[-1] if reached else (tiered[0] if tiered else None)
        recent = sorted(((qid, ms) for qid, ms in done.items()), key=lambda x: -x[1])[:8]
        titles = {r["quest_id"]: r for r in rows}
        recent_out = [{"title": titles[q]["title"], "chapter": titles[q]["chapter_name"], "closed_at": _iso(ms)}
                      for q, ms in recent if q in titles]
        total = len(rows)
        text = "%s: этап %s, закрыто квестов %d из %d" % (
            p["last_known_name"], stage["tier"] if stage else "?", len(done), total)
        return {
            "found": True, "player": p["last_known_name"],
            "stage": stage["tier"] if stage else None,
            "stage_rule": "высший этап, где закрыто >= %d%% квестов главы" % STAGE_MIN_PERCENT,
            "quests_completed": len(done), "quests_total": total,
            "last_quest_closed_at": _iso(recent[0][1]) if recent else None,
            "by_chapter": [{k: c[k] for k in ("chapter", "tier", "done", "total", "percent")} for c in chapters],
            "recent_completed": recent_out,
            "summary": text,
            "note": "Прогресс взят из FTB Quests: личный + командный. Закрыто = квест выполнен целиком.",
        }


def get_recent_quests(player: str, limit: int = 15) -> dict:
    limit = max(1, min(int(limit), 40))
    with connect() as db:
        ensure_index(db)
        p, scopes = _scopes(db, player)
        if not p:
            return {"found": False}
        done = _done_map(db, scopes)
        out = []
        for qid, ms in sorted(done.items(), key=lambda x: -x[1])[:limit]:
            r = db.execute("SELECT * FROM qx_quest WHERE quest_id=?", (qid,)).fetchone()
            if r:
                out.append({**_short(r), "closed_at": _iso(ms)})
        return {"found": True, "player": p["last_known_name"], "completed": out}


def get_next_quests(player: str, chapter: str = "", limit: int = 10) -> dict:
    """Квесты, которые ещё не закрыты, а все их зависимости уже закрыты."""
    limit = max(1, min(int(limit), 30))
    with connect() as db:
        ensure_index(db)
        p, scopes = _scopes(db, player)
        if not p:
            return {"found": False}
        done = _done_map(db, scopes)
        stage = get_player_stage(player).get("stage")
        stage_order = next((r["tier_order"] for r in db.execute(
            "SELECT DISTINCT tier,tier_order FROM qx_quest WHERE tier=?", (stage,))), None)
        available = []
        for q in db.execute("SELECT * FROM qx_quest ORDER BY chapter_order").fetchall():
            if q["quest_id"] in done:
                continue
            deps = [r["dep_id"] for r in db.execute("SELECT dep_id FROM qx_dep WHERE quest_id=?", (q["quest_id"],))]
            if all(d in done for d in deps):
                available.append(q)
        counts: dict[str, int] = {}
        for q in available:
            counts[q["chapter_name"]] = counts.get(q["chapter_name"], 0) + 1
        needle = chapter.strip().lower()
        if needle:
            available = [q for q in available if needle in (q["chapter_name"] + " " + (q["tier"] or "") +
                                                            " " + q["chapter_file"]).lower()]

        def rank(q):
            if q["tier_order"] is None or stage_order is None:
                return (1, 0, q["chapter_order"])
            return (0, abs(q["tier_order"] - stage_order), q["chapter_order"])
        available.sort(key=rank)
        result = []
        for q in available[:limit]:
            key_items = [r["item_id"] for r in db.execute(
                "SELECT DISTINCT item_id FROM qx_item WHERE quest_id=? AND role='task' LIMIT 4", (q["quest_id"],))]
            result.append({**_short(q), "needs": key_items})
        return {"found": True, "player": p["last_known_name"], "current_stage": stage,
                "available_total": sum(counts.values()), "available_by_chapter": counts, "quests": result}


def search_quests(query: str = "", limit: int = 15, player: str = "") -> list[dict]:
    """Поиск по названию, главе, описанию И предметам (напр. 'electric blast furnace')."""
    limit = max(1, min(int(limit), 40))
    tokens = [t for t in re.split(r"[\s,]+", str(query).lower().strip()) if t][:6]
    with connect() as db:
        ensure_index(db)
        done = {}
        if player:
            p, scopes = _scopes(db, player)
            done = _done_map(db, scopes) if p else {}
        scored = []
        for q in db.execute("SELECT * FROM qx_quest ORDER BY chapter_order").fetchall():
            title = q["title"].lower()
            hay = " ".join((title, q["chapter_name"].lower(), (q["items_text"] or "").lower().replace("_", " "),
                            (q["description"] or "").lower()))
            if tokens and not all(t.replace("_", " ") in hay for t in tokens):
                continue
            score = sum(2 for t in tokens if t in title) + sum(1 for t in tokens if t in (q["items_text"] or "").lower())
            scored.append((-score, q))
        scored.sort(key=lambda x: x[0])
        out = []
        for _, q in scored[:limit]:
            row = _short(q)
            if player:
                row["done"] = q["quest_id"] in done
            out.append(row)
        return out


def get_quest_details(quest_id: str, player: str = "") -> dict:
    with connect() as db:
        ensure_index(db)
        q = db.execute("SELECT * FROM qx_quest WHERE quest_id=?", (str(quest_id).strip(),)).fetchone()
        if not q:
            return {"found": False, "quest_id": quest_id}
        done = {}
        if player:
            p, scopes = _scopes(db, player)
            done = _done_map(db, scopes) if p else {}

        def link(qid):
            r = db.execute("SELECT * FROM qx_quest WHERE quest_id=?", (qid,)).fetchone()
            if not r:
                return {"title": "(неизвестный квест)"}
            d = {"quest_id": qid, "title": r["title"], "chapter": r["chapter_name"]}
            if player:
                d["done"] = qid in done
            return d
        items = lambda role: [{"item": r["item_id"], "count": r["count"]} for r in db.execute(
            "SELECT item_id,count FROM qx_item WHERE quest_id=? AND role=?", (q["quest_id"], role))]
        out = {
            "found": True, **_short(q), "description": q["description"],
            "requires": [link(r["dep_id"]) for r in db.execute("SELECT dep_id FROM qx_dep WHERE quest_id=?", (q["quest_id"],))],
            "unlocks": [link(r["quest_id"]) for r in db.execute("SELECT quest_id FROM qx_dep WHERE dep_id=? LIMIT 12", (q["quest_id"],))],
            "task_items": items("task"), "reward_items": items("reward"),
        }
        if player:
            out["done"] = q["quest_id"] in done
        return out


def list_quest_chapters() -> list[dict]:
    with connect() as db:
        ensure_index(db)
        return [dict(r) for r in db.execute(
            "SELECT chapter_name AS chapter, COALESCE(tier,'-') AS tier, COUNT(*) AS quests "
            "FROM qx_quest GROUP BY chapter_order ORDER BY COALESCE(tier_order,99), chapter_order")]


# ---------------------------------------------------------------- описание для модели

_P = {"type": "string"}
QUEST_TOOL_SPECS = [
    {"type": "function", "function": {
        "name": "get_player_stage",
        "description": "Этап игрока в сборке (STONE/METAL/STEAM/LV/MV/HV/EV/IV), сколько квестов закрыто и прогресс по главам, последние закрытые квесты. ВЫЗЫВАЙ ПЕРВЫМ, когда нужно понять, на каком этапе игрок. Не спрашивай игрока об этапе, пока не вызвала это.",
        "parameters": {"type": "object", "properties": {"player": _P}, "required": ["player"]}}},
    {"type": "function", "function": {
        "name": "get_recent_quests",
        "description": "Последние закрытые квесты игрока с названиями и временем.",
        "parameters": {"type": "object", "properties": {"player": _P, "limit": {"type": "integer", "minimum": 1, "maximum": 40}}, "required": ["player"]}}},
    {"type": "function", "function": {
        "name": "get_next_quests",
        "description": "Что игрок может делать дальше: квесты, у которых все зависимости закрыты, а сам не закрыт. chapter (необязательно): часть названия главы или этап, например HV.",
        "parameters": {"type": "object", "properties": {"player": _P, "chapter": _P, "limit": {"type": "integer", "minimum": 1, "maximum": 30}}, "required": ["player"]}}},
    {"type": "function", "function": {
        "name": "list_quest_chapters",
        "description": "Главы FTB Quests: название, этап и число квестов.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "search_quests",
        "description": "Искать квесты по названию, главе, описанию и предметам (ищи по id предмета на английском, например 'electric blast furnace' или 'hv_polarizer'). Если передан player, у каждого квеста будет done.",
        "parameters": {"type": "object", "properties": {"query": _P, "player": _P, "limit": {"type": "integer", "minimum": 1, "maximum": 40}}, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "get_quest_details",
        "description": "Один квест по ID: описание, что нужно сделать, что открывает, награды. С player показывает, что уже закрыто.",
        "parameters": {"type": "object", "properties": {"quest_id": _P, "player": _P}, "required": ["quest_id"]}}},
]
QUEST_TOOL_NAMES = {s["function"]["name"] for s in QUEST_TOOL_SPECS}


def run_quest_tool(name: str, args: dict) -> Any:
    if name == "get_player_stage":
        return get_player_stage(args["player"])
    if name == "get_recent_quests":
        return get_recent_quests(args["player"], args.get("limit", 15))
    if name == "get_next_quests":
        return get_next_quests(args["player"], args.get("chapter", ""), args.get("limit", 10))
    if name == "list_quest_chapters":
        return list_quest_chapters()
    if name == "search_quests":
        return search_quests(args.get("query", ""), args.get("limit", 15), args.get("player", ""))
    if name == "get_quest_details":
        return get_quest_details(args["quest_id"], args.get("player", ""))
    return {"error": "unknown quest tool"}
