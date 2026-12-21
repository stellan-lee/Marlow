"""Host-scoped session search shared by every Codex business-tool call."""

from contextlib import closing
from copy import copy
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import threading

from agent.memory_workspace import LOCAL_OWNER, gateway_memory_principal


def _enabled(agent):
    settings = agent.config.get("memory")
    personal = (
        settings.get("personal_assistant") if isinstance(settings, dict) else None
    )
    return isinstance(personal, dict) and personal.get("enabled") is True


def _local(agent):
    return (
        agent.platform in {"cli", "sdk"}
        and agent._user_id is None
        and agent._chat_id is None
        and not agent.scope.get("thread")
    )


def _key(agent, route=None):
    # Default per-conversation workspaces are not separate projects. Explicit
    # project paths are already resolved by select_project_grants in the host.
    project = agent.session_cwd
    if Path(project) == agent.environment.workspace:
        project = None
    return sha256(json.dumps([str(agent.profile), project, route]).encode()).hexdigest()


def _owner_keys(agent):
    """Return the present route's grant and all still-authorized peer grants."""
    if (
        not _enabled(agent)
        or not agent._memory_access
        or agent._memory_access[0] != LOCAL_OWNER
        or agent._parent_session_id
        or agent.scope.get("task")
        or agent._conversation_shared
    ):
        return None, set()
    routes = agent.config["memory"].get("owner_gateway_routes")
    keys = {_key(agent)}
    if isinstance(routes, list):
        for route in routes:
            if not isinstance(route, dict):
                continue
            platform, user, chat = (
                route.get(k) for k in ("platform", "user_id", "chat_id")
            )
            if not all(isinstance(v, str) and v for v in (platform, user, chat)):
                continue
            if (
                gateway_memory_principal(
                    platform, user, chat_id=chat, owner_routes=routes
                )
                == LOCAL_OWNER
            ):
                keys.add(_key(agent, [platform, user, chat]))
    if _local(agent):
        return _key(agent), keys
    current = _key(agent, [agent.platform, str(agent._user_id), str(agent._chat_id)])
    if agent._chat_type == "dm" and current in keys:
        return current, keys
    return None, set()


def _check_profile(agent, db):
    path = agent.profile / "state.db"
    if path.is_symlink() or db.db_path.resolve() != path.resolve():
        raise PermissionError("Unexpected profile history database")


def session_scope(agent, db):
    """An empty host scope explicitly denies future cross-session access."""
    key, _ = _owner_keys(agent)
    if key:
        _check_profile(agent, db)
    return key or ""


def _excluded(agent):
    from agent.personal_memory import excluded_history

    return excluded_history(agent)


def _restrict(conn, agent, keys, operator, excluded):
    """Scope every existing SQL path including FTS joins and lineage lookups.

    These TEMP views exist only on the dedicated read-only connection. They
    shadow the base tables *before* matching, ordering or pagination and never
    change concurrent searches or the live SessionDB connection.
    """
    conn.execute("CREATE TEMP TABLE allowed(id TEXT PRIMARY KEY)")
    conn.execute(
        "CREATE TEMP TABLE hidden(sid TEXT, mid INTEGER, PRIMARY KEY (sid, mid))"
    )
    conn.executemany("INSERT OR IGNORE INTO hidden VALUES (?, ?)", excluded)
    if operator:
        conn.execute("INSERT INTO allowed SELECT id FROM main.sessions")
    else:
        conn.execute("INSERT INTO allowed VALUES (?)", (agent.session_id,))
        conn.executemany(
            """INSERT OR IGNORE INTO allowed
               SELECT session_id FROM main.personal_history_sessions WHERE owner_scope = ?""",
            [(key,) for key in keys],
        )
    if getattr(agent, "_common_knowledge", False) is True and keys:
        # Owners retain the full browse/scroll API, including conversations
        # that predate owner_scope and the persisted Feishu group sessions.
        from agent.shared_access import enabled

        if enabled(agent.profile):
            conn.execute("""INSERT OR IGNORE INTO allowed SELECT id FROM main.sessions
                            WHERE source IN ('telegram','feishu','teams','cli','sdk')""")
    conn.execute("DELETE FROM allowed WHERE id IN (SELECT sid FROM hidden WHERE mid=0)")
    # Do not expose observed chatter, rewinds, hidden reasoning, raw tool
    # arguments or recursive copies of past retrieval results. FTS indexes
    # tool_calls as well as content, so excluding the column alone is unsafe.
    conn.execute("""
        CREATE TEMP VIEW messages AS
        SELECT m.id, m.session_id, m.role, m.content, m.timestamp, m.active,
               m.compacted, NULL AS tool_calls, NULL AS tool_name
        FROM main.messages m JOIN allowed a ON a.id = m.session_id
        WHERE (m.active=1 OR m.compacted=1) AND m.observed=0
          AND m.role IN ('user','assistant') AND m.tool_calls IS NULL
          AND m.tool_name IS NULL AND length(m.content)>0
          AND NOT EXISTS (SELECT 1 FROM hidden WHERE sid=m.session_id AND mid=m.id)
    """)
    conn.execute("""
        CREATE TEMP VIEW sessions AS
        SELECT s.id, s.source, s.model, s.started_at, s.ended_at, s.end_reason,
               s.continuation_type, s.archived,
               CASE WHEN s.parent_session_id IN allowed THEN s.parent_session_id END
                   AS parent_session_id,
               CASE WHEN NOT EXISTS (SELECT 1 FROM hidden WHERE sid=s.id)
                    AND s.rewind_count=0 THEN s.title END AS title,
               (SELECT COUNT(*) FROM messages m WHERE m.session_id=s.id) AS message_count
        FROM main.sessions s JOIN allowed a ON a.id=s.id
        WHERE EXISTS (SELECT 1 FROM messages m WHERE m.session_id=s.id)
    """)
    conn.execute("PRAGMA query_only=ON")


def search(agent, db, args):
    from tools.registry import tool_error
    from tools.session_search_tool import SESSION_SEARCH_SCHEMA, session_search

    _check_profile(agent, db)
    if not db._fts_enabled and args.get("query"):
        return tool_error("Session search index unavailable", success=False)
    if bool(args.get("session_id")) != (args.get("around_message_id") is not None):
        return tool_error(
            "Provide both session_id and around_message_id", success=False
        )
    _, keys = _owner_keys(agent)
    operator = (
        not _enabled(agent)
        and _local(agent)
        and not agent._parent_session_id
        and not agent.scope.get("task")
        and not agent._conversation_shared
    )
    excluded = _excluded(agent) if keys else set()
    params = {
        k: args[k]
        for k in SESSION_SEARCH_SCHEMA["parameters"]["properties"]
        if k in args
    }
    uri = db.db_path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        _restrict(conn, agent, keys, operator, excluded)
        reader = copy(db)
        reader._lock = threading.Lock()
        reader._conn = conn
        # The visible current session may contain turns outside model context.
        return session_search(db=reader, **params)
