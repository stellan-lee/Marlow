"""Private requests, follow-ups, and a double-consent handoff inside the profile."""

from __future__ import annotations

import json

from . import context
from .ledger import Reject, Turn, Work, discard_dependencies

CHOICES = {
    "采纳": "adopted",
    "已按建议修改": "adopted",
    "还缺信息": "stuck",
    "返工": "rework",
}
GUEST_HELP = """我是 Marlow，提供 AI 初审建议。直接发来你想解决的问题、现状和方案，有缺口我会追问。
同一件事可以接着补充。要另开一件，请发「新问题 + 需求」。
发「进度」看最近事项，「找事项 关键词」查过往提问，「继续 编号」切换。
发「采纳」「还缺信息」「返工」反馈结果。
发「转交」先预览给本人的内容。需要你单独确认才进入收件箱。"""
FOOT = "为什么 · 采纳 · 还缺信息 · 返工 · 转交"


def ask(t: Turn, request: str, complete, *, new=False, force=False):
    if not request:
        raise Reject("请把需求和想解决的问题一起发来。")
    case = None if new else t.current_case()
    if force:
        prefix, _, tail = request.partition(" ")
        if len(prefix) == 8 and tail and all(x in "0123456789abcdef" for x in prefix):
            case = t.current_case(prefix)
            request = tail
    if not case and force:
        raise Reject("这里还没有选中的事项，发「进度」查看。")
    cards = t.active()
    if not t.owner and not cards and not force:
        case = None
    prior = t.facts(case, limit=100) if case else ()
    if case and (
        len(prior) < t.size(case) or sum(len(s.encode()) for s in prior) > 13000
    ):
        # History cannot be silently abbreviated into a different problem.
        return "已接近单次能核对的材料上限。发「更新背景」加目前仍有效的条件，即可在原事项续办，历史仍保留。"
    question = next(
        (c.question for c in cards if case and c.key == case["question_key"]), ""
    )

    def read(q):
        # Invoked at most once outside of the original transaction.
        with t.mem.atomic(write=False):
            if not t.valid(stamp):
                raise context.Incomplete
            return [
                v["body"] for v in t.mem.search(q, limit=4) if len(v["body"]) <= 600
            ]

    stamp = t.stamp()
    view = context.View(
        request,
        cards,
        t.owner,
        prior,
        question,
        read=read if t.owner and t.settings.history_to_model else None,
    )

    def commit(decision):
        if force and decision.thread != "continue":
            return "这似乎是另一件事。请发「新问题」带上背景，或直接补充刚才的问题。"
        if decision.kind == "clarify_task":
            return context.render(decision, private=t.owner)
        chosen = [c.key for c in decision.cards]
        if chosen:
            t.mem.validate(chosen, guest=t.guest, expected_generation=t.mem.generation)
        code = t.record(request, case, decision)
        text = context.render(decision, private=t.owner)
        if t.owner:
            refs = "、".join(t.short(c.family) for c in decision.cards)
            return f"私人初审 · {code}\n{text}" + (f"\n依据 · {refs}" if refs else "")
        footer = {
            "ask": "直接回复补充条件，或发「转交」。",
            "handoff": f"发「继续 {code} 补充内容」或「转交」。",
        }.get(decision.kind, FOOT)
        return f"Marlow · AI 初审建议 · {code}\n{text}\n\n{footer}"

    def fail(reason):
        # A failed request is still part of the pilot denominator.
        # If classification failed we have no evidence that this text belongs
        # with the selected work. Only a deliberate continuation can append.
        decision = context.Decision(
            "unanswered", thread="continue" if force and case else "new"
        )
        code = t.record(request, case, decision)
        footer = (
            "可发「记忆」查看判断，或「教我 条件 | 做法 | 原因」。"
            if t.owner
            else f"发「继续 {code} 补充内容」或「转交」。"
        )
        scope = "已单独记录，未并入上一件事" if case and not force else "已记录"
        return f"事项 {code} {scope}，还没有形成建议。{reason}\n{footer}"

    def infer():
        if force and not cards and not t.owner:
            return context.Decision("handoff", thread="continue")
        return context.review(view, complete)

    return Work(infer, commit, fail)


def _select(t, arg):
    case = t.current_case(arg)
    if not case:
        raise Reject("未找到对应的事项。发「进度」查看当前可用的编号。")
    t.work_id = case["code"]
    return case


def _description(t, case):
    text = t.facts(case, 1)
    step = {
        "ask": "等待补充",
        "reply": "已初审",
        "handoff": "需要本人判断",
        "unanswered": "待重试",
        "private": "私人草稿",
    }.get(case["step"], "待处理")
    if case["shared_rev"]:
        step = (
            "本人已回复"
            if case["reply"] and case["reply_until"] > t.now()
            else "答复已过期"
            if case["reply_until"]
            else "已转交"
        )
    return f"{case['code']} · {step} · {text[0][:65] if text else ''}"


def find(t: Turn, query: str):
    """Search this reader's own facts, including retained pre-refresh history."""
    if not 1 <= len(query) <= 100:
        raise Reject("发「找事项 关键词」查自己提过的问题。关键词最多 100 字。")
    rows = t.db.execute(
        """SELECT c.code, f.fact, instr(lower(f.fact),lower(?)) AS hit
           FROM twin_cases c JOIN twin_facts f ON f.code=c.code
           WHERE c.scope=? AND f.rev=(
               SELECT max(rev) FROM twin_facts
               WHERE code=c.code AND instr(lower(fact),lower(?))>0
           )
           ORDER BY c.updated DESC,c.rowid DESC LIMIT 9""",
        (query, t.scope, query),
    ).fetchall()
    if not rows:
        return "没有匹配的事项。试试更短的关键词，或发「进度」查看最近事项。"
    lines = []
    for row in rows[:8]:
        t.depends.add(row["code"])
        start = max(0, row["hit"] - 20)
        snippet = row["fact"][start : start + 125].replace("\n", " ")
        lines.append(f"{row['code']} · {snippet}")
    tail = "\n还有更多匹配，请加长关键词。" if len(rows) > 8 else ""
    return "历史提问 · 发「继续 编号」查看当前进度\n" + "\n".join(lines) + tail


def progress(t: Turn, code: str):
    if code:
        case = _select(t, code)
        t.focus(case["code"])
        body = _description(t, case)
        if case["reply"] and case["reply_until"] > t.now():
            body += (
                f"\n本人对前 {case['shared_rev']} 条材料的答复（仅供参考）\n"
                + case["reply"]
            )
        return body + "\n接下来可以直接补充。"
    rows = t.db.execute(
        "SELECT * FROM twin_cases WHERE scope=? ORDER BY updated DESC,rowid DESC LIMIT 8",
        (t.scope,),
    ).fetchall()
    if not rows:
        return "还没有事项。把你要解决的问题直接发给我。"
    current = t.current_case()
    return (
        "最近事项 · 发「继续 编号」查看详情，或「找事项 关键词」查历史\n"
        + "\n".join(
            ("→ " if current and r["code"] == current["code"] else "")
            + _description(t, r)
            for r in rows
        )
    )


def feedback(t: Turn, cmd, arg):
    case = _select(t, arg)
    if not t.pilot:
        return "本机预览不计入周报。"
    if CHOICES[cmd] == "adopted":
        latest = t.one(
            "SELECT result,state FROM twin_turns WHERE work_id=? AND result IN ('reply','stale','ask','handoff','unanswered') ORDER BY seq DESC LIMIT 1",
            case["code"],
        )
        if (
            case["step"] != "reply"
            or not latest
            or latest["result"] != "reply"
            or latest["state"] not in ("sent", "verified-received")
        ):
            raise Reject(
                "这件事还没有已送达的建议，暂时不能标为采纳。可以补充背景或发「转交」。"
            )
    t.metrics.feedback(case["code"], CHOICES[cmd], event=t.token)
    if cmd == "还缺信息":
        return "记下了。直接说还缺哪部分，我会沿用这件事已有的背景。"
    return "已记下这次反馈。它不会直接改变本人的判断。"


def share(t: Turn, code):
    if not t.pilot:
        return "本机预览不会进入本人收件箱。"
    case = _select(t, code)
    if case["shared_rev"] == case["rev"]:
        return "已转交这份材料。发「进度 " + case["code"] + "」查看回复。"
    facts = t.facts(case, limit=100)
    if len(facts) < t.size(case) or sum(map(len, facts)) > 1300:
        raise Reject("内容过长，无法完整预览。请用「新问题」另发一个可分享的短版本。")
    return t.preview(
        "share",
        dict(code=case["code"], rev=case["rev"]),
        "将把以下内容放入本人收件箱，仅供这次判断。\n" + "\n".join(facts),
    )


def inbox(t: Turn, arg):
    if arg:
        row = t.one(
            "SELECT * FROM twin_cases WHERE code=? AND shared_rev IS NOT NULL", arg
        )
        if not row:
            raise Reject("没有这件已获同意的事项。")
        return (
            f"{arg} · 对方已同意转交\n"
            + "\n".join(t.facts(row, limit=100, shared=True))
            + f"\n可发「答复 {arg} 建议」。"
        )
    rows = t.db.execute(
        """SELECT * FROM twin_cases WHERE shared_rev IS NOT NULL AND reply_until IS NULL
           ORDER BY updated LIMIT 10"""
    )
    entries = [r["code"] + " · " + t.facts(r, 1, shared=True)[0][:75] for r in rows]
    return (
        ("本人收件箱 · 发「收件箱 编号」看原文\n" + "\n".join(entries))
        if entries
        else "目前没有待回复的事项。"
    )


def answer(t, arg):
    code, _, body = arg.partition(" ")
    case = t.one(
        "SELECT * FROM twin_cases WHERE code=? AND shared_rev IS NOT NULL", code
    )
    if not case or not body or len(body) > 900:
        raise Reject("请发「答复 事项编号 具体建议」，最多 900 字。")
    return t.preview(
        "answer",
        dict(code=code, rev=case["shared_rev"], text=body),
        f"答复事项 {code}，仅原提问人可在进度中查看，保留 7 天。\n{body}",
    )


def apply(t, action, data):
    code, rev = data["code"], data["rev"]
    if action == "refresh":
        case = _select(t, code)
        if case["rev"] == rev:
            t.db.execute(
                "INSERT OR REPLACE INTO twin_baselines VALUES(?,?)", (code, rev + 1)
            )
            t.db.execute(
                "UPDATE twin_cases SET rev=rev+1,step='refreshed',question_key=NULL,updated=? WHERE code=?",
                (t.now(), code),
            )
            t.db.execute(
                "INSERT INTO twin_facts VALUES(?,?,?)", (code, rev + 1, data["text"])
            )
            t.focus(code)
            return (
                f"已更新事项 {code} 的背景，原文留作历史。可发「继续 请按新背景初审」。"
            )
    if action == "share" and not t.owner:
        case = _select(t, code)
        if case["rev"] == rev:
            t.db.execute(
                "UPDATE twin_cases SET shared_rev=?,reply=NULL,reply_until=NULL WHERE code=?",
                (rev, code),
            )
            t.db.execute(
                "INSERT OR REPLACE INTO twin_share_bounds VALUES(?,?)",
                (code, rev - t.size(case) + 1),
            )
            t.metrics.feedback(code, "handoff", event=t.token)
            return f"已放入本人收件箱。发「进度 {code}」查看回复。"
    if action == "answer" and t.owner:
        if t.db.execute(
            "UPDATE twin_cases SET reply=?,reply_until=? WHERE code=? AND shared_rev=?",
            (data["text"], t.now() + 604800, code, rev),
        ).rowcount:
            return "已放入对方的事项进度。没有主动发送消息。"
    if action == "erase":
        case = _select(t, code)
        if case["rev"] == rev:
            t.db.execute("DELETE FROM twin_cases WHERE code=?", (code,))
            discard_dependencies(t.mem, case=code)
            return "已清除这件事的内容。去标识统计与渠道已送达的原消息仍保留。"
    raise Reject("事项已变化，没有提交。请重新预览。")


def clear(t, arg):
    case = _select(t, arg)
    return t.preview(
        "erase",
        dict(code=case["code"], rev=case["rev"]),
        f"清除事项 {case['code']} 的内容，包括该事项的转交及答复？",
    )


def refresh(t: Turn, arg):
    case = _select(t, "")
    if not arg or len(arg) > 1300:
        raise Reject("请在「更新背景」后用不超过 1,300 字写清全部有效条件。")
    return t.preview(
        "refresh",
        dict(code=case["code"], rev=case["rev"], text=arg),
        f"将用这段话更新事项 {case['code']}。之前的材料只留作复盘，不再用于新判断。\n{arg}",
    )


def explain(t: Turn, code: str):
    """Revalidate the delivered response. Never ask a model to invent its rationale."""
    case = _select(t, code)
    t.depends.add(case["code"])
    row = t.one(
        """SELECT result,state,checks FROM twin_turns
           WHERE work_id=? AND result IN ('reply','ask','private','handoff','unanswered','stale')
           ORDER BY seq DESC LIMIT 1""",
        case["code"],
    )
    if (
        not row
        or row["result"] != "reply"
        or case["step"] != "reply"
        or row["state"] not in ("sent", "verified-received")
    ):
        return "目前没有已送达、能核对依据的判断。你可以补充会改变结论的条件。"
    current = {c.key: c for c in t.active()}
    checks = json.loads(row["checks"])
    if {key for key, _ in checks} != current.keys():
        return "本次初审的依据已经变化。请用「继续」加当前情况，按最新依据重审。"
    keys = [key for key, state in checks if state == "applies"]
    fresh = t.mem.validate(keys, guest=t.guest, expected_generation=t.mem.generation)
    lines = []
    for card in fresh:
        reason = card.why if t.owner else card.text.partition("\n公开理由 · ")[2]
        basis = card.when + (f"（已排除 {card.unless}）" if card.unless else "")
        lines.append(
            basis
            + "\n"
            + (reason or "没有另外核准的公开理由。如需本人补充，可发「转交」。")
        )
    return "上次初审采用的条件与依据\n" + "\n\n".join(lines)
