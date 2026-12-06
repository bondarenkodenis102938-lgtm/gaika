"""SQLite storage and bounded query/write API for Gaika.

World facts are imported by the collector. Gaika may write only player_notes.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB_PATH = os.path.join(BASE_DIR, "data", "gaika_world.sqlite")
SCHEMA_VERSION = 1

SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS players (
    uuid TEXT PRIMARY KEY,
    last_known_name TEXT NOT NULL,
    first_seen_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL,
    source TEXT NOT NULL DEFAULT 'ftb_teams'
);
CREATE TABLE IF NOT EXISTS player_names (
    player_uuid TEXT NOT NULL REFERENCES players(uuid) ON DELETE CASCADE,
    name TEXT NOT NULL,
    first_seen_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL,
    PRIMARY KEY(player_uuid, name)
);
CREATE TABLE IF NOT EXISTS teams (
    team_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'ftb_teams',
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS team_memberships (
    team_id TEXT NOT NULL REFERENCES teams(team_id) ON DELETE CASCADE,
    player_uuid TEXT NOT NULL REFERENCES players(uuid) ON DELETE CASCADE,
    first_seen_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL,
    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
    PRIMARY KEY(team_id, player_uuid)
);
CREATE TABLE IF NOT EXISTS quest_chapters (
    chapter_id TEXT PRIMARY KEY,
    filename TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    subtitle TEXT NOT NULL DEFAULT '',
    icon TEXT NOT NULL DEFAULT '',
    raw_json TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS quest_definitions (
    quest_id TEXT PRIMARY KEY,
    chapter_id TEXT NOT NULL REFERENCES quest_chapters(chapter_id) ON DELETE CASCADE,
    title TEXT NOT NULL DEFAULT '',
    description_json TEXT NOT NULL DEFAULT '[]',
    dependencies_json TEXT NOT NULL DEFAULT '[]',
    repeatable INTEGER,
    raw_json TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS quest_tasks (
    task_id TEXT PRIMARY KEY,
    quest_id TEXT NOT NULL REFERENCES quest_definitions(quest_id) ON DELETE CASCADE,
    task_type TEXT NOT NULL DEFAULT 'unknown',
    title TEXT NOT NULL DEFAULT '',
    raw_json TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS quest_rewards (
    reward_id TEXT PRIMARY KEY,
    quest_id TEXT NOT NULL REFERENCES quest_definitions(quest_id) ON DELETE CASCADE,
    reward_type TEXT NOT NULL DEFAULT 'unknown',
    raw_json TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
-- Preserve source semantics exactly. No guessed completed=true flags.
CREATE TABLE IF NOT EXISTS progress_observations (
    scope_type TEXT NOT NULL CHECK(scope_type IN ('player','team')),
    scope_id TEXT NOT NULL,
    state_kind TEXT NOT NULL CHECK(state_kind IN ('started','completed','task_progress','claimed_rewards','other')),
    object_id TEXT NOT NULL,
    object_type TEXT NOT NULL DEFAULT 'unknown',
    value_json TEXT NOT NULL,
    source_file TEXT NOT NULL,
    observed_at INTEGER NOT NULL,
    PRIMARY KEY(scope_type, scope_id, state_kind, object_id),
    CHECK(length(scope_id) > 0),
    CHECK(length(object_id) > 0)
);
CREATE TABLE IF NOT EXISTS player_notes (
    note_id TEXT PRIMARY KEY,
    player_uuid TEXT NOT NULL REFERENCES players(uuid) ON DELETE CASCADE,
    content TEXT NOT NULL,
    confidence INTEGER NOT NULL CHECK(confidence BETWEEN 1 AND 100),
    importance TEXT NOT NULL CHECK(importance IN ('R','M','I')),
    note_type TEXT NOT NULL CHECK(note_type IN ('FACT','S')),
    source_type TEXT NOT NULL DEFAULT 'gaika',
    source_ref TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK(status IN ('ACTIVE','OUTDATED','ARCHIVED')),
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notes_player_status ON player_notes(player_uuid, status, importance);
CREATE TABLE IF NOT EXISTS player_note_revisions (
    revision_id INTEGER PRIMARY KEY AUTOINCREMENT,
    note_id TEXT NOT NULL REFERENCES player_notes(note_id) ON DELETE CASCADE,
    old_content TEXT NOT NULL,
    old_confidence INTEGER NOT NULL,
    old_importance TEXT NOT NULL,
    old_note_type TEXT NOT NULL,
    changed_at INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS sync_state (
    source_key TEXT PRIMARY KEY,
    source_path TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    mtime INTEGER NOT NULL,
    synced_at INTEGER NOT NULL,
    parser_version TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sync_runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at INTEGER NOT NULL,
    finished_at INTEGER,
    status TEXT NOT NULL,
    online_players INTEGER NOT NULL DEFAULT 0,
    files_changed INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    summary_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS sync_errors (
    error_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER REFERENCES sync_runs(run_id) ON DELETE SET NULL,
    source_path TEXT NOT NULL,
    error_type TEXT NOT NULL,
    occurred_at INTEGER NOT NULL
);
"""

@contextmanager
def connect(db_path: str | None = None):
    path = db_path or os.getenv("GAIKA_DB_PATH", DEFAULT_DB_PATH)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: str | None = None):
    with connect(db_path) as db:
        db.executescript(SCHEMA)
        db.execute(
            "INSERT INTO schema_meta(key,value) VALUES('schema_version',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(SCHEMA_VERSION),),
        )


def upsert_player(player_uuid, name, source="ftb_teams", db_path=None, seen_at=None):
    now = int(seen_at or time.time())
    player_uuid = str(player_uuid).lower()
    name = str(name or "Unknown")[:64]
    with connect(db_path) as db:
        db.execute(
            """INSERT INTO players(uuid,last_known_name,first_seen_at,last_seen_at,source)
               VALUES(?,?,?,?,?) ON CONFLICT(uuid) DO UPDATE SET
               last_known_name=excluded.last_known_name,last_seen_at=excluded.last_seen_at,source=excluded.source""",
            (player_uuid, name, now, now, source),
        )
        db.execute(
            """INSERT INTO player_names(player_uuid,name,first_seen_at,last_seen_at) VALUES(?,?,?,?)
               ON CONFLICT(player_uuid,name) DO UPDATE SET last_seen_at=excluded.last_seen_at""",
            (player_uuid, name, now, now),
        )


def resolve_player(identifier, db):
    identifier = str(identifier or "").strip()
    if not identifier:
        return None
    row = db.execute("SELECT * FROM players WHERE lower(uuid)=lower(?)", (identifier,)).fetchone()
    if row:
        return row
    return db.execute(
        """SELECT p.* FROM players p LEFT JOIN player_names n ON n.player_uuid=p.uuid
           WHERE lower(p.last_known_name)=lower(?) OR lower(n.name)=lower(?)
           ORDER BY p.last_seen_at DESC LIMIT 1""",
        (identifier, identifier),
    ).fetchone()


def get_player_profile(identifier, db_path=None):
    with connect(db_path) as db:
        player = resolve_player(identifier, db)
        if not player:
            return {"found": False, "query": str(identifier)[:64]}
        names = [r["name"] for r in db.execute(
            "SELECT name FROM player_names WHERE player_uuid=? ORDER BY last_seen_at DESC LIMIT 20",
            (player["uuid"],),
        )]
        teams = [dict(r) for r in db.execute(
            """SELECT t.team_id,t.display_name,m.active,m.first_seen_at,m.last_seen_at
               FROM team_memberships m JOIN teams t ON t.team_id=m.team_id
               WHERE m.player_uuid=? ORDER BY m.active DESC,m.last_seen_at DESC""",
            (player["uuid"],),
        )]
        notes = [dict(r) for r in db.execute(
            """SELECT content,confidence,importance,note_type,evidence,status,updated_at
               FROM player_notes WHERE player_uuid=? AND status='ACTIVE'
               ORDER BY CASE importance WHEN 'I' THEN 0 WHEN 'M' THEN 1 ELSE 2 END,
                        updated_at DESC LIMIT 12""",
            (player["uuid"],),
        )]
        return {
            "found": True, "player_id": player["uuid"], "name": player["last_known_name"],
            "first_seen_at": player["first_seen_at"], "last_seen_at": player["last_seen_at"],
            "name_history": names, "teams": teams, "important_notes": notes,
        }


def get_player_context(identifier, db_path=None):
    profile = get_player_profile(identifier, db_path)
    if not profile.get("found"):
        return profile
    with connect(db_path) as db:
        player_id = profile["player_id"]
        personal = db.execute(
            "SELECT COUNT(*) FROM progress_observations WHERE scope_type='player' AND scope_id=? AND state_kind='completed'",
            (player_id,),
        ).fetchone()[0]
        team_ids = [t["team_id"] for t in profile["teams"] if t["active"]]
        team_completed = 0
        for team_id in team_ids:
            team_completed += db.execute(
                "SELECT COUNT(*) FROM progress_observations WHERE scope_type='team' AND scope_id=? AND state_kind='completed'",
                (team_id,),
            ).fetchone()[0]
        try:
            from quest_index import get_player_stage
            stage = get_player_stage(profile["name"])
            profile["quest_progress"] = {
                "stage": stage.get("stage"),
                "quests_completed": stage.get("quests_completed"),
                "quests_total": stage.get("quests_total"),
                "last_quest_closed_at": stage.get("last_quest_closed_at"),
                "chapters_started": ["%s %s/%s" % (x["chapter"], x["done"], x["total"])
                                     for x in stage.get("by_chapter", []) if x["done"]],
                "recent_completed": [x["title"] for x in stage.get("recent_completed", [])[:5]],
                "note": "Это реальный прогресс из FTB Quests (личный + командный). Для деталей вызови get_player_stage / get_next_quests.",
            }
        except Exception as exc:
            profile["quest_progress"] = {"error": type(exc).__name__}
        profile["notes"] = [
            note for note in profile.pop("important_notes")
            if note["importance"] in ("I", "M")
        ]
        return profile


def save_player_note(identifier, content, confidence, importance, note_type="FACT",
                     source_type="gaika", source_ref="", evidence="", db_path=None):
    content = str(content or "").strip()
    if not content or len(content) > 2000:
        raise ValueError("note content must contain 1..2000 characters")
    confidence = int(confidence)
    if not 1 <= confidence <= 100:
        raise ValueError("confidence must be between 1 and 100")
    if importance not in ("R", "M", "I"):
        raise ValueError("importance must be R, M or I")
    if note_type not in ("FACT", "S"):
        raise ValueError("note_type must be FACT or S")
    now, note_id = int(time.time()), str(uuid.uuid4())
    with connect(db_path) as db:
        player = resolve_player(identifier, db)
        if not player:
            raise ValueError("player not found; profile must be synced before saving a note")
        db.execute(
            """INSERT INTO player_notes(note_id,player_uuid,content,confidence,importance,note_type,
               source_type,source_ref,evidence,status,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,'ACTIVE',?,?)""",
            (note_id, player["uuid"], content, confidence, importance, note_type,
             str(source_type)[:40], str(source_ref)[:200], str(evidence)[:1000], now, now),
        )
    return {"saved": True, "note_id": note_id, "player": player["last_known_name"],
            "label": f"({confidence}%, {importance}" + (", S)" if note_type == "S" else ")")}


def list_player_notes(identifier, importance=None, note_type=None, limit=20, db_path=None):
    limit = max(1, min(int(limit), 50))
    if importance not in (None, "R", "M", "I"):
        raise ValueError("importance must be R, M, I or omitted")
    if note_type not in (None, "FACT", "S"):
        raise ValueError("note_type must be FACT, S or omitted")
    with connect(db_path) as db:
        player = resolve_player(identifier, db)
        if not player:
            return {"found": False, "notes": []}
        sql = "SELECT * FROM player_notes WHERE player_uuid=? AND status='ACTIVE'"
        params = [player["uuid"]]
        if importance:
            sql += " AND importance=?"; params.append(importance)
        if note_type:
            sql += " AND note_type=?"; params.append(note_type)
        sql += " ORDER BY CASE importance WHEN 'I' THEN 0 WHEN 'M' THEN 1 ELSE 2 END,updated_at DESC LIMIT ?"
        params.append(limit)
        rows = [dict(r) for r in db.execute(sql, params)]
        return {"found": True, "player": player["last_known_name"], "notes": rows}


def revise_player_note(note_id, content=None, confidence=None, importance=None,
                       note_type=None, evidence=None, reason="updated", db_path=None):
    now = int(time.time())
    with connect(db_path) as db:
        row = db.execute("SELECT * FROM player_notes WHERE note_id=? AND status='ACTIVE'", (str(note_id),)).fetchone()
        if not row:
            raise ValueError("active note not found")
        new_content = str(content).strip() if content is not None else row["content"]
        new_conf = int(confidence) if confidence is not None else row["confidence"]
        new_importance = importance if importance is not None else row["importance"]
        new_type = note_type if note_type is not None else row["note_type"]
        if not new_content or len(new_content) > 2000 or not 1 <= new_conf <= 100:
            raise ValueError("invalid content or confidence")
        if new_importance not in ("R", "M", "I") or new_type not in ("FACT", "S"):
            raise ValueError("invalid importance or note type")
        db.execute(
            """INSERT INTO player_note_revisions(note_id,old_content,old_confidence,old_importance,
               old_note_type,changed_at,reason) VALUES(?,?,?,?,?,?,?)""",
            (note_id,row["content"],row["confidence"],row["importance"],row["note_type"],now,str(reason)[:300]),
        )
        db.execute(
            """UPDATE player_notes SET content=?,confidence=?,importance=?,note_type=?,
               evidence=?,updated_at=? WHERE note_id=?""",
            (new_content,new_conf,new_importance,new_type,
             str(evidence)[:1000] if evidence is not None else row["evidence"],now,note_id),
        )
    return {"updated": True, "note_id": str(note_id)}


def archive_player_note(note_id, reason="archived", db_path=None):
    with connect(db_path) as db:
        cur = db.execute(
            "UPDATE player_notes SET status='ARCHIVED',updated_at=? WHERE note_id=? AND status='ACTIVE'",
            (int(time.time()), str(note_id)),
        )
        return {"archived": cur.rowcount == 1, "note_id": str(note_id), "reason": str(reason)[:200]}


def search_quests(query="", limit=20, db_path=None):
    limit = max(1, min(int(limit), 50))
    query = str(query or "").strip()[:100]
    with connect(db_path) as db:
        if query:
            pattern = "%" + query + "%"
            rows = db.execute(
                """SELECT q.quest_id,q.title,q.chapter_id,c.title AS chapter_title,q.dependencies_json
                   FROM quest_definitions q JOIN quest_chapters c ON c.chapter_id=q.chapter_id
                   WHERE q.title LIKE ? OR q.description_json LIKE ? OR c.title LIKE ? LIMIT ?""",
                (pattern,pattern,pattern,limit),
            )
        else:
            rows = db.execute(
                """SELECT q.quest_id,q.title,q.chapter_id,c.title AS chapter_title,q.dependencies_json
                   FROM quest_definitions q JOIN quest_chapters c ON c.chapter_id=q.chapter_id LIMIT ?""",
                (limit,),
            )
        return [dict(r) for r in rows]


def get_quest_progress(identifier, scope="player", limit=30, db_path=None):
    limit = max(1, min(int(limit), 50))
    if scope not in ("player", "team"):
        raise ValueError("scope must be player or team")
    with connect(db_path) as db:
        if scope == "player":
            player = resolve_player(identifier, db)
            if not player:
                return {"found": False, "observations": []}
            scope_id = player["uuid"]
        else:
            team = db.execute("SELECT team_id FROM teams WHERE lower(team_id)=lower(?) OR lower(display_name)=lower(?) LIMIT 1",
                              (str(identifier),str(identifier))).fetchone()
            if not team:
                return {"found": False, "observations": []}
            scope_id = team["team_id"]
        rows = [dict(r) for r in db.execute(
            """SELECT p.state_kind,p.object_type,q.title AS quest_title,t.title AS task_title,
                      p.value_json,p.observed_at
               FROM progress_observations p
               LEFT JOIN quest_definitions q ON p.object_type='quest' AND q.quest_id=p.object_id
               LEFT JOIN quest_tasks t ON p.object_type='task' AND t.task_id=p.object_id
               WHERE p.scope_type=? AND p.scope_id=? ORDER BY p.observed_at DESC LIMIT ?""",
            (scope,scope_id,limit),
        )]
        return {"found": True, "scope": scope, "observations": rows,
                "warning": "FTB progress values are preserved as raw observations; semantics are not yet verified."}



def get_quest_details(quest_id, db_path=None):
    """Return one quest with its chapter, raw dependency data, tasks and rewards."""
    quest_id = str(quest_id or "").strip()[:128]
    if not quest_id:
        return {"found": False, "reason": "empty quest_id"}
    with connect(db_path) as db:
        row = db.execute(
            """SELECT q.*,c.title AS chapter_title,c.subtitle AS chapter_subtitle
               FROM quest_definitions q JOIN quest_chapters c ON c.chapter_id=q.chapter_id
               WHERE q.quest_id=?""", (quest_id,)
        ).fetchone()
        if not row:
            return {"found": False, "quest_id": quest_id}
        quest = dict(row)
        try:
            dependencies = json.loads(quest.get("dependencies_json") or "[]")
        except (TypeError, ValueError):
            dependencies = quest.get("dependencies_json")
        try:
            raw = json.loads(quest.get("raw_json") or "{}")
        except (TypeError, ValueError):
            raw = {}
        tasks = []
        for item in db.execute(
            "SELECT task_id,task_type,title,raw_json FROM quest_tasks WHERE quest_id=? ORDER BY rowid",
            (quest_id,),
        ):
            task = dict(item)
            try:
                task["details"] = json.loads(task.pop("raw_json") or "{}")
            except (TypeError, ValueError):
                task["details"] = task.pop("raw_json", "")
            tasks.append(task)
        rewards = []
        for item in db.execute(
            "SELECT reward_id,reward_type,raw_json FROM quest_rewards WHERE quest_id=? ORDER BY rowid",
            (quest_id,),
        ):
            reward = dict(item)
            try:
                reward["details"] = json.loads(reward.pop("raw_json") or "{}")
            except (TypeError, ValueError):
                reward["details"] = reward.pop("raw_json", "")
            rewards.append(reward)
        dependency_ids = []
        if isinstance(dependencies, list):
            for dependency in dependencies:
                if isinstance(dependency, str):
                    dependency_ids.append(dependency)
                elif isinstance(dependency, dict):
                    value = dependency.get("id") or dependency.get("quest_id")
                    if value is not None:
                        dependency_ids.append(str(value))
        dependency_titles = []
        for dep_id in dependency_ids[:100]:
            dep = db.execute(
                """SELECT q.quest_id,q.title,c.title AS chapter_title
                   FROM quest_definitions q JOIN quest_chapters c ON c.chapter_id=q.chapter_id
                   WHERE q.quest_id=?""", (dep_id,)
            ).fetchone()
            dependency_titles.append(dict(dep) if dep else {"quest_id": dep_id, "found": False})
        return {
            "found": True,
            "quest_id": quest_id,
            "title": quest.get("title"),
            "chapter_id": quest.get("chapter_id"),
            "chapter_title": quest.get("chapter_title"),
            "chapter_subtitle": quest.get("chapter_subtitle"),
            "description_json": quest.get("description_json"),
            "dependencies": dependencies,
            "resolved_dependencies": dependency_titles,
            "repeatable": quest.get("repeatable"),
            "tasks": tasks,
            "rewards": rewards,
            "raw": raw,
        }


def list_quest_chapters(limit=30, db_path=None):
    limit = max(1, min(int(limit), 50))
    with connect(db_path) as db:
        return [dict(r) for r in db.execute(
            """SELECT c.chapter_id,c.title,c.subtitle,c.filename,COUNT(q.quest_id) AS quest_count
               FROM quest_chapters c LEFT JOIN quest_definitions q ON q.chapter_id=c.chapter_id
               GROUP BY c.chapter_id ORDER BY c.rowid LIMIT ?""", (limit,)
        )]
