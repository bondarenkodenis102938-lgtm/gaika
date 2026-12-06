"""Инструменты Гайки для интернета: поиск (DuckDuckGo через ddgs) и чтение страниц.

Ограничений по сайтам нет. Чтение страниц защищено только от обращений во внутренние сети
(чтобы игрок не мог заставить бота стучаться в вашу домашнюю сеть).
"""
import ipaddress
import re
import socket
import threading
import time
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import requests

MAX_PAGE_CHARS = 12000
MAX_DOWNLOAD = 1_000_000
CACHE_TTL = 600
_CACHE = {}
_CACHE_LOCK = threading.Lock()
USER_AGENT = "Mozilla/5.0 (compatible; GaikaBot/1.0)"

TOOL_SPECS = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "Поиск в интернете без ограничений. Запросы лучше по-английски, как названия в игре "
                "(anvil, bloomery, black bronze). Чтобы искать на конкретном сайте, передай site "
                "(например wiki.terrafirmagreg.team или github.com)."
            ),
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}, "site": {"type": "string"}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "tfg_search",
            "description": (
                "Специализированный поиск по официальной документации TerraFirmaGreg Modern. "
                "Используй ПЕРВЫМ для вопросов о механиках, обработке материалов, металлургии, "
                "машинах, планетах и особенностях сборки. Запрос формулируй по-английски, "
                "как игровые названия. Ищи только в официальной Wiki и Field Guide TFG; "
                "затем открой найденную страницу через read_page."
            ),
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_page",
            "description": "Читает содержимое веб-страницы (до ~12000 символов). Используй URL из результатов поиска или известных источников; читай первоисточники и проверяй версию.",
            "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]},
        },
    },
]


def _cached(key, loader):
    now = time.time()
    with _CACHE_LOCK:
        item = _CACHE.get(key)
        if item and now - item[0] < CACHE_TTL:
            return item[1]
    value = loader()
    with _CACHE_LOCK:
        _CACHE[key] = (now, value)
        # Не даём кэшу бесконечно расти.
        if len(_CACHE) > 200:
            for old_key, old_item in list(_CACHE.items()):
                if now - old_item[0] >= CACHE_TTL:
                    _CACHE.pop(old_key, None)
    return value


def _search(query, n=5):
    try:
        from ddgs import DDGS
    except ImportError:
        from duckduckgo_search import DDGS
    return [(r.get("title", ""), r.get("href", ""), r.get("body", "")) for r in DDGS().text(query, max_results=n) or []]


def web_search(query, site=None):
    query = (query or "").strip()[:200]
    if not query:
        return "Пустой запрос."
    if site:
        query = "site:%s %s" % (site.strip(), query)
    try:
        rows = _cached(("search", query), lambda: _search(query))
    except Exception as exc:  # поиск не должен ронять бота
        return "Поиск сейчас недоступен: %s" % exc
    if not rows:
        return "Ничего не найдено. Попробуй другие слова или без site."
    return "\n".join(
        "%d. %s\n   %s\n   %s" % (i, title.strip(), url, re.sub(r"\s+", " ", snippet).strip()[:300])
        for i, (title, url, snippet) in enumerate(rows, 1)
    )


def tfg_search(query):
    """Ищет сначала в официальной Wiki и Field Guide TFG Modern."""
    query = re.sub(r"\s+", " ", (query or "")).strip()[:250]
    if not query:
        return "Пустой запрос."
    sources = [
        ("Официальная Wiki", "site:wiki.terrafirmagreg.team/modern/en_us " + query),
        ("Официальный Field Guide", "site:terrafirmagreg-team.github.io/Field-Guide-Modern/en_us " + query),
    ]
    found, seen = [], set()
    for label, search_query in sources:
        try:
            rows = _cached(("search", search_query), lambda q=search_query: _search(q, n=6))
        except Exception as exc:
            found.append("%s: поиск недоступен (%s)" % (label, exc))
            continue
        for title, url, snippet in rows:
            if url in seen:
                continue
            seen.add(url)
            found.append("%s\n%s\n%s" % (title.strip(), url, re.sub(r"\s+", " ", snippet).strip()[:500]))
    if not seen:
        return "В официальной документации TFG ничего не найдено. Попробуй другое английское название или используй общий web_search."
    return "Официальная документация TerraFirmaGreg Modern:\n\n" + "\n\n".join(found[:10])


class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "svg", "noscript", "nav", "footer"}
    BLOCK = {"p", "div", "li", "br", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "pre", "section", "article", "ul", "ol"}

    def __init__(self):
        super().__init__()
        self.parts, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def html_to_text(html):
    parser = _TextExtractor()
    parser.feed(html)
    text = re.sub(r"[ \t\r\f\v]+", " ", "".join(parser.parts))
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def is_public_host(host):
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    return bool(infos) and all(ipaddress.ip_address(info[4][0]).is_global for info in infos)


def _fetch(url):
    for _ in range(4):  # редиректы ведём вручную, проверяя каждый адрес
        parts = urlparse(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("нужна ссылка http или https")
        if not is_public_host(parts.hostname):
            raise ValueError("этот адрес недоступен")
        resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=10, stream=True, allow_redirects=False)
        if resp.status_code in (301, 302, 303, 307, 308):
            url = urljoin(url, resp.headers.get("Location", ""))
            resp.close()
            continue
        resp.raise_for_status()
        ctype = resp.headers.get("Content-Type", "")
        if "html" not in ctype and "text" not in ctype:
            raise ValueError("это не текстовая страница")
        data = resp.raw.read(MAX_DOWNLOAD, decode_content=True)
        resp.close()
        return data.decode(resp.encoding or "utf-8", "replace"), ctype
    raise ValueError("слишком много перенаправлений")


def read_page(url):
    url = (url or "").strip()
    try:
        body, ctype = _cached(("page", url), lambda: _fetch(url))
    except Exception as exc:
        return "Не удалось открыть страницу: %s" % exc
    text = html_to_text(body) if "html" in ctype else body
    if not text:
        return "Страница пустая."
    suffix = " …[обрезано]" if len(text) > MAX_PAGE_CHARS else ""
    return "Источник: %s\n%s%s" % (url, text[:MAX_PAGE_CHARS], suffix)



# ---------- локальная база мира Minecraft ----------

WORLD_TOOL_SPECS = [
    {
        "type": "function",
        "function": {
            "name": "get_player_profile",
            "description": "Получить профиль игрока по нику или UUID: история имён, команда и заметки. Для текущего собеседника профиль уже автоматически добавлен в контекст.",
            "parameters": {"type": "object", "properties": {"player": {"type": "string"}}, "required": ["player"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_quest_chapters",
            "description": "Показать главы FTB Quests и количество квестов в каждой главе. Используй для навигации по структуре сборника.",
            "parameters": {"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 50}}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_quests",
            "description": "Искать квесты по названию, описанию или названию главы. Возвращает ID, главу и исходные данные зависимостей. Для подробностей затем вызови get_quest_details.",
            "parameters": {"type": "object", "properties": {"query": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 50}}, "required": ["query"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_quest_details",
            "description": "Получить полный квест по точному ID: глава, зависимости, связанные квесты, задачи, награды и исходные данные. Используй после поиска.",
            "parameters": {"type": "object", "properties": {"quest_id": {"type": "string"}}, "required": ["quest_id"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_quest_progress",
            "description": "Получить сохранённые наблюдения прогресса игрока или команды. Значения FTB пока считаются сырыми наблюдениями: не объявляй их завершёнными заданиями без проверки семантики.",
            "parameters": {"type": "object", "properties": {"identifier": {"type": "string"}, "scope": {"type": "string", "enum": ["player", "team"]}, "limit": {"type": "integer", "minimum": 1, "maximum": 50}}, "required": ["identifier"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_player_notes",
            "description": "Прочитать активные заметки Гайки о конкретном игроке.",
            "parameters": {"type": "object", "properties": {"player": {"type": "string"}, "importance": {"type": "string", "enum": ["R", "M", "I"]}, "limit": {"type": "integer", "minimum": 1, "maximum": 50}}, "required": ["player"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_player_note",
            "description": "Сохранить полезную долговременную заметку о конкретном игроке. Сохраняй только явно подтверждённые или явно обозначенные как наблюдение сведения; не сохраняй догадки, пароли, секреты или мимолётный чат. importance: I=важно, M=средне, R=обычно. note_type FACT=подтверждённый факт, S=наблюдение Гайки.",
            "parameters": {
                "type": "object",
                "properties": {
                    "player": {"type": "string"},
                    "content": {"type": "string", "maxLength": 2000},
                    "confidence": {"type": "integer", "minimum": 1, "maximum": 100},
                    "importance": {"type": "string", "enum": ["R", "M", "I"]},
                    "note_type": {"type": "string", "enum": ["FACT", "S"]},
                    "evidence": {"type": "string", "maxLength": 1000},
                },
                "required": ["player", "content", "confidence", "importance"],
            },
        },
    },
]

# Новый читаемый слой квестов (quest_index.py) заменяет старые «сырые» инструменты.
from quest_index import QUEST_TOOL_SPECS, QUEST_TOOL_NAMES, run_quest_tool
_REPLACED = {"list_quest_chapters", "search_quests", "get_quest_details", "get_quest_progress"}
WORLD_TOOL_SPECS[:] = [s for s in WORLD_TOOL_SPECS if s["function"]["name"] not in _REPLACED] + QUEST_TOOL_SPECS

WORLD_TOOL_NAMES = {item["function"]["name"] for item in WORLD_TOOL_SPECS}
TOOL_SPECS.extend(WORLD_TOOL_SPECS)


def init_world_db():
    from world_db import init_db
    init_db()


def player_context_for_chat(player):
    """Small, read-only context for the player who sent the current message."""
    import json
    from world_db import get_player_context
    try:
        context = get_player_context(player)
        if not context.get("found"):
            return {"found": False, "player": player, "message": "Профиль этого игрока пока не найден в базе."}
        return context
    except Exception as exc:
        return {"found": False, "player": player, "database_error": type(exc).__name__}


def run_world_tool(name, args):
    if name in QUEST_TOOL_NAMES:
        return run_quest_tool(name, args)
    from world_db import (
        get_player_profile, list_quest_chapters, search_quests, get_quest_details,
        get_quest_progress, list_player_notes, save_player_note,
    )
    if name == "get_player_profile":
        return get_player_profile(args["player"])
    if name == "list_quest_chapters":
        return list_quest_chapters(args.get("limit", 30))
    if name == "search_quests":
        return search_quests(args.get("query", ""), args.get("limit", 20))
    if name == "get_quest_details":
        return get_quest_details(args["quest_id"])
    if name == "get_quest_progress":
        return get_quest_progress(args["identifier"], args.get("scope", "player"), args.get("limit", 30))
    if name == "list_player_notes":
        return list_player_notes(args["player"], args.get("importance"), limit=args.get("limit", 20))
    if name == "save_player_note":
        return save_player_note(
            args["player"], args["content"], args["confidence"], args["importance"],
            args.get("note_type", "FACT"), evidence=args.get("evidence", ""),
        )
    return {"error": "unknown world database tool"}
