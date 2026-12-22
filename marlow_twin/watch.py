"""Private, event-driven follow-up for a Twin profile. No cron or guest input."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .config import _fields, _private, digest, load, prepare_database
from .gateway import parse_gateway
from .gateway_channels import Telegram

STATES = (
    "missing",
    "waiting",
    "pending",
    "failed",
    "partial",
    "passed",
    "changed",
    "cancelled",
    "deferred",
    "request",
    "unclear",
    "unrelated",
    "revoked",
)
PROGRESS = {"partial", "passed", "changed"}
INACTIVE = {"cancelled", "deferred", "request", "unclear", "unrelated", "revoked"}
TITLES = dict(
    unknown="目前无法核验",
    verify="决策前待核实",
    decision="还有选择窗口",
    blocked="必要步骤受阻",
    progress="进展",
    review="首次回看",
    missing="已过约定点，未见完成记录",
    delay="承诺时间已过，仍受阻",
)
FLAGS = {"gap", "known", "alternate"}
DATES = {"due", "review", "window", "observed"}


def validate(f):
    required = {"item", "rev", "state", "summary", "evidence", "until"}
    if (
        not isinstance(f, dict)
        or not required <= f.keys()
        or f.keys() - required - FLAGS - DATES - {"action", "lead"}
        or f["state"] not in STATES
    ):
        raise ValueError("invalid snapshot fields")
    for key, size in (
        ("item", 220),
        ("evidence", 220),
        ("summary", 600),
        ("action", 200),
    ):
        v = f.get(key, "")
        if (
            not isinstance(v, str)
            or len(v) > size
            or (key != "action" and not v.strip())
            or re.search(r"[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]", v)
        ):
            raise ValueError("invalid " + key)
    if f["state"] == "revoked" and (f["summary"] != "-" or f["evidence"] != "-"):
        raise ValueError("revocations require placeholder summary and evidence")
    for k in FLAGS & f.keys():
        if type(f[k]) is not bool:
            raise ValueError(k)
    for k in ("rev", "until", "lead", *DATES):
        if k in DATES and f.get(k) is None:
            continue
        v = f.get(k, 1800)
        if type(v) is not int or not 0 < v < (2**63 if k == "rev" else 32503680000):
            raise ValueError(k)
    if f.get("window") and not f.get("action", "").strip():
        raise ValueError("window requires owner action")


def decide(f, now):
    """Return disposition, rationale and next possible transition (UTC seconds)."""
    state = f["state"]
    if now >= f["until"]:
        return "S", "expired", None
    if state in INACTIVE:
        return "S", state, None
    if f.get("known"):
        return "S", "known", None
    if f.get("alternate") and state not in PROGRESS:
        return "S", "alternative", None
    window = f.get("window") if state not in ("passed", "changed") else None
    start = window - f.get("lead", 1800) if window else None
    if window and start <= now < window:
        reason = {"pending": "decision", "failed": "blocked"}.get(state, "verify")
        return "I", "unknown" if f.get("gap") else reason, window
    if window and now >= window:
        return "S", "elapsed", None
    future = [start] if start and start > now else []
    if state not in PROGRESS:
        future += [f[k] for k in ("due", "review") if (f.get(k) or 0) > now]
    wake = min((t for t in future if t < f["until"]), default=None)
    if f.get("gap"):
        return "S", "gap", wake
    if state in PROGRESS:
        return "L", "progress", wake
    if 0 < (f.get("due") or 0) <= now:
        confirmed = state == "failed" and f["due"] <= (f.get("observed") or 0) <= now
        return "L", "delay" if confirmed else "missing", wake
    if state == "failed":
        return "L", "blocked", wake
    if 0 < (f.get("review") or 0) <= now:
        return "L", "review", wake
    return "S", "observe", wake


def render(f, reason, zone):
    label = TITLES[reason]
    if reason == "progress":
        label = {"passed": "本项已通过", "partial": "部分进展", "changed": "计划变化"}[
            f["state"]
        ]
    lines = [f"{f['item']} · {label}", f["summary"]]
    if f.get("action") and reason not in ("review", "progress"):
        if f.get("window") and reason not in ("missing", "delay"):
            end = datetime.fromtimestamp(f["window"], zone)
            lines.append(end.strftime("%m-%d %H:%M %Z 前") + " · " + f["action"])
        else:
            lines.append(f["action"])
    lines.append("依据 " + f["evidence"])
    return "\n".join(lines)


class Watch:
    """Single writer. Persist revisions, planned wakes and delivery claims together."""

    def __init__(self, path=":memory:", zone="UTC", profile="test", live=False):
        self.zone = ZoneInfo(zone)
        self.live = live
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS votes(
          id INTEGER PRIMARY KEY, label TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS owner(scope TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS work(
          item TEXT PRIMARY KEY, rev INTEGER, data TEXT, wake INTEGER, last TEXT);
        CREATE INDEX IF NOT EXISTS wakes ON work(wake);
        CREATE TABLE IF NOT EXISTS history(
          id INTEGER PRIMARY KEY, at INTEGER, item TEXT, rev INTEGER,
          level TEXT, reason TEXT, body TEXT, ready INTEGER, status TEXT);
        CREATE INDEX IF NOT EXISTS queue ON history(status,ready);
        """)
        row = self.db.execute("SELECT scope FROM owner").fetchone()
        if row and row[0] != profile:
            self.db.close()
            raise PermissionError("owner, project or Telegram route changed")
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO owner VALUES (?)", (profile,))
            self.db.execute(
                "UPDATE history SET status='uncertain' WHERE status='sending'"
            )

    def next_time(self):
        return self.db.execute("""SELECT min(t) FROM (
          SELECT min(wake) t FROM work UNION ALL
          SELECT min(ready) FROM history WHERE status='pending')""").fetchone()[0]

    def step(self, now, inputs=()):
        with self.db:
            for f in inputs:
                validate(f)
                if (f.get("observed") or 0) > now:
                    raise ValueError("future observation")
                item = f["item"]
                old = self.db.execute(
                    "SELECT * FROM work WHERE item=?", (item,)
                ).fetchone()
                data = json.dumps(f, sort_keys=True, ensure_ascii=False)
                if old and old["rev"] >= f["rev"]:
                    if old["rev"] == f["rev"] and old["data"] != data:
                        raise ValueError("conflicting revision")
                    continue
                if f["state"] == "revoked":
                    self.db.execute(
                        "DELETE FROM votes WHERE id IN (SELECT id FROM history WHERE item=?)",
                        (item,),
                    )
                    self.db.execute("DELETE FROM history WHERE item=?", (item,))
                self.db.execute(
                    """INSERT INTO work VALUES (?,?,?,?,NULL)
                  ON CONFLICT(item) DO UPDATE SET rev=excluded.rev,data=excluded.data,
                  wake=excluded.wake""",
                    (item, f["rev"], data, now),
                )
            results = []
            for row in self.db.execute(
                "SELECT * FROM work WHERE wake<=? ORDER BY item", (now,)
            ).fetchall():
                results.append(self._evaluate(row, now))
            return results

    def _evaluate(self, row, now):
        f = json.loads(row["data"])
        key = f["item"]
        level, reason, wake = decide(f, now)
        # The source revision, evidence ID and freshness renewal are not news.
        signature = digest(
            level,
            reason,
            f["state"],
            f["summary"],
            f.get("action"),
            f.get("window"),
            f.get("due"),
        )
        if reason == "review":
            signature = digest("review", f["review"])
        previous = row["last"]
        if level != "S" and signature == previous:
            # Refresh a deferred low-priority message without delaying it again.
            self.db.execute(
                """UPDATE history SET rev=?, body=? WHERE item=? AND status='pending'""",
                (f["rev"], render(f, reason, self.zone), key),
            )
            level, reason = "S", "duplicate"
        else:
            self.db.execute(
                "UPDATE history SET status='obsolete' WHERE item=? AND status='pending'",
                (key,),
            )
            if level != "S":
                previous = signature
            elif f["state"] in INACTIVE or reason in ("observe", "gap", "alternative"):
                previous = None
        self.db.execute(
            "UPDATE work SET wake=?,last=? WHERE item=?", (wake, previous, key)
        )
        ready = now
        status = "silent"
        body = ""
        if level != "S":
            body = render(f, reason, self.zone)
            status = "pending" if self.live else "shadow"
            if level == "L":
                local = datetime.fromtimestamp(now + 600, self.zone)
                if local.hour >= 20:
                    local += timedelta(days=1)
                    local = local.replace(hour=8, minute=30, second=0)
                elif (local.hour, local.minute) < (8, 30):
                    local = local.replace(hour=8, minute=30, second=0)
                ready = int(local.timestamp())
                if ready >= f["until"]:
                    status = "expired" if self.live else "shadow"
                    if self.live:
                        self.db.execute(
                            "UPDATE work SET last=NULL WHERE item=?", (key,)
                        )
        self.db.execute(
            """INSERT INTO history(at,item,rev,level,reason,body,ready,status)
                       VALUES(?,?,?,?,?,?,?,?)""",
            (now, key, f["rev"], level, reason, body, ready, status),
        )
        return now, level, reason, key, body

    def claim(self, now):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for h in self.db.execute(
                """SELECT h.*,w.data,w.rev current_rev FROM history h
                JOIN work w USING(item) WHERE status='pending' AND ready<=?
                ORDER BY level,ready,id""",
                (now,),
            ).fetchall():
                current = decide(json.loads(h["data"]), now)
                valid = h["rev"] == h["current_rev"] and current[:2] == (
                    h["level"],
                    h["reason"],
                )
                self.finish(h["id"], "sending" if valid else "obsolete")
                if valid:
                    return h

    def finish(self, n, status):
        if status in {"unverified", "obsolete"}:
            self.db.execute(
                """UPDATE work SET last=NULL WHERE (item,rev) IN
                (SELECT item,rev FROM history WHERE id=?)""",
                (n,),
            )
        self.db.execute("UPDATE history SET status=? WHERE id=?", (status, n))


def replay(events, end):
    """Virtual clock: process only observed events and outstanding one-shot wakes."""
    from itertools import groupby

    w = Watch()
    out = []
    last = 0
    try:
        for at, batch in groupby(events, lambda x: x[0]):
            if not last <= at <= end:
                raise ValueError("expected ordered observations within horizon")
            while (due := w.next_time()) is not None and due < at:
                out.extend(w.step(due))
            out.extend(w.step(at, [x[1] for x in batch]))
            last = at
        while (due := w.next_time()) is not None and due <= end:
            out.extend(w.step(due))
        return out
    finally:
        w.db.close()


def route(settings):
    cfg = parse_gateway(settings)
    if cfg.platform != "telegram":
        raise PermissionError("Telegram owner DM only")
    return next(b for b in cfg.bindings if b.principal == settings.owner)


async def deliver(w, settings, channel, clock=time.time, one=False):
    binding = route(settings)
    if channel.account != settings.gateway["bot_id"]:
        raise PermissionError("unexpected bot")
    while settings.current():
        row = w.claim(int(clock()))
        if row is None:
            return
        attempted = False
        try:
            if row["item"].startswith("gh:"):
                from .watch_github import config, project, read_pr

                key = row["item"][3:]
                rules = config(settings)
                if key not in rules:
                    with w.db:
                        w.finish(row["id"], "obsolete")
                    return
                pr = await read_pr(key)
                rules = config(settings)
                old = json.loads(
                    w.db.execute(
                        "SELECT data FROM work WHERE item=?", (row["item"],)
                    ).fetchone()[0]
                )
                fresh = (
                    project(key, rules[key], pr, int(clock())) if key in rules else None
                )

                def meaning(data):
                    return {
                        k: v
                        for k, v in data.items()
                        if k not in ("rev", "until", "observed")
                    }

                if not fresh or meaning(old) != meaning(fresh):
                    with w.db:
                        w.finish(row["id"], "obsolete")
                    if fresh:
                        w.step(int(clock()), [fresh])
                    return
                if one:
                    # The worker can receive a newer snapshot during a gh call.
                    consume(settings, w, spool(paths(settings, True)[1]))
            # Never replay an obsolete claim.
            current = w.db.execute(
                "SELECT rev,data FROM work WHERE item=?", (row["item"],)
            ).fetchone()
            if (
                not settings.current()
                or current["rev"] != row["rev"]
                or decide(json.loads(current["data"]), int(clock()))[:2]
                != (row["level"], row["reason"])
            ):
                with w.db:
                    w.finish(row["id"], "obsolete")
                return
            attempted = True
            receipt = await channel.send(
                binding.chat, row["body"], str(row["id"]), quiet=row["level"] == "L"
            )
        except Exception:
            with w.db:
                w.finish(row["id"], "uncertain" if attempted else "unverified")
            if one:
                print(
                    "Watch: delivery or verification failed. Inspect history.",
                    file=sys.stderr,
                )
                return
            raise
        with w.db:
            w.finish(row["id"], "sent" if receipt else "uncertain")
        if one:
            return
    raise PermissionError("profile changed")


def snapshot(line):
    return json.loads(line, object_pairs_hook=_fields)


def paths(settings, live):
    root = prepare_database(settings).parent
    name = "watch-live" if live else "watch-shadow"
    return root / (name + ".db"), root / (name + ".fifo")


def spool(pipe):
    path = pipe.with_suffix(".inbox")
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_mode & 0o077
        or info.st_uid != os.geteuid()
    ):
        raise PermissionError("private watch inbox required")
    return path


async def submit(settings, live, rows):
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        raise ValueError("expected a batch of 1..100 snapshots")
    for f in rows:
        validate(f)
    if live:
        route(settings)
    _, pipe = paths(settings, live)
    root = spool(pipe)
    data = json.dumps([settings.fingerprint, rows], ensure_ascii=False)
    if len(data.encode()) > 512000:
        raise ValueError("batch too large")
    with tempfile.NamedTemporaryFile(
        dir=root, mode="w", encoding="utf-8", delete=False
    ) as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, root / f"{time.time_ns()}-{os.path.basename(out.name)}.json")
    try:
        fd = os.open(pipe, os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError:
        print("Queued offline. Start the matching watch worker.", file=sys.stderr)
        return
    try:
        if stat.S_ISFIFO(os.fstat(fd).st_mode):
            os.write(fd, b"+")
    except (BlockingIOError, BrokenPipeError):
        pass  # already signalled, or recover on next start
    finally:
        os.close(fd)


def consume(settings, w, root):
    # Consume offline updates before overdue wakeups can reach Telegram.
    for path in sorted(root.glob("*.json")):
        _private(path)
        fingerprint, rows = snapshot(path.read_bytes())
        if fingerprint != settings.fingerprint:
            raise PermissionError("stale configuration in inbox; inspect queued files")
        w.step(int(time.time()), rows)
        path.unlink()


async def serve(settings, live=False, channel=None, started=None):
    import fcntl

    db, pipe = paths(settings, live)
    scope = digest(
        settings.owner, settings.project, route(settings).route if live else "shadow"
    )
    with os.fdopen(
        os.open(str(db) + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "rb+"
    ) as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.close(os.open(db, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600))
        _private(db)
        root = spool(pipe)
        if not pipe.exists():
            os.mkfifo(pipe, 0o600)
        if not stat.S_ISFIFO(pipe.lstat().st_mode):
            raise PermissionError("invalid wakeup pipe")
        w = Watch(db, settings.timezone, scope, live)
        # Keep the write end open to avoid an EOF readiness loop on macOS.
        fd = os.open(pipe, os.O_RDONLY | os.O_NONBLOCK)
        keep = os.open(pipe, os.O_WRONLY | os.O_NONBLOCK)
        loop = asyncio.get_running_loop()
        changed = asyncio.Event()

        def signal():
            os.read(fd, 4096)
            changed.set()

        try:
            loop.add_reader(fd, signal)
            if started:
                started.set()
            while settings.current():
                changed.clear()
                consume(settings, w, root)
                w.step(int(time.time()))
                if live:
                    await deliver(w, settings, channel, one=True)
                due = w.next_time()
                timeout = None if due is None else max(0, due - time.time())
                try:
                    await asyncio.wait_for(changed.wait(), timeout)
                except asyncio.TimeoutError:
                    pass
            raise PermissionError("profile changed")
        finally:
            loop.remove_reader(fd)
            os.close(fd)
            os.close(keep)
            w.db.close()


async def run_live(settings):
    route(settings)
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    if token.partition(":")[0] != settings.gateway["bot_id"]:
        raise PermissionError("bot token mismatch")
    channel = Telegram(token)
    await channel.open()
    try:
        await serve(settings, True, channel)
    finally:
        await channel.close()


LABELS = ("useful", "early", "late", "known", "wrong", "missed", "correct-silence")


def history(settings, live, vote=None, report=False):
    db, _ = paths(settings, live)
    _private(db)
    conn = sqlite3.connect(db.as_uri() + ("?mode=rw" if vote else "?mode=ro"), uri=True)
    try:
        scope = digest(
            settings.owner,
            settings.project,
            route(settings).route if live else "shadow",
        )
        if conn.execute("SELECT scope FROM owner").fetchone() != (scope,):
            raise PermissionError("scope changed")
        conn.row_factory = sqlite3.Row
        if vote:
            n, label = vote
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT level,status FROM history WHERE id=?", (n,)
                ).fetchone()
                if (
                    not row
                    or not settings.current()
                    or row["status"] not in {"shadow", "sent", "silent"}
                ):
                    raise ValueError("expected a terminal decision")
                if label not in LABELS or (label in {"missed", "correct-silence"}) != (
                    row["level"] == "S"
                ):
                    raise ValueError("invalid verdict for disposition")
                conn.execute("INSERT OR REPLACE INTO votes VALUES(?,?)", (n, label))
            return
        if report:
            query = """SELECT level,status,coalesce(label,'unrated') verdict,count(*) n
                     FROM history LEFT JOIN votes USING(id)
                     GROUP BY level,status,label ORDER BY level,status,label"""
        else:
            query = """SELECT h.*,v.label FROM history h LEFT JOIN votes v USING(id)
                     ORDER BY h.id DESC LIMIT 100"""
        for row in conn.execute(query):
            print(json.dumps(dict(row), ensure_ascii=False))
    finally:
        conn.close()


def delivery_options(parser):
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="owner Telegram DM (default)")
    mode.add_argument(
        "--shadow",
        dest="live",
        action="store_false",
        help="isolated local observations only",
    )
    parser.set_defaults(live=True)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    for cmd in ("run", "submit", "history"):
        delivery_options(sub.add_parser(cmd))
    rating = sub.add_parser("rate")
    delivery_options(rating)
    rating.add_argument("id", type=int)
    rating.add_argument("label", choices=LABELS)
    delivery_options(sub.add_parser("report"))
    sub.add_parser("replay").add_argument("--until", type=int, required=True)
    sub.add_parser("analyze").add_argument(
        "--allow-model", action="store_true", required=True
    )
    return parser.parse_args(argv)


def main():
    args = parse_args()
    if args.cmd == "replay":
        rows = [snapshot(line) for line in sys.stdin if line.strip()]
        for result in replay([(r.pop("at"), r) for r in rows], args.until):
            print(json.dumps(result, ensure_ascii=False))
        return
    settings = load()
    if args.cmd == "run":
        if args.live:
            route(settings)
            if not os.getenv("TELEGRAM_BOT_TOKEN"):
                raise SystemExit(
                    "Live mode requires TELEGRAM_BOT_TOKEN. For offline testing use run --shadow."
                )
            print("Live · Telegram owner DM only", file=sys.stderr)
            asyncio.run(run_live(settings))
        else:
            print("Shadow · local only", file=sys.stderr)
            asyncio.run(serve(settings))
    elif args.cmd == "rate":
        history(settings, args.live, (args.id, args.label))
    elif args.cmd == "report":
        history(settings, args.live, report=True)
    elif args.cmd == "history":
        history(settings, args.live)
    elif args.cmd == "analyze":
        from .provider import Responses
        from .watch_extract import extract

        provider = Responses(settings.model, os.environ["MARLOW_TWIN_API_KEY"])
        for line in sys.stdin:
            if line.strip():
                print(
                    json.dumps(extract(snapshot(line), provider), ensure_ascii=False),
                    flush=True,
                )
    else:
        rows = [snapshot(line) for line in sys.stdin if line.strip()]
        for f in rows:
            validate(f)
        asyncio.run(submit(settings, args.live, rows))


if __name__ == "__main__":
    main()
