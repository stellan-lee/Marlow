"""Durable, profile-local work. No model threads, tools or delivery credentials."""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass, field
from typing import Callable

from .config import Settings, digest
from .memory import Memory
from .metrics import Metrics


class Reject(ValueError):
    """A host-authored explanation safe to return to the current reader."""


@dataclass(frozen=True)
class Work:
    # The callable runs without a database transaction. All effects happen on commit.
    infer: Callable
    commit: Callable
    fail: Callable | None = None


def schema(mem: Memory) -> None:
    db = mem.db
    db.execute("""CREATE TABLE IF NOT EXISTS twin_scope(
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), project TEXT NOT NULL,
        format INTEGER NOT NULL)""")
    db.execute("INSERT OR IGNORE INTO twin_scope VALUES(1,?,1)", (mem.project,))
    row = db.execute(
        "SELECT project,format FROM twin_scope WHERE singleton=1"
    ).fetchone()
    if tuple(row) != (mem.project, 1):
        raise PermissionError("该档案已绑定其他项目或数据版本")
    db.execute("""CREATE TABLE IF NOT EXISTS twin_turns(
        seq INTEGER PRIMARY KEY, token TEXT UNIQUE NOT NULL, actor TEXT NOT NULL,
        route TEXT NOT NULL, fingerprint TEXT NOT NULL, content_hash TEXT NOT NULL,
        received INTEGER NOT NULL, state TEXT NOT NULL, body TEXT,
        updated INTEGER NOT NULL, stamp TEXT, receipt TEXT, result TEXT,
        work_id TEXT, usage TEXT, checks TEXT)""")
    db.execute("CREATE INDEX IF NOT EXISTS twin_queue ON twin_turns(state,seq)")
    db.execute("CREATE INDEX IF NOT EXISTS twin_order ON twin_turns(actor,route,seq)")
    db.execute("""CREATE TABLE IF NOT EXISTS twin_previews(
        scope TEXT PRIMARY KEY, code TEXT NOT NULL, expires INTEGER NOT NULL,
        action TEXT NOT NULL, data TEXT NOT NULL, stamp TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS twin_cases(
        code TEXT PRIMARY KEY, scope TEXT NOT NULL, rev INTEGER NOT NULL,
        created INTEGER NOT NULL, updated INTEGER NOT NULL, step TEXT NOT NULL,
        question_key TEXT, shared_rev INTEGER, reply TEXT, reply_until INTEGER)""")
    db.execute(
        "CREATE INDEX IF NOT EXISTS twin_cases_by_scope ON twin_cases(scope,updated)"
    )
    db.execute("""CREATE TABLE IF NOT EXISTS twin_focus(
        scope TEXT PRIMARY KEY, code TEXT NOT NULL REFERENCES twin_cases ON DELETE CASCADE)""")
    db.execute("""CREATE TABLE IF NOT EXISTS twin_share_bounds(
        code TEXT PRIMARY KEY REFERENCES twin_cases ON DELETE CASCADE, start INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS twin_baselines(
        code TEXT PRIMARY KEY REFERENCES twin_cases ON DELETE CASCADE, start INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS twin_facts(
        code TEXT REFERENCES twin_cases ON DELETE CASCADE,
        rev INTEGER, fact TEXT NOT NULL, PRIMARY KEY(code,rev))""")
    db.execute("""CREATE TABLE IF NOT EXISTS twin_aliases(
        number INTEGER PRIMARY KEY AUTOINCREMENT, family TEXT UNIQUE NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS twin_links(
        family TEXT PRIMARY KEY, ref TEXT NOT NULL, revision INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS twin_reviewed(
        ref TEXT NOT NULL, revision INTEGER NOT NULL, reviewed INTEGER NOT NULL,
        PRIMARY KEY(ref,revision))""")


def index_for(settings: Settings):
    from .index import FeishuIndex

    return FeishuIndex.load(
        owner=settings.owner, project=settings.project, home=settings.home
    )


def verify_links(settings: Settings, links: list) -> bool:
    if not links:
        return True
    try:
        idx = index_for(settings)
        return idx.current_many(links)
    except (OSError, ValueError):
        return False


@dataclass
class Turn:
    settings: Settings
    mem: Memory
    row: dict
    links: list = field(default_factory=list)
    depends: set[str] = field(default_factory=set)
    check_memory: bool = False
    stamp_at_read: str = ""
    coverage: list | None = None
    work_id: str | None = None
    checks: tuple = ()
    usage: list = field(default_factory=list)
    result: str = "control"

    def __post_init__(self):
        self.db = self.mem.db
        self.actor = self.row["actor"]
        self.owner = self.actor == self.settings.owner
        self.guest = None if self.owner else self.settings.identity(self.actor)
        self.scope = digest(self.settings.identity(self.actor), self.row["route"])
        self.token = self.row["token"]
        self.metrics = Metrics(
            self.db, timezone=self.settings.timezone, clock=self.mem.now
        )

    def now(self):
        return self.mem.now()

    def one(self, query, *params):
        return self.db.execute(query, params).fetchone()

    def short(self, family: str) -> str:
        if not self.owner:
            raise PermissionError
        current = self.one("SELECT number FROM twin_aliases WHERE family=?", family)
        if not current:
            self.db.execute("INSERT INTO twin_aliases(family) VALUES(?)", (family,))
            current = self.one("SELECT number FROM twin_aliases WHERE family=?", family)
        return "M" + str(current[0])

    def resolve(self, value):
        if not self.owner:
            raise PermissionError
        if value[:1].upper() == "M" and value[1:].isascii() and value[1:].isdecimal():
            row = self.one("SELECT family FROM twin_aliases WHERE number=?", value[1:])
            if not row:
                raise Reject("没有找到这个编号。发「记忆」查看。")
            return row[0]
        return value

    @property
    def pilot(self):
        return not self.owner and self.row["route"] != "local"

    def connect_links(self, family=None):
        if not self.owner:
            raise PermissionError
        rows = self.db.execute(
            "SELECT ref,revision FROM twin_links WHERE (? IS NULL OR family=?)",
            (family, family),
        )
        self.check_memory = True
        self.links.extend([row[0], row[1]] for row in rows)
        if not verify_links(self.settings, self.links):
            raise Reject("有飞书依据已变化或无法核实。请先在本机同步索引，再重新查看。")

    def visible_catalog(self):
        """The owner may browse independent lessons during an index outage.

        A partial list must never be used for inference or for a release.
        """
        if not self.owner:
            raise PermissionError
        self.check_memory = True
        rows = self.db.execute("SELECT family,ref,revision FROM twin_links").fetchall()
        all_cards = self.mem.cards(include_paused=True)
        if not rows:
            return all_cards, 0
        try:
            valid = index_for(self.settings).valid_links([(r[1], r[2]) for r in rows])
        except (OSError, ValueError):
            valid = set()
        unavailable = {k for k, ref, rev in rows if (ref, rev) not in valid}
        self.links.extend([ref, rev] for ref, rev in valid)
        permitted = tuple(c for c in all_cards if c.family not in unavailable)
        return permitted, len(all_cards) - len(permitted)

    def active(self):
        cards = self.mem.cards(guest=self.guest)
        if self.owner:
            self.connect_links()
        self.coverage = [c.key for c in cards]
        return cards

    def _revision(self, code):
        case = self.one("SELECT * FROM twin_cases WHERE code=?", code)
        if not case:
            return None
        active = bool(case["reply"] and case["reply_until"] > self.now())
        return digest(
            case["scope"],
            case["rev"],
            case["shared_rev"],
            case["reply_until"],
            case["reply"] if active else None,
        )

    def stamp(self):
        # Restrict the invalidation domain to what this response can actually see.
        # A guest never learns that an unrelated private correction happened.
        return json.dumps(
            dict(
                config=self.settings.fingerprint,
                origin=self.token,
                generation=self.mem.generation
                if self.check_memory and self.owner
                else None,
                coverage=self.coverage,
                links=self.links,
                cases={code: self._revision(code) for code in sorted(self.depends)},
            )
        )

    def valid(self, stamp):
        info = json.loads(stamp)
        if not isinstance(info, dict):
            return False
        keys = info["coverage"]
        return (
            info["config"] == self.settings.fingerprint
            and self.settings.current()
            and (
                info["generation"] is None or info["generation"] == self.mem.generation
            )
            and (
                keys is None
                or keys == [c.key for c in self.mem.cards(guest=self.guest)]
            )
            and all(
                rev and rev == self._revision(code)
                for code, rev in info["cases"].items()
            )
            and verify_links(self.settings, info["links"])
        )

    def preview(self, action, data, text):
        if action in ("lesson", "publish", "restore", "forget", "lessons"):
            self.check_memory = True
        if action in ("answer", "share", "erase", "refresh"):
            self.depends.add(data["code"])
        code = secrets.token_hex(3)
        self.db.execute(
            "INSERT OR REPLACE INTO twin_previews VALUES(?,?,?,?,?,?)",
            (
                self.scope,
                code,
                self.now() + 600,
                action,
                json.dumps(data, ensure_ascii=False),
                self.stamp(),
            ),
        )
        return f"{text}\n\n10 分钟内回复「确认 {code}」，或发「取消」。"

    def take(self, code):
        item = self.one("SELECT * FROM twin_previews WHERE scope=?", self.scope)
        if not item or item["code"] != code or item["expires"] <= self.now():
            raise Reject("没有对应的有效预览。请重新发起，按最新预览中的确认码操作。")
        if not self.valid(item["stamp"]):
            raise Reject("预览依据或授权已变化。没有执行，请重新核对。")
        self.links = json.loads(item["stamp"])["links"]
        self.cancel()
        return item["action"], json.loads(item["data"])

    def cancel(self):
        self.db.execute("DELETE FROM twin_previews WHERE scope=?", (self.scope,))

    def current_case(self, code=""):
        if not code:
            focus = self.one("SELECT code FROM twin_focus WHERE scope=?", self.scope)
            if not focus:
                return None
            code = focus["code"]
        return self.one(
            "SELECT * FROM twin_cases WHERE code=? AND scope=?", code, self.scope
        )

    def focus(self, code):
        self.db.execute(
            "INSERT OR REPLACE INTO twin_focus VALUES(?,?)", (self.scope, code)
        )

    def size(self, case):
        first = self.one("SELECT start FROM twin_baselines WHERE code=?", case["code"])
        return case["rev"] - first[0] + 1 if first else case["rev"]

    def facts(self, case, limit=7, *, shared=False):
        self.depends.add(case["code"])
        bound = case["shared_rev"] if shared else case["rev"]
        start = case["rev"] - self.size(case) + 1
        if shared:
            row = self.one(
                "SELECT start FROM twin_share_bounds WHERE code=?", case["code"]
            )
            start = row[0] if row else 1
        rows = self.db.execute(
            "SELECT fact FROM twin_facts WHERE code=? AND rev>=? AND rev<=? ORDER BY rev DESC LIMIT ?",
            (case["code"], start, bound, limit),
        )
        return tuple(reversed([r[0] for r in rows]))

    def record(self, request, previous, decision):
        """Only user facts become context. Generated prose is never a premise."""
        now = self.now()
        current = previous if decision.thread == "continue" else None
        code = current["code"] if current else secrets.token_hex(4)
        rev = current["rev"] + 1 if current else 1
        question = decision.cards[0].key if decision.kind == "ask" else None
        if current:
            self.db.execute(
                "UPDATE twin_cases SET rev=?,updated=?,step=?,question_key=? WHERE code=?",
                (rev, now, decision.kind, question, code),
            )
        else:
            self.db.execute(
                "INSERT INTO twin_cases(code,scope,rev,created,updated,step,question_key) VALUES(?,?,?,?,?,?,?)",
                (code, self.scope, rev, now, now, decision.kind, question),
            )
            if self.pilot:
                self.metrics.open(code, at=self.row["received"])
        self.db.execute("INSERT INTO twin_facts VALUES(?,?,?)", (code, rev, request))
        self.focus(code)
        self.work_id = code
        self.depends = {code}
        self.checks = decision.checks
        self.result = decision.kind
        return code


def discard_dependencies(
    mem: Memory, *, case=None, memory: Settings | None = None, sources=()
):
    """Erase just the cached outputs that depended on the withdrawn material."""

    remaining: dict[str, list[str]] = {}

    def affected(stamp, actor=None):
        info = json.loads(stamp)
        if not isinstance(info, dict):
            return True
        if case and case in info["cases"]:
            return True
        if memory and info["generation"] is not None:
            return True
        if memory and info["coverage"]:
            if actor is None or actor not in memory.guests:
                return True
            # Guest card keys never contain the owner's family id. Rebuild
            # only that reader's projection, once per affected batch.
            if actor not in remaining:
                remaining[actor] = [
                    c.key for c in mem.cards(guest=memory.identity(actor))
                ]
            if info["coverage"] != remaining[actor]:
                return True
        return bool(sources and any(tuple(link) in sources for link in info["links"]))

    for row in mem.db.execute("SELECT scope,stamp FROM twin_previews").fetchall():
        if affected(row["stamp"]):
            mem.db.execute("DELETE FROM twin_previews WHERE scope=?", (row["scope"],))
    for row in mem.db.execute(
        "SELECT token,actor,stamp FROM twin_turns WHERE state='ready'"
    ).fetchall():
        if affected(row["stamp"], row["actor"]):
            mem.db.execute(
                "UPDATE twin_turns SET body=NULL,stamp=NULL,state='cancelled' WHERE token=?",
                (row["token"],),
            )
