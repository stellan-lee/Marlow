"""Read-only common knowledge for callers already admitted by the gateway."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime
from pathlib import Path
import re
import json
import time
import sqlite3

from agent import personal_memory as pm
from agent.history_privacy import sanitize_context

_STOP = {'the', 'and', 'what', 'that', 'this', 'with', 'have', 'please', '现在', '什么', '怎么', '知道', '我想', '想知', '道现', '在的', '的进', '进展', '情况', '一下', '帮我'}


def _terms(query):
    return pm._terms(query[:1000]) - _STOP


def _score(query, text):
    terms = _terms(query)
    folded = text.casefold()
    return sum(len(term) for term in terms if term in folded)


def _clean(text, suppressed=()):
    if not isinstance(text, str):
        return ''
    text = sanitize_context(text).strip()
    # A recalled answer may contain copied blocks or tool diagnostics. Preserve
    # only ordinary visible conversation and current, independently sourced facts.
    if not text or not pm._safe(text):
        return ''
    if any(pm._fingerprint(part) in suppressed for part in [text, *re.split(r'[。！？：；!?;:\n]', text)] if part.strip()):
        return ''
    return text


def _notes(home):
    return pm._read(pm._path(home))


def _window(query, text, cap=2400):
    if len(text) <= cap:
        return text
    starts = range(0, len(text), cap // 2)
    start = max(starts, key=lambda p: _score(query, text[p:p + cap]))
    return ('…' if start else '') + text[start:start + cap]


def search_history(home: Path, query: str, limit=8) -> list[dict]:
    """Search original visible messages across sessions without exposing tool state."""
    home = Path(home).absolute()
    path = home / 'state.db'
    if path.is_symlink() or not path.is_file() or not isinstance(query, str):
        return []
    try:
        notes = _notes(home)
        excluded, suppressed = set(notes['excluded']), set(notes['suppressed'])
        terms = sorted(_terms(query), key=lambda t: (-len(t), t))[:32]
        if not terms:
            return []
        # SQL preselection avoids loading unrelated chats. Rank the complete
        # candidate set in Python so Chinese substrings work without FTS tokenization.
        where = ' OR '.join('instr(lower(m.content),?)>0' for _ in terms)
        sql = f'''SELECT m.session_id,m.role,m.content,m.timestamp,s.source
                  FROM messages m JOIN sessions s ON s.id=m.session_id
                  WHERE s.source IN ('telegram','feishu','teams','cli','sdk')
                    AND (m.active=1 OR (m.compacted=1 AND m.role='user')) AND m.observed=0
                    AND (m.compacted=0 OR m.role='user')
                    AND m.role IN ('user','assistant') AND m.tool_calls IS NULL
                    AND m.tool_name IS NULL AND length(m.content)>0
                    AND ({where}) ORDER BY m.timestamp DESC'''
        rows = []
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            db.execute('PRAGMA query_only=ON')
            for sid, role, content, stamp, source in db.execute(sql, terms):
                if sid in excluded:
                    continue
                text = _clean(content, suppressed)
                score = _score(query, text)
                if not text or not score:
                    continue
                # Statements carry more evidence than questions asking for an update.
                question = role == 'user' and bool(re.search(r'[?？]|(?:我想知道|请问|怎么样|什么进展|有什么更新)', text))
                substantive = 1.15 if role == 'assistant' else 0.5 if question else 1
                title = f'{source} {datetime.fromtimestamp(stamp).astimezone():%Y-%m-%d %H:%M %z} ' + ('用户原话' if role == 'user' else '助手历史回答（可能过时）')
                rows.append((score * substantive, stamp, {'title': title, 'text': _window(query, text)}))
        rows.sort(key=lambda r: (r[0], r[1]), reverse=True)
        result, seen = [], set()
        for _, _, record in rows:
            if record['text'] not in seen:
                seen.add(record['text'])
                result.append(record)
                if len(result) >= max(1, min(int(limit), 20)):
                    break
        return result
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        return []


def confirmed_rules(home):
    """Read active native Twin judgments without initializing an engine."""
    from agent.personal_twin import _config
    from marlow_twin import memory_backend
    cfg = _config(home)
    path = cfg.database
    if not path.is_file() or path.is_symlink():
        return []
    result = []
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        scope = db.execute('SELECT project,format FROM twin_scope WHERE singleton=1').fetchone()
        if not scope or tuple(scope) != (cfg.project, 1):
            return []
        # Linked external judgments need their own ledger validation. Fail closed
        # here rather than publishing an unverified or withdrawn linked card.
        linked = {r[0] for r in db.execute('SELECT family FROM twin_links')}
        for row in memory_backend.revisions(db, cfg.project, int(time.time())):
            rule = json.loads(row['rule'])
            if (row['family'] in linked or row['managed_project'] != cfg.project
                    or rule.get('project') != cfg.project or rule.get('kind') != 'procedure'
                    or rule.get('task') != 'marlow.twin.render'):
                continue
            when, unless = json.loads(rule['origin'])
            text = json.dumps(dict(when=when, unless=unless, text=rule['instruction'], why=rule['why']), ensure_ascii=False)
            result.append({'title': '已确认判断规则（含条件与例外）', 'text': text})
    return result


def teams_records(home, query):
    if not (Path(home) / "teams" / "connector.json").is_file():
        return []
    try:
        from agent.teams_history import search
        return search(home, query)
    except Exception:
        # An unavailable source must not prevent other knowledge lookups.
        return []


def evidence(home: Path, query: str) -> list[dict]:
    """Retrieve current common facts first, then attributed historical dialogue."""
    from agent import personal_docs, personal_okr
    from marlow_cli.config import read_raw_config

    home = Path(home).absolute()
    if not isinstance(query, str) or not query.strip():
        return []
    try:
        notes = _notes(home)
    except Exception:
        # An invalid withdrawal registry must never reactivate historical text.
        return []
    suppressed = set(notes['suppressed'])
    try:
        prefs = pm.settings(read_raw_config())
    except Exception:
        prefs = {}
    lark = prefs.get('lark_profile', '')
    records = teams_records(home, query)
    try:
        context, _ = personal_docs.docs_snapshot(home, query, suppressed=suppressed, lark_profile=lark)
        if text := _clean(context, suppressed):
            records.append({'title': '飞书文档（当前索引）', 'text': text})
    except Exception:
        pass
    try:
        context, _ = personal_okr.okr_snapshot(home, query, lark_profile=lark)
        if text := _clean(context, suppressed):
            records.append({'title': '飞书 OKR（当前快照）', 'text': context})
    except Exception:
        pass
    for note in sorted(notes['notes'], key=lambda n: _score(query, n['text']), reverse=True):
        if _score(query, note['text']) and (text := _clean(note['text'], suppressed)):
            records.append({'title': '已确认记忆', 'text': text})
    try:
        records.extend(r for r in confirmed_rules(home) if _clean(r['text'], suppressed))
    except Exception:
        pass
    records.extend(search_history(home, query))
    result, remaining = [], 20000
    for record in records:
        text = record['text'][:min(remaining, 6000)]
        if not text:
            continue
        result.append({'title': record['title'], 'text': text})
        remaining -= len(text)
        if remaining <= 0:
            break
    return result


def index_thread_exchange(db, lane, trigger, question, answer):
    """Index just the addressed exchange. Teams still owns its thread context.

    The gateway holds the canonical thread lane across this call. Use a stable
    external id per side so a redelivery can finish an interrupted pair.
    """
    from hashlib import sha256

    if not db or not lane or not trigger:
        return
    sid = "teams-thread-" + sha256(lane.encode()).hexdigest()
    key = sha256(str(trigger).encode()).hexdigest()
    db.create_session(sid, "teams")
    for role, content in (("user", question), ("assistant", answer)):
        text = _clean(content)
        if not text:
            continue
        external = key + ":" + role
        with db._lock:
            exists = db._conn.execute(
                "SELECT 1 FROM messages WHERE session_id=? AND platform_message_id=?",
                (sid, external),
            ).fetchone()
        if not exists:
            db.append_message(sid, role, text, platform_message_id=external)
