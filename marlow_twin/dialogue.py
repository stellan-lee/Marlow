"""Command recognition is deterministic. Plain messages are requests for review."""

from __future__ import annotations

import re

from . import cases, teaching
from .config import digest
from .ledger import Reject, Turn, index_for

_ALIASES = {
    "help": "帮助",
    "start": "帮助",
    "记住": "教我",
    "教": "教我",
    "查": "搜索",
    "待办": "收件箱",
    "请本人判断": "转交",
    "看进度": "进度",
    "已采纳": "采纳",
}


def _minutes(t, data):
    if "since" in data:
        t.metrics.record(
            "teaching_time",
            event=t.token,
            seconds=max(0, min(600, t.now() - data["since"])),
        )


def _confirm(t: Turn, code, complete):
    action, data = t.take(code)
    if action in ("share", "answer", "erase", "refresh"):
        return cases.apply(t, action, data)
    if not t.owner:
        raise PermissionError
    if action == "extract":
        _minutes(t, data)
        r = index_for(t.settings).get(*data["source"])
        if not r:
            raise Reject("飞书原文已变化，请重新核对。")
        start = data.get("offset", 0)
        excerpt = r.text[start : start + 1200]
        if data.get("digest") and data["digest"] != digest(excerpt):
            raise Reject("原文已变化。请重新预览。")
        return teaching.teach(t, excerpt, complete, source=data["source"])
    return teaching.apply(t, action, data)


def _owner(t: Turn, cmd, arg, complete):
    if cmd == "教我" or cmd == "纠正":
        return teaching.teach(t, arg, complete, correct=cmd == "纠正")
    if cmd == "发布":
        return teaching.publish(t, arg)
    if cmd in ("暂停", "恢复", "忘记", "撤回"):
        return teaching.change(t, cmd, arg)
    if cmd == "记忆":
        if arg and not (
            arg.isascii() and arg.isdecimal() and len(arg) < 6 and int(arg)
        ):
            raise Reject(
                "发「记忆」或「记忆 页码」查看，按教学原文查找请发「搜索 关键词」。"
            )
        page = int(arg or 1)
        cards, hidden = t.visible_catalog()
        head = f"当前判断 {len(cards)} 条 · 第 {page} 页"
        if hidden:
            head += f"\n另有 {hidden} 条飞书依据待核实，已隐藏。请同步索引。"
        paragraphs = []
        for c in cards[(page - 1) * 6 : page * 6]:
            state = (
                "旧库·只读"
                if c.imported
                else "已暂停"
                if c.paused
                else ("已分享" if c.audience else "私有")
            )
            paragraphs.append(
                f"{t.short(c.family)} · v{c.version} · {state}\n{c.when[:55]} → {c.text[:70]}"
            )
        if not paragraphs:
            return head + "\n本页没有判断。发「教我」加做法和原因，确认后才生效。"
        tail = f"\n下一页 · 记忆 {page + 1}" if len(cards) > page * 6 else ""
        return (
            head
            + "\n"
            + "\n\n".join(paragraphs)
            + tail
            + "\n发「依据 编号」看原文与版本。"
        )
    if cmd == "依据":
        family, _, version = arg.partition(" ")
        family = t.resolve(family)
        t.connect_links(family)
        rows = t.mem.history(family)
        if version:
            rows = [r for r in rows if str(r["version"]) == version]
        if not rows:
            return "没有可核实的版本。"
        r = rows[-1]
        publication = (
            "" if version else "\n" + teaching.sharing(t, t.mem.lookup(family))
        )
        return (
            f"{t.short(family)} · v{r['version']} · 纠正 {r['corrections']} 次\n"
            f"适用 · {r['when']}\n例外 · {r['unless'] or '未指定'}\n"
            f"建议 · {r['text']}\n原因 · {r['why']}\n"
            f"原文节选 · {r['source'][-1]['raw'][:350] if r['source'] else '没有可见原文'}\n"
            "可用「依据 编号 版本号」查看旧判断，历史版本不会自动启用。" + publication
        )
    if cmd == "搜索":
        t.connect_links()
        rows = t.mem.search(arg, limit=5)
        return (
            "仅供复盘 · 不等于当前的做法\n" + "\n".join(v["body"][:230] for v in rows)
            if rows
            else "没查到匹配的教学原文。也可试试「飞书 关键词」。"
        )
    if cmd in ("飞书", "回顾", "提炼"):
        return teaching.sources(t, cmd, arg)
    if cmd == "收件箱":
        return cases.inbox(t, arg)
    if cmd == "答复":
        return cases.answer(t, arg)
    if cmd == "周报":
        if arg and not (arg.isdigit() and len(arg) < 4 and int(arg) <= 104):
            raise Reject("发「周报」看上一周，或「周报 0」看本周。")
        return t.metrics.render(weeks_ago=int(arg or 1))
    raise Reject("没有这个操作。发「帮助」看可用选项。")


_OWNER = {
    "教我",
    "纠正",
    "发布",
    "暂停",
    "恢复",
    "忘记",
    "撤回",
    "记忆",
    "依据",
    "搜索",
    "飞书",
    "回顾",
    "提炼",
    "收件箱",
    "答复",
    "周报",
}


def dispatch(t: Turn, complete):
    body = t.row["body"].strip()
    text = body.removeprefix("/")
    text = re.sub(
        r"^(教我|教|记住|纠正|发布|确认|补充原因|补充|条件|原因|做法|例外|依据|答复|新问题|继续|飞书|初审)[：:,，]\s*",
        r"\1 ",
        text,
    )
    parts = text.split(maxsplit=1)
    cmd = parts[0] if parts else ""
    arg = parts[1].strip() if len(parts) == 2 else ""
    cmd = _ALIASES.get(cmd, cmd)
    if text.casefold().rstrip("！!。?？") in (
        "你好",
        "你好呀",
        "hi",
        "hello",
        "你能做什么",
        "怎么用",
        "能帮我什么",
        "如何使用",
    ):
        return teaching.OWNER_HELP if t.owner else cases.GUEST_HELP
    if cmd == "为什么" or text.rstrip("？?。") in (
        "为什么",
        "为什么这样判断",
        "为什么这么说",
        "为什么这么做",
    ):
        return cases.explain(t, arg)
    if cmd == "帮助" or not body:
        return teaching.OWNER_HELP if t.owner else cases.GUEST_HELP
    if cmd in ("text_only", "text_limit"):
        return "请改发不超过 8,000 字的文字。我没有读取附件。"
    if cmd in ("好的", "好", "是", "确认", "同意", "可以") and not arg:
        if t.one("SELECT 1 FROM twin_previews WHERE scope=?", t.scope):
            return "没有执行操作。请用最新预览里的确认码，或回复「取消」。"
    if (
        t.owner
        and cmd in ("补充原因", "原因", "条件", "例外", "做法", "补充", "只留")
        and t.one(
            "SELECT 1 FROM twin_previews WHERE scope=? AND action IN ('lesson','lessons')",
            t.scope,
        )
    ):
        return teaching.refine(t, cmd, arg)
    if cmd == "确认":
        return _confirm(t, arg, complete)
    if cmd in ("取消", "跳过", "背景不足") and not arg:
        if t.owner:
            pending = t.one("SELECT * FROM twin_previews WHERE scope=?", t.scope)
            if (
                pending
                and pending["action"] == "extract"
                and pending["expires"] > t.now()
            ):
                import json

                _minutes(t, json.loads(pending["data"]))
                if cmd == "背景不足":
                    t.metrics.record("background", event=t.token)
        t.cancel()
        return "已结束本次预览，未更新判断。"
    if cmd in ("进度", "继续") and (not arg or re.fullmatch("[a-f0-9]{8}", arg)):
        return cases.progress(t, arg)
    if cmd in ("找事项", "查事项", "进度"):
        return cases.find(t, arg)
    if cmd == "更新背景":
        return cases.refresh(t, arg)
    if cmd == "清除":
        return cases.clear(t, arg)
    if t.owner and cmd in ("转交", *cases.CHOICES):
        return "你是这份档案的负责人。发「收件箱」查看已同意转交的需求，或发「记忆」核对教学。"
    if not t.owner:
        if cmd in cases.CHOICES:
            return cases.feedback(t, cmd, arg)
        if cmd == "转交":
            return cases.share(t, arg)
    if cmd in _OWNER:
        if not t.owner:
            return cases.GUEST_HELP
        return _owner(t, cmd, arg, complete)
    if cmd in ("新问题", "继续", "初审"):
        return cases.ask(t, arg, complete, new=cmd == "新问题", force=cmd == "继续")
    if body.startswith("/"):
        return teaching.OWNER_HELP if t.owner else cases.GUEST_HELP
    return cases.ask(t, body, complete)
