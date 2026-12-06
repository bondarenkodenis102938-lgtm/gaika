#!/usr/bin/env python3
"""Five-minute, read-only SFTP collector. Syncs only while RCON reports online players."""
from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import stat
import time
from pathlib import Path

import paramiko
from dotenv import load_dotenv

from world_db import connect, init_db
from quest_index import sync_lang, ensure_index
from scripts.ftb_snbt import parse_snbt

PARSER_VERSION = "ftb-snbt-1"
MAX_FILE_BYTES = 100_000
MAX_FILES = 250
UUID_RE = re.compile(r"(?i)^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
ONLINE_RE = re.compile(r"There are\s+(\d+)\s+of\s+a\s+max\s+of\s+\d+\s+players online", re.I)


def valid_uuid(value):
    return str(value).lower() if isinstance(value, str) and UUID_RE.fullmatch(value) else None


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def remote_files(sftp, root, relative, suffix=".snbt"):
    folder = posixpath.join(root, relative)
    try:
        entries = sftp.listdir_attr(folder)
    except IOError:
        return []
    found = []
    for entry in entries:
        if not entry.filename.lower().endswith(suffix):
            continue
        if entry.st_mode is not None and not stat.S_ISREG(entry.st_mode):
            continue
        if (entry.st_size or 0) > MAX_FILE_BYTES:
            print("SKIP oversized:", relative, entry.filename)
            continue
        found.append((posixpath.join(folder, entry.filename), entry))
    return sorted(found)[:MAX_FILES]


def read_remote(sftp, path):
    with sftp.open(path, "rb") as remote:
        raw = remote.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise ValueError("file exceeds configured size limit")
    return raw.decode("utf-8", "replace")


def read_parsed(sftp, path):
    raw = read_remote(sftp, path)
    value = parse_snbt(raw)
    if not isinstance(value, dict):
        raise ValueError("SNBT root must be a compound")
    return value, hashlib.sha256(raw.encode("utf-8")).hexdigest(), len(raw)


def source_changed(db, path, digest):
    row = db.execute("SELECT content_hash,parser_version FROM sync_state WHERE source_key=?", (path,)).fetchone()
    return row is None or row["content_hash"] != digest or row["parser_version"] != PARSER_VERSION


def record_source(db, path, digest, size, mtime):
    db.execute(
        """INSERT INTO sync_state(source_key,source_path,content_hash,size_bytes,mtime,synced_at,parser_version)
           VALUES(?,?,?,?,?,?,?) ON CONFLICT(source_key) DO UPDATE SET
           content_hash=excluded.content_hash,size_bytes=excluded.size_bytes,mtime=excluded.mtime,
           synced_at=excluded.synced_at,parser_version=excluded.parser_version""",
        (path,path,digest,size,int(mtime or 0),int(time.time()),PARSER_VERSION),
    )


def sync_players(sftp, root, db, online_names=()):
    paths = remote_files(sftp, root, "world/ftbteams/player")
    now = int(time.time())
    for path, attr in paths:
        data, digest, size = read_parsed(sftp, path)
        player_id = valid_uuid(data.get("id")) or valid_uuid(posixpath.basename(path)[:-5])
        if not player_id:
            continue
        name = str(data.get("player_name") or "Unknown")[:64]
        db.execute(
            """INSERT INTO players(uuid,last_known_name,first_seen_at,last_seen_at,source)
               VALUES(?,?,?,?,?) ON CONFLICT(uuid) DO UPDATE SET
               last_known_name=excluded.last_known_name,source=excluded.source""",
            (player_id,name,now,0,"ftb_teams"),
        )
        db.execute(
            """INSERT INTO player_names(player_uuid,name,first_seen_at,last_seen_at) VALUES(?,?,?,?)
               ON CONFLICT(player_uuid,name) DO UPDATE SET last_seen_at=excluded.last_seen_at""",
            (player_id,name,now,now),
        )
        if name.lower() in {str(n).lower() for n in online_names}:
            db.execute("UPDATE players SET last_seen_at=? WHERE uuid=?", (now,player_id))
        record_source(db,path,digest,size,attr.st_mtime)
    return len(paths)


def sync_teams(sftp, root, db):
    paths = remote_files(sftp, root, "world/ftbteams/party")
    now = int(time.time())
    for path, attr in paths:
        data, digest, size = read_parsed(sftp, path)
        team_id = valid_uuid(data.get("id")) or valid_uuid(posixpath.basename(path)[:-5])
        if not team_id:
            continue
        display = str(data.get("name") or data.get("team_name") or "FTB Team")[:80]
        db.execute(
            """INSERT INTO teams(team_id,display_name,source,updated_at) VALUES(?,?,?,?)
               ON CONFLICT(team_id) DO UPDATE SET display_name=excluded.display_name,updated_at=excluded.updated_at""",
            (team_id,display,"ftb_teams",now),
        )
        db.execute("UPDATE team_memberships SET active=0 WHERE team_id=?", (team_id,))
        ranks = data.get("ranks") if isinstance(data.get("ranks"),dict) else {}
        members = {valid_uuid(k) for k in ranks}
        owner = valid_uuid(data.get("owner"))
        if owner:
            members.add(owner)
        members.discard(None)
        # Memberships are only added/updated when corroborated by a known player row.
        for member in members:
            exists = db.execute("SELECT 1 FROM players WHERE uuid=?", (member,)).fetchone()
            if exists:
                db.execute(
                    """INSERT INTO team_memberships(team_id,player_uuid,first_seen_at,last_seen_at,active)
                       VALUES(?,?,?,?,1) ON CONFLICT(team_id,player_uuid) DO UPDATE SET
                       last_seen_at=excluded.last_seen_at,active=1""",
                    (team_id,member,now,now),
                )
        record_source(db,path,digest,size,attr.st_mtime)
    return len(paths)


def sync_chapters(sftp, root, db):
    paths = remote_files(sftp, root, "config/ftbquests/quests/chapters")
    changed = 0
    now = int(time.time())
    for path, attr in paths:
        chapter, digest, size = read_parsed(sftp,path)
        if not source_changed(db,path,digest):
            continue
        chapter_id = str(chapter.get("id") or posixpath.basename(path))
        chapter_title = str(chapter.get("title") or chapter.get("subtitle") or "")
        with db:
            db.execute(
                """INSERT INTO quest_chapters(chapter_id,filename,title,subtitle,icon,raw_json,source_hash,updated_at)
                   VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(chapter_id) DO UPDATE SET
                   filename=excluded.filename,title=excluded.title,subtitle=excluded.subtitle,icon=excluded.icon,
                   raw_json=excluded.raw_json,source_hash=excluded.source_hash,updated_at=excluded.updated_at""",
                (chapter_id,posixpath.basename(path),chapter_title,str(chapter.get("subtitle") or ""),
                 str(chapter.get("icon") or ""),encode(chapter),digest,now),
            )
            # Replace only this chapter's child definitions atomically.
            db.execute("DELETE FROM quest_definitions WHERE chapter_id=?", (chapter_id,))
            for quest in chapter.get("quests",[]) if isinstance(chapter.get("quests"),list) else []:
                if not isinstance(quest,dict) or not isinstance(quest.get("id"),str):
                    continue
                qid = quest["id"]
                db.execute(
                    """INSERT INTO quest_definitions(quest_id,chapter_id,title,description_json,dependencies_json,
                       repeatable,raw_json,source_hash,updated_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                    (qid,chapter_id,str(quest.get("title") or ""),encode(quest.get("description",[])),
                     encode(quest.get("dependencies",[])),
                     int(bool(quest.get("can_repeat"))) if "can_repeat" in quest else (
                         int(bool(quest.get("repeatable"))) if "repeatable" in quest else None),
                     encode(quest),digest,now),
                )
                for task in quest.get("tasks",[]) if isinstance(quest.get("tasks"),list) else []:
                    if isinstance(task,dict) and isinstance(task.get("id"),str):
                        db.execute(
                            "INSERT INTO quest_tasks(task_id,quest_id,task_type,title,raw_json,updated_at) VALUES(?,?,?,?,?,?)",
                            (task["id"],qid,str(task.get("type") or "unknown"),
                             str(task.get("title") or ""),encode(task),now),
                        )
                for reward in quest.get("rewards",[]) if isinstance(quest.get("rewards"),list) else []:
                    if isinstance(reward,dict) and isinstance(reward.get("id"),str):
                        db.execute(
                            "INSERT INTO quest_rewards(reward_id,quest_id,reward_type,raw_json,updated_at) VALUES(?,?,?,?,?)",
                            (reward["id"],qid,str(reward.get("type") or "unknown"),encode(reward),now),
                        )
            record_source(db,path,digest,size,attr.st_mtime)
        changed += 1
    return changed


def sync_progress(sftp, root, db):
    paths = remote_files(sftp, root, "world/ftbquests")
    player_ids = {r[0] for r in db.execute("SELECT uuid FROM players")}
    team_ids = {r[0] for r in db.execute("SELECT team_id FROM teams")}
    quest_ids = {r[0] for r in db.execute("SELECT quest_id FROM quest_definitions")}
    task_ids = {r[0] for r in db.execute("SELECT task_id FROM quest_tasks")}
    now = int(time.time())
    imported = 0
    for path, attr in paths:
        progress,digest,size = read_parsed(sftp,path)
        scope_id = valid_uuid(posixpath.basename(path)[:-5])
        if scope_id in player_ids:
            scope = "player"
        elif scope_id in team_ids:
            scope = "team"
        else:
            continue
        with db:
            db.execute("DELETE FROM progress_observations WHERE scope_type=? AND scope_id=? AND source_file=?",
                       (scope,scope_id,path))
            for state_kind in ("started","completed","task_progress","claimed_rewards"):
                values = progress.get(state_kind)
                if not isinstance(values,dict):
                    continue
                for object_id,value in values.items():
                    object_id = str(object_id)
                    if state_kind == "claimed_rewards":
                        object_type = "unknown_claim_key"
                    elif object_id in quest_ids:
                        object_type = "quest"
                    elif object_id in task_ids:
                        object_type = "task"
                    else:
                        object_type = "unknown"
                    db.execute(
                        """INSERT INTO progress_observations(scope_type,scope_id,state_kind,object_id,
                           object_type,value_json,source_file,observed_at) VALUES(?,?,?,?,?,?,?,?)""",
                        (scope,scope_id,state_kind,object_id,object_type,encode(value),path,now),
                    )
            record_source(db,path,digest,size,attr.st_mtime)
        imported += 1
    return imported


def run_sync(online_names=(), online_player_count=0):
    host,user,password = os.getenv("SFTP_HOST"),os.getenv("SFTP_USER"),os.getenv("SFTP_PASSWORD")
    if not all((host,user,password)):
        raise RuntimeError("Missing SFTP_HOST / SFTP_USER / SFTP_PASSWORD in .env")
    port = int(os.getenv("SFTP_PORT","2022"))
    root = os.getenv("SFTP_ROOT",".").rstrip("/") or "."
    transport = paramiko.Transport((host,port))
    try:
        transport.connect(username=user,password=password)
        sftp = paramiko.SFTPClient.from_transport(transport)
        with connect() as db:
            run_id = db.execute(
                "INSERT INTO sync_runs(started_at,status) VALUES(?,?)",
                (int(time.time()),"running"),
            ).lastrowid
            try:
                player_count = sync_players(sftp,root,db,online_names)
                team_count = sync_teams(sftp,root,db)
                chapter_count = sync_chapters(sftp,root,db)
                progress_count = sync_progress(sftp,root,db)
                lang_count = sync_lang(sftp,root,db)
                ensure_index(db)
                summary = {"player_files":player_count,"team_files":team_count,
                           "chapter_files_changed":chapter_count,"progress_files":progress_count,"lang_keys":lang_count}
                db.execute(
                    "UPDATE sync_runs SET finished_at=?,status='success',files_changed=?,summary_json=? WHERE run_id=?",
                    (int(time.time()),chapter_count,encode(summary),run_id),
                )
                print("SYNC OK",encode(summary),flush=True)
            except Exception as exc:
                db.execute(
                    "UPDATE sync_runs SET finished_at=?,status='partial_error',error_count=1 WHERE run_id=?",
                    (int(time.time()),run_id),
                )
                db.execute(
                    "INSERT INTO sync_errors(run_id,source_path,error_type,occurred_at) VALUES(?,?,?,?)",
                    (run_id,"<collector>",type(exc).__name__,int(time.time())),
                )
                raise
        sftp.close()
    finally:
        transport.close()


def online_count():
    from rcon_test import rcon
    host = os.getenv("RCON_HOST")
    port = os.getenv("RCON_PORT")
    password = os.getenv("RCON_PASSWORD")
    if not all((host,port,password)):
        raise RuntimeError("Missing RCON_HOST / RCON_PORT / RCON_PASSWORD in .env")
    (answer,) = rcon(host,int(port),password,["list"])
    match = ONLINE_RE.search(answer or "")
    if not match:
        raise ValueError("Unrecognized RCON list response; no sync is triggered")
    names = []
    if ':' in (answer or ''):
        names = [name.strip() for name in answer.split(':',1)[1].split(',') if name.strip()]
    return int(match.group(1)), answer, names


def main():
    load_dotenv()
    init_db()
    interval = max(60,int(os.getenv("DB_SYNC_INTERVAL_SECONDS","300")))
    print("Gaika collector started; interval=%ss; read-only SFTP" % interval,flush=True)
    while True:
        try:
            count, detail, online_names = online_count()
            if count > 0:
                print("Online players:",count,"— syncing",flush=True)
                run_sync(online_names, count)
            else:
                print("No players online — sync skipped; database preserved",flush=True)
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            print("Collector cycle failed:",type(exc).__name__,str(exc)[:240],flush=True)
        time.sleep(interval)


if __name__ == "__main__":
    main()
