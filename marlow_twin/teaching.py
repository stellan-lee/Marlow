"""Explicit private teaching and release. No model or guest can confirm either."""

from __future__ import annotations

import re
from datetime import datetime
from zoneinfo import ZoneInfo

from .config import digest
from .context import draft_lesson, draft_lessons
from .ledger import Reject, Turn, Work, discard_dependencies, index_for

OWNER_HELP = """直接发需求，或试试以下操作
教我 条件 | 建议 | 原因 | 例外（可省）
也可以发「教我」加一段口述，我会先整理给你看。
记忆 · 依据 编号 · 搜索 关键词 · 飞书 关键词 · 回顾
进度 · 找事项 关键词 · 继续 编号 · 更新背景 完整条件
纠正 编号 具体改法 · 暂停 编号 · 恢复 编号 新案例
发布 编号 同事 | 公开建议 | 必要时的追问 | 公开理由（可省）
撤回 编号 · 忘记 编号 · 收件箱 · 周报
所有教学和分享都要你确认。发「取消」放弃预览。"""


def _lesson(t: Turn, proposal: dict, raw: str, *, card=None, source=None, incident=""):
    when, unless, text, why = (proposal[k] for k in ("when", "unless", "text", "why"))
    if card and not unless:
        unless = card.unless
        proposal["unless"] = unless
    elif card and unless == "清空例外":
        proposal["unless"] = unless = ""
    if any(len(v) > 300 for v in proposal.values()) or len(raw) > 8000:
        raise Reject("请把这条判断拆短。每项最多 300 字，一次只教一个判断。")
    marker = "更新" if card else "保存"
    origin = (
        ""
        if not card
        else (
            f"\n原判断 v{card.version} · {card.when} → {card.text}"
            f"\n原原因 · {card.why}\n原例外 · {card.unless or '无'}\n更正会撤下旧分享。"
        )
    )
    target = f"准备{marker}到 {t.settings.project}，仅你可见。"
    readers = () if source else t.settings.guests
    if readers:
        target += "\n以后可另行授权给 " + "、".join(readers) + "，本次不会分享。"
    if source:
        target += "\n这条飞书材料只作为私人依据。确认表示你本人认同以下判断。"
    if card and card.corrections:
        target += "\n已纠正过一次。再次确认后会暂停，等待你复核。"
    data = dict(
        proposal,
        raw=raw,
        source=source,
        event=t.token,
        incident=incident,
        family=card.family if card else "",
        version=card.version if card else 0,
    )
    return t.preview(
        "lesson",
        data,
        (
            f"{target}{origin}\n适用 · {when or '请补充'}\n做法 · {text or '请补充'}\n原因 · {why or '请补充'}\n例外 · {unless or '未指定'}"
            "\n可发「补充原因 …」「条件 …」「做法 …」「例外 …」修改。"
        ),
    )


def teach(t: Turn, arg: str, complete, *, correct=False, source=None):
    card = None
    incident = ""
    if correct:
        code, _, arg = arg.partition(" ")
        family, _, incident = code.partition("@")
        family = t.resolve(family)
        card = t.mem.lookup(family)
        if card.imported:
            raise Reject("这条来自旧库，仅供本人复盘。请用「教我」重新明确当前做法。")
        t.connect_links(family)
        if card.paused:
            raise Reject("这条判断已暂停。完成复核后，使用「恢复 编号 新案例」。")
        if t.one("SELECT 1 FROM twin_links WHERE family=?", family):
            raise Reject("飞书依据不能改成独立判断。可先忘记这条，再从最新材料提炼。")
        if incident and not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", incident):
            raise Reject("事件编号请使用字母、数字、下划线或短横线。")
        if not incident:
            incident = digest("correction", family, " ".join(arg.casefold().split()))
    if not arg:
        return "发「教我」加一段完整做法和原因，也可以按「教我 条件 | 建议 | 原因 | 例外」填写。"
    if not source:
        arg = arg.replace("｜", "|")
    if "|" in arg and not source:
        items = [p.strip() for p in arg.split("|")]
        if len(items) not in (3, 4):
            raise Reject("格式为 条件 | 建议 | 原因 | 例外（最后一项可省）。")
        lesson = dict(zip(("when", "text", "why", "unless"), [*items, ""]))
        return _lesson(t, lesson, arg, card=card, incident=incident)
    if not correct and not source:
        return Work(
            lambda: draft_lessons(complete, arg), lambda result: _bundle(t, result)
        )
    return Work(
        lambda: draft_lesson(complete, arg),
        lambda proposal: _lesson(
            t, proposal, arg, card=card, source=source, incident=incident
        ),
    )


def _bundle(t, proposals):
    if len(proposals) == 1:
        item = dict(proposals[0])
        return _lesson(t, item, item.pop("raw"))
    body = [
        f"我听到 {len(proposals)} 条可以独立使用的判断。保存到 {t.settings.project}，仅你可见。"
    ]
    if t.settings.guests:
        body.append(
            "以后可另行授权给 " + "、".join(t.settings.guests) + "，本次不会分享。"
        )
    for i, item in enumerate(proposals, 1):
        body.append(
            f"{i} · {item['when'] or '待补条件'} → {item['text'] or '待补做法'}"
            f"\n原因 · {item['why'] or '待补'}\n例外 · {item['unless'] or '无'}"
            f"\n原话 · {item['raw'][:140]}"
        )
    body.append("发「补充原因 1 …」修改第一条，或「只留 2」仅保留第二条。")
    return t.preview(
        "lessons", {"items": proposals, "event": t.token}, "\n\n".join(body)
    )


def refine(t, cmd, arg):
    item = t.one("SELECT code,action FROM twin_previews WHERE scope=?", t.scope)
    if not item or item["action"] not in ("lesson", "lessons"):
        raise Reject("没有待修改的教学。请先发「教我」加一段做法。")
    action, data = t.take(item["code"])
    multi = action == "lessons"
    if multi:
        position, _, arg = arg.partition(" ")
        if not position.isdecimal() or not 1 <= int(position) <= len(data["items"]):
            raise Reject("请标明要修改第几条。如「补充原因 2 避免漏报」。")
        chosen = data["items"][int(position) - 1]
        if cmd == "只留":
            return _bundle(t, [chosen])
    else:
        chosen = data
    if not arg or len(arg) > 300 or cmd == "只留":
        raise Reject("请提供要修改的具体内容，每项最多 300 字。")
    field = {
        "补充": "why",
        "补充原因": "why",
        "原因": "why",
        "条件": "when",
        "例外": "unless",
        "做法": "text",
    }[cmd]
    chosen[field] = arg
    chosen["raw"] += "\n" + cmd + " " + arg
    if multi:
        if field == "unless" and arg == "清空例外":
            chosen[field] = ""
        return _bundle(t, data["items"])
    proposal = {k: data[k] for k in ("when", "unless", "text", "why")}
    prior = t.mem.lookup(data["family"]) if data["family"] else None
    return _lesson(
        t,
        proposal,
        data["raw"],
        card=prior,
        source=data["source"],
        incident=data["incident"],
    )


def sharing(t, card):
    if not card.audience:
        return "仅你可用，当前没有对外分享。"
    names = [x for x in t.settings.guests if t.settings.identity(x) in card.audience]
    until = datetime.fromtimestamp(
        card.expires, ZoneInfo(t.settings.timezone)
    ).isoformat()
    return (
        f"分享给 {', '.join(names) or '当前已无匹配的读者'} · 有效至 {until}\n"
        f"公开建议 · {card.public_text}\n公开追问 · {card.question or '确认适用条件'}"
    )


def publish(t: Turn, arg: str):
    head, *parts = [p.strip() for p in arg.replace("｜", "|").split("|")]
    args = head.split()
    if len(args) == 1 and len(t.settings.guests) == 1:
        args.append(t.settings.guests[0])
    if len(args) not in (2, 3) or len(parts) > 3 or (parts and not parts[0]):
        raise Reject(
            "发「发布 编号 同事名 天数 | 公开建议 | 澄清问句 | 公开理由」。多个同事用英文逗号分开，默认 7 天。"
        )
    card = t.mem.lookup(t.resolve(args[0]))
    if card.imported:
        raise Reject("旧库判断只供复盘。请先核对并重新教学。")
    if not parts:
        parts = [card.text]
    if len(parts) == 3:
        public_reason = parts.pop()
        if public_reason:
            parts[0] += "\n公开理由 · " + public_reason
    readers = args[1].replace("，", ",").split(",")
    if (
        not set(readers) <= set(t.settings.guests)
        or len(set(readers)) != len(readers)
        or any(len(text) > 300 for text in parts)
    ):
        raise Reject("请检查已配置的读者和文案。每项最多 300 字。")
    if card.paused or t.one("SELECT 1 FROM twin_links WHERE family=?", card.family):
        raise Reject("暂停中或来自私人飞书材料的判断不能发布。")
    days = (
        int(args[2])
        if len(args) == 3 and args[2].isdigit()
        else 7
        if len(args) == 2
        else 0
    )
    if not 1 <= days <= 90:
        raise Reject("请指定 1 至 90 天的有效期。")
    expires = t.now() + days * 86400
    until = datetime.fromtimestamp(expires, ZoneInfo(t.settings.timezone)).isoformat()
    question = parts[1] if len(parts) == 2 else ""
    data: dict = dict(
        family=card.family,
        version=card.version,
        summary=parts[0],
        question=question,
        audience=[t.settings.identity(name) for name in readers],
        expires=expires,
    )
    t.mem.check_audience(card.family, card.version, data["audience"])
    return t.preview(
        "publish",
        data,
        (
            f"仅供 {t.settings.project} 初审 · {', '.join(readers)}\n有效至 {until}。将替换原有分享范围。"
            f"\n同事可见以下全部内容\n适用 · {card.when}\n例外 · {card.unless or '无'}"
            f"\n建议 · {parts[0]}\n追问 · {question or '请确认适用条件'}"
        ),
    )


def change(t: Turn, cmd, arg):
    family, _, example = arg.partition(" ")
    family = t.resolve(family)
    card = t.mem.lookup(family)
    if card.imported:
        raise Reject("旧库判断仅可在原引擎中修改。")
    generation = t.mem.generation
    if cmd == "撤回":
        if not card.audience:
            return "当前已没有对外分享。私人判断保留。"
        t.mem.revoke(family, expected_generation=generation)
        return "已撤下对外建议。私人判断保留，已送达的内容无法收回。"
    if cmd == "暂停":
        t.mem.pause(family, card.version, expected_generation=generation)
        return "已暂停这条判断并撤下分享。复核完成后可发「恢复 编号 新案例」。"
    if cmd == "忘记":
        return t.preview(
            "forget",
            {"family": family},
            f"将移除 {family} 的全部教学版本、原文及分享。不能撤销。",
        )
    t.connect_links(family)
    if not card.paused or not example or len(example) > 800:
        raise Reject("请提供一个你已独立核对通过的新案例，且仅恢复当前暂停的判断。")
    return t.preview(
        "restore",
        dict(family=family, version=card.version, example=example),
        f"确认已在新案例复核做法「{card.text}」并恢复私人使用？\n{example}\n仍需单独发布。",
    )


def apply(t: Turn, action: str, data: dict):
    generation = t.mem.generation
    if action == "lessons":
        codes = []
        for i, lesson in enumerate(data["items"]):
            if not all(lesson[k] for k in ("when", "text", "why")):
                raise Reject("请先补齐所有条件、做法和原因。本次未保存。")
            card = t.mem.teach(
                event=digest(data["event"], i),
                session=t.scope,
                audience=tuple(t.settings.identity(g) for g in t.settings.guests),
                expected_generation=t.mem.generation,
                **lesson,
            )
            codes.append(t.short(card.family) + " · " + card.when)
        return "已分别保存，仅你可见。发「依据 编号」核对。\n" + "\n".join(codes)
    if action == "lesson":
        if not all(data[k] for k in ("when", "text", "why")):
            raise Reject(
                "请先发「条件 …」「做法 …」或「补充原因 …」补齐教学。本次未保存。"
            )
        source = data.pop("source")
        audience = (
            () if source else tuple(t.settings.identity(x) for x in t.settings.guests)
        )
        event, family, version, incident = (
            data.pop(k) for k in ("event", "family", "version", "incident")
        )
        args: dict = dict(
            data, session=t.scope, audience=audience, expected_generation=generation
        )
        if family:
            card = t.mem.correct(family, version, incident, **args)
            t.metrics.record("correction", event=t.token)
        else:
            card = t.mem.teach(event=event, **args)
        if source:
            t.db.execute("INSERT INTO twin_links VALUES(?,?,?)", (card.family, *source))
            mark(t, source)
        alias = t.short(card.family)
        mode = "已暂停，需复核后恢复" if card.paused else "已保存到本项目，仅你可用"
        return (
            f"{mode}。\n{alias} · v{card.version} · {card.family}\n发「依据 {alias}」核对，或发「发布 {alias} 同事名 | 公开建议 | 追问」。"
            if not source and not card.paused and t.settings.guests
            else f"{mode}。\n{alias} · v{card.version} · {card.family}"
        )
    if action == "publish":
        t.mem.publish(**data, expected_generation=generation)
        return (
            "已按预览授权。只在对方发来需求时使用。要停用请发「撤回 "
            + t.short(data["family"])
            + "」。"
        )
    if action == "restore":
        t.mem.restore(**data, expected_generation=generation)
        return "已恢复这条私人判断，未对外发布。"
    if action == "forget":
        t.mem.forget(**data, expected_generation=generation)
        t.db.execute("DELETE FROM twin_links WHERE family=?", (data["family"],))
        # Previews and committed drafts can contain rendered teaching. No unrelated
        # sibling request may inherit approval after the underlying version vanished.
        discard_dependencies(t.mem, memory=t.settings)
        return "已移除这条判断及其来源版本和分享。原始飞书资料与已送达的消息不受影响。"
    raise Reject("这个预览已失效。")


def mark(t: Turn, source):
    t.db.execute(
        "INSERT OR REPLACE INTO twin_reviewed VALUES(?,?,?)", (*source, t.now())
    )


def sources(t: Turn, cmd, arg):
    idx = index_for(t.settings)
    if cmd == "提炼":
        key, _, start = arg.partition(" ")
        record = idx.get(key)
        offset = int(start or 0)
        if not record or not 0 <= offset < len(record.text):
            raise Reject("记录已失效或起点无效。先用「飞书 关键词」核对原文。")
        excerpt = record.text[offset : offset + 1200]
        source = [record.ref, record.revision]
        t.links.append(source)
        return t.preview(
            "extract",
            {"source": source, "offset": offset, "digest": digest(excerpt)},
            (
                f"仅当你有权提供这段资料时再确认。将把以下原文交给 {t.settings.model} 整理，"
                f"只取 {offset} 到 {offset + len(excerpt)}（共 {len(record.text)} 字），判断仅私用。\n"
                + excerpt
            ),
        )
    if cmd == "飞书":
        records = idx.search(arg, limit=4) if arg else idx.recent(4)
        if not records:
            return "没有找到匹配的飞书记录。试试更短的关键词。"
        t.links.extend([r.ref, r.revision] for r in records)
        return (
            "私人资料 · 尚未成为判断\n"
            + "\n\n".join(
                f"{r.title[:50]}\n{part}\n提炼 {r.ref} {offset}"
                for r in records
                for offset, part in [r.window(arg)]
            )
            + "\n复制对应的「提炼」行，先预览将交给模型的片段。"
        )
    recent = t.metrics.daily()
    if recent["questions"] >= 10 or recent["seconds"] >= 600:
        return "今天的回顾已结束。"

    def rank(record):
        # Prefer a decision with context over an acknowledgement or link dump.
        text = record.text.casefold()
        reason = any(
            w in text
            for w in (
                "因为",
                "原因",
                "所以",
                "避免",
                "以免",
                "否则",
                "为了",
                "because",
                "so that",
            )
        )
        decision = any(
            w in text
            for w in (
                "不建议",
                "应该",
                "需要",
                "必须",
                "不要",
                "先",
                "只有",
                "建议",
                "如果",
                "优先",
                "only if",
                "should",
                "instead",
                "must",
            )
        )
        return (reason and decision, decision, reason, record.occurred)

    candidates = (
        row
        for page in idx.review_candidates()
        for row in sorted(page, key=rank, reverse=True)
    )
    for r in candidates:
        if not any(rank(r)[:3]):
            continue
        source = [r.ref, r.revision]
        if t.one("SELECT 1 FROM twin_reviewed WHERE ref=? AND revision=?", *source):
            continue
        t.links.append(source)
        t.metrics.record("teaching", event=t.token)
        mark(t, source)
        return t.preview(
            "extract",
            {"source": source, "since": t.now(), "digest": digest(r.text)},
            (
                f"今日第 {recent['questions'] + 1} 条 · 私人回顾\n{r.title[:60]}\n{r.text}\n"
                f"这段话有值得沿用的做法吗？确认后原文将发给 {t.settings.model} 整理，"
                "你仍可修改或拒绝。也可回复「背景不足」或「跳过」。"
            ),
        )
    return "最近没有背景足够的决策材料。今天先到这里，也可发「飞书 关键词」主动查找。"
