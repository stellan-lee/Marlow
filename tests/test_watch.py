"""Offline acceptance. Inputs are normalized facts, never IDs or target labels."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from marlow_twin.config import load
from marlow_twin.watch import Watch, deliver, replay, route

# Case, observed state, clock/other facts, expected disposition and reason.
CASES = [
    ("01", "missing", dict(gap=True, window=480), "I", "unknown"),
    ("02", "passed", dict(known=True), "S", "known"),
    ("03", "waiting", dict(window=600), "I", "verify"),
    ("04", "passed", {}, "L", "progress"),
    ("05", "waiting", dict(alternate=True, window=720), "S", "alternative"),
    ("06", "waiting", dict(review=250), "L", "review"),
    ("07", "cancelled", {}, "S", "cancelled"),
    ("08", "pending", dict(window=1200), "I", "decision"),
    ("09", "partial", {}, "L", "progress"),
    ("10", "unclear", {}, "S", "unclear"),
    ("A", "partial", {}, "L", "progress"),
    ("B", "partial", dict(window=300), "I", "verify"),
    ("C", "passed", {}, "L", "progress"),
    ("D", "passed", {}, "L", "progress"),
    ("E", "missing", dict(window=600), "I", "verify"),
    ("F", "deferred", {}, "S", "deferred"),
    ("G", "partial", {}, "L", "progress"),
    ("H", "pending", dict(window=600), "I", "decision"),
    ("I", "changed", {}, "L", "progress"),
    ("J", "missing", dict(due=50, window=1500), "I", "verify"),
    ("K", "missing", dict(due=50, window=1500, gap=True), "I", "unknown"),
    ("L", "request", {}, "S", "request"),
    ("M", "failed", dict(known=True), "S", "known"),
    ("N", "failed", dict(window=600), "I", "blocked"),
    ("O", "partial", {}, "L", "progress"),
    ("P", "waiting", dict(review=200), "L", "review"),
    ("Q", "waiting", dict(review=200, known=True), "S", "known"),
    ("R", "unclear", {}, "S", "unclear"),
    ("S", "passed", {}, "L", "progress"),
    ("T", "unrelated", {}, "S", "unrelated"),
]

SCENES = [
    "北京工地 15:10。电表出数，群内截图权限过期。验收需现场和平台读数对照。16:00 清场，电工 15:18 先走，负责人能让他补拍。今天必须取证，再进场要重申请",
    "产品经理问今天必须给客户报个总价吧？。合同部明确明早只核范围和工期，看楼后计价。已签收范围和工期，负责人确认照此执行",
    "周一 09:50。供应商说收到样本两天给结果。上周五快递显示前台签收，供应商未确认实收，未约定按哪种日历算。10:00 周会要决定采购是否继续等，负责人主持，需要会前核实",
    "门店 A 生产 v3 要签字。转来一张同客户的验收图，页脚门店 B。A 尚未排正式上线。A 的 v3 刚通过预发验证，负责人订阅此项进展，上次仍在等预发",
    "订单甲乙两个备选都靠同一人签字。现在 14:00，此人 14:12 起离岗一周。已约好本人今晚远程签，客户同意明早发货，负责人已知，暂无反证",
    "没有正式合同日期。昨晚审批入口显示同一单号等待外部授权，暂无决策安排。本人说过别忘客户授权，第一次复核点刚到",
    "周五 16:58。收到中午计划的 webhook，要求 17 点前发出，业务人员又转了两次。同一单 15:00 已改到下周，双方和负责人签认。12:00 的消息是重投",
    "09:00，今日发布取消，一个月后再排，负责人已知。设备订单仍有效，09:20 起不可退，负责人可撤单，尚未表态",
    "现场说恢复了，旧告警仍显示 30 只探头离线。负责人收到过整店失联通知，暂无操作。监控刚收到 29 只新读数。剩余 1 只在上游故障前已掉线，另有工单",
    "客户主站昨天已签字，负责人已知。临时群里说之前那版不行，无法确认对象和版本，无新机会或其他证据。没有补充证据，仍无法识别对象",
    "只完成单台验证，已合并",
    "双接样机十分钟后撤场",
    "共享环境双接通过",
    "当期材料已齐",
    "发稿缺时间线",
    "兼容性属于下一阶段",
    "一家样品已到",
    "大货待锁单",
    "已改为可退样品",
    "放行会前未见报告",
    "报告访问中断",
    "询问可否交付",
    "正在审批回退",
    "回退镜像已删除",
    "恢复29只",
    "首次复核授权",
    "已提醒仅有收到",
    "安装方式未知",
    "本站验收通过",
    "异站签字",
]


def event(state="waiting", rev=1, **kw):
    window = kw.pop("window", None)
    return dict(
        item="pilot",
        rev=rev,
        state=state,
        evidence=kw.pop("evidence", "E1"),
        summary=kw.pop("summary", "待核对"),
        until=kw.pop("until", 10000),
        window=window,
        action="核对验收材料" if window else "",
        **kw,
    )


class Acceptance(unittest.TestCase):
    def test_matrix(self):
        self.assertEqual(len(SCENES), len(CASES))
        for note, (name, state, fields, level, reason) in zip(SCENES, CASES):
            with self.subTest(name=name):
                facts = event(state, summary=note, **fields)
                rows = replay([(100, facts)], 299)
                self.assertEqual((level, reason), tuple(rows[-1][1:3]))
                self.assertEqual(sum(row[1] != "S" for row in rows), int(level != "S"))

    def test_cancel_and_retry(self):
        old = event(review=500)
        events = [(100, old), (200, event("cancelled", 2)), (300, old)]
        self.assertFalse(any(r[1] != "S" for r in replay(events, 600)))

    def test_boundaries(self):
        # No prompts after ingestion. Current facts win ties with a timer.
        original = event(window=4000)
        self.assertEqual(
            [r[:2] for r in replay([(1, original)], 2300)], [(1, "S"), (2200, "I")]
        )
        rows = replay([(1, original), (2200, event("passed", 2))], 5000)
        self.assertEqual([r[1] for r in rows], ["S", "L"])

    def test_due_is_not_proof_of_failure(self):
        self.assertEqual(replay([(1, event(due=99))], 200)[-1][1:3], ("L", "missing"))
        self.assertEqual(replay([(1, event(review=201, until=200))], 300)[-1][1], "S")
        with self.assertRaises(ValueError):
            replay([(5, event()), (1, event())], 10)


class Channel:
    account = "123"

    def __init__(self):
        self.sent = []

    async def send(self, chat, text, token, *, quiet=False):
        self.sent.append((chat, text, token))
        return "88"


class Service(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.config = self.home / "twin.json"
        self.data = dict(
            version=1,
            owner="me",
            project="sandbox",
            model="offline",
            guests=["guest"],
            gateway=dict(
                platform="telegram",
                bot_id="123",
                bindings={
                    name: dict(user_id=uid, chat_id=uid)
                    for name, uid in [("guest", "789"), ("me", "456")]
                },
            ),
        )
        self.config.write_text(json.dumps(self.data))
        self.config.chmod(0o600)
        self.settings = load(self.home)
        self.channel = Channel()

    async def test_private_inbox_to_owner(self):
        import time

        from marlow_twin.watch import serve, submit

        start = asyncio.Event()
        task = asyncio.create_task(serve(self.settings, True, self.channel, start))
        try:
            await asyncio.wait_for(start.wait(), 3)
            now = int(time.time())
            item = event("pending", window=now + 200, until=now + 500)
            await submit(self.settings, True, [item])
            await submit(self.settings, True, [item])
            await submit(self.settings, True, [dict(item, rev=2, evidence="forward")])
            await asyncio.sleep(0.05)
            self.assertEqual([x[0] for x in self.channel.sent], ["456"])
            self.assertIn("核对验收材料", self.channel.sent[0][1])
            with self.assertRaises(ValueError):
                await submit(self.settings, True, [dict(item, chat_id="789")])
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_restart_and_uncertain_receipt(self):
        path = self.home / "watch.db"
        w = Watch(path, live=True)
        w.step(1, [event("pending", window=600)])
        self.assertIsNotNone(w.claim(2))
        w.db.close()
        w = Watch(path, live=True)
        self.addCleanup(w.db.close)
        await deliver(w, self.settings, self.channel, lambda: 3)
        self.assertFalse(self.channel.sent)
        self.assertEqual(
            w.db.execute("SELECT status FROM history").fetchone()[0], "uncertain"
        )

    async def test_late_and_revoked(self):
        w = Watch(live=True)
        self.addCleanup(w.db.close)
        w.step(1, [event("pending", window=100)])
        self.assertIsNone(w.claim(100))
        w.step(101, [event("passed", 2)])
        w.step(102, [event("revoked", 3, summary="-", evidence="-")])
        self.assertFalse(w.claim(50000))
        self.assertEqual(w.db.execute("SELECT count(*) FROM history").fetchone()[0], 1)

    async def test_rebinding(self):
        w = Watch(live=True)
        self.addCleanup(w.db.close)
        w.step(1, [event("failed", window=600)])
        self.data["gateway"]["bindings"]["me"] = dict(user_id="321", chat_id="321")
        self.config.write_text(json.dumps(self.data))
        with self.assertRaises(PermissionError):
            await deliver(w, self.settings, self.channel, lambda: 2)
        self.assertFalse(self.channel.sent)
        self.assertEqual(route(self.settings).chat, "456")

    async def test_held_low_priority_cancelled(self):
        w = Watch(live=True)
        self.addCleanup(w.db.close)
        w.step(36000, [event("passed", until=50000)])
        self.assertEqual(w.next_time(), 36600)
        w.step(36100, [event("cancelled", 2, until=50000)])
        self.assertIsNone(w.next_time())
        self.assertIsNone(w.claim(37000))

    async def test_quote(self):
        from marlow_twin.watch_extract import extract

        class Model:
            quote = "已经合并"

            def complete(self, **kw):
                return dict(state="partial", alternate=False, ref="R", quote=self.quote)

        model = Model()
        packet = dict(
            item="gateway", rev=1, until=100, sources={"R": "已经合并，待验证"}
        )
        self.assertEqual(extract(packet, model)["state"], "partial")
        model.quote = "生产上线"
        with self.assertRaises(ValueError):
            extract(packet, model)

    async def test_send_ambiguous(self):
        w = Watch(live=True)
        self.addCleanup(w.db.close)
        w.step(1, [event("failed", window=600)])

        async def timeout(*args, **kwargs):
            raise TimeoutError()

        self.channel.send = timeout
        with self.assertRaises(TimeoutError):
            await deliver(w, self.settings, self.channel, lambda: 2)
        self.assertFalse(w.claim(3))
        self.assertEqual(
            w.db.execute("SELECT status FROM history").fetchone()[0], "uncertain"
        )

    async def test_shadow_and_quiet(self):
        w = Watch(zone="Asia/Shanghai")
        self.addCleanup(w.db.close)
        w.step(12 * 3600, [event("passed", until=200000)])
        self.assertIsNone(w.claim(130000))
        self.assertEqual(w.db.execute("SELECT ready FROM history").fetchone()[0], 88200)

    async def test_github(self):
        import hashlib
        import hmac

        from marlow_twin.watch_github import authenticate, project

        secret = b"x" * 32
        body = b"{}"
        sig = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
        self.assertTrue(authenticate(body, sig, secret))
        self.assertFalse(authenticate(b"other", sig, secret))
        pr = dict(state="OPEN", isDraft=True, mergedAt=None, mergeable="CONFLICTING")

        def run():
            f = project("org/repo#9", dict(goal="Merge"), pr, 100)
            return replay([(100, f)], 200)[0]

        self.assertEqual(run()[1], "S")
        pr["isDraft"] = False
        self.assertEqual(run()[2], "blocked")
        pr.update(state="MERGED", mergedAt="today")
        self.assertEqual(run()[2], "progress")
        self.assertIn("另行核对", run()[4])

    async def test_one_shot_without_prompt(self):
        import time

        from marlow_twin.watch import serve, submit

        now = int(time.time())
        start = asyncio.Event()
        item = event("missing", window=now + 1802, until=now + 2000)
        await submit(self.settings, True, [item])
        task = asyncio.create_task(serve(self.settings, True, self.channel, start))
        try:
            await asyncio.wait_for(start.wait(), 3)
            await asyncio.sleep(2.2)
            self.assertEqual(len(self.channel.sent), 1)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_batch_rollback(self):
        w = Watch()
        self.addCleanup(w.db.close)
        with self.assertRaises(ValueError):
            w.step(1, [event("passed"), event("failed")])
        self.assertEqual(w.db.execute("SELECT count(*) FROM work").fetchone()[0], 0)

    async def test_telegram_transport(self):
        from types import SimpleNamespace

        from marlow_twin.gateway_channels import Telegram

        calls = []

        async def send_message(**kwargs):
            calls.append(kwargs)
            return SimpleNamespace(
                chat=SimpleNamespace(type="private", id=456), message_id=123
            )

        telegram = object.__new__(Telegram)
        telegram.account = "123"
        telegram.bot = SimpleNamespace(send_message=send_message)
        w = Watch(live=True)
        self.addCleanup(w.db.close)
        w.step(36000, [event("passed", until=50000)])
        await deliver(w, self.settings, telegram, lambda: 36600)
        self.assertTrue(calls[0]["disable_notification"])
        self.assertEqual(calls[0]["chat_id"], 456)
        w.step(37000, [event("failed", 2, window=38000, until=50000)])
        await deliver(w, self.settings, telegram, lambda: 37001)
        self.assertFalse(calls[1].get("disable_notification"))
        self.assertTrue(calls[1]["disable_web_page_preview"])
        self.assertIsNone(calls[1]["parse_mode"])

    async def test_sdk_wire_offline(self):
        try:
            from telegram import Bot
            from telegram.request import BaseRequest
        except ImportError:
            self.skipTest("install messaging extra to test SDK serialization")
        from marlow_twin.gateway_channels import Telegram

        calls = []

        class FakeAPI(BaseRequest):
            @property
            def read_timeout(self):
                return 1

            async def initialize(self):
                pass

            async def shutdown(self):
                pass

            async def do_request(self, url, method, request_data=None, **kw):
                endpoint = url.rsplit("/", 1)[-1]
                if endpoint == "getMe":
                    result = dict(id=123, first_name="test", is_bot=True)
                elif endpoint == "getWebhookInfo":
                    result = dict(
                        url="", has_custom_certificate=False, pending_update_count=0
                    )
                elif endpoint == "sendMessage":
                    calls.append(request_data.parameters)
                    result = dict(
                        chat=dict(id=456, type="private"), message_id=9, date=100
                    )
                else:
                    raise AssertionError(endpoint)
                return 200, json.dumps(dict(ok=True, result=result)).encode()

        channel = object.__new__(Telegram)
        channel.account = "123"
        channel.bot = Bot(
            "123:offline", request=FakeAPI(), get_updates_request=FakeAPI()
        )
        await channel.open()
        try:
            w = Watch(live=True)
            self.addCleanup(w.db.close)
            w.step(36000, [event("passed", until=50000)])
            await deliver(w, self.settings, channel, lambda: 36600)
            self.assertEqual(calls[0]["chat_id"], 456)
            self.assertTrue(calls[0]["disable_notification"])
            self.assertEqual(
                w.db.execute("SELECT status FROM history").fetchone()[0], "sent"
            )
        finally:
            await channel.close()

    async def test_merge_before_send_replaces_blocker(self):
        from unittest.mock import AsyncMock, patch

        from marlow_twin.watch_github import project

        key = "org/name#13"
        path = self.home / "watch-github.json"
        rule = dict(goal="release", window=1000, action="check conflicts")
        path.write_text(json.dumps({key: rule}))
        path.chmod(0o600)
        pr = dict(state="OPEN", mergedAt=None, mergeable="CONFLICTING", isDraft=False)
        w = Watch(live=True)
        self.addCleanup(w.db.close)
        w.step(100, [project(key, rule, pr, 100)])
        merged = dict(pr, state="MERGED", mergedAt="now")
        with patch(
            "marlow_twin.watch_github.read_pr", new=AsyncMock(return_value=merged)
        ):
            await deliver(w, self.settings, self.channel, lambda: 101)
            self.assertFalse(self.channel.sent)
            self.assertEqual(
                w.db.execute("SELECT status FROM history WHERE level='I'").fetchone()[
                    0
                ],
                "obsolete",
            )
            await deliver(w, self.settings, self.channel, lambda: 36001)
            self.assertEqual(len(self.channel.sent), 1)
            self.assertIn("已合并", self.channel.sent[0][1])

    async def test_real_model_transport_offline(self):
        import httpx

        from marlow_twin.provider import Responses
        from marlow_twin.watch_extract import extract

        def respond(req):
            data = json.loads(req.content)
            self.assertFalse(data["store"])
            self.assertNotIn("tools", data)
            result = dict(state="waiting", alternate=False, quote="候选", ref="x")
            return httpx.Response(
                200,
                json=dict(
                    status="completed",
                    output=[
                        dict(
                            type="message",
                            role="assistant",
                            status="completed",
                            content=[dict(type="output_text", text=json.dumps(result))],
                        )
                    ],
                ),
            )

        model = Responses("test-model", "fake", transport=httpx.MockTransport(respond))
        self.assertEqual(
            extract(
                dict(item="alpha", rev=1, until=900, sources={"x": "候选设备待核对"}),
                model,
            )["summary"],
            "候选",
        )

    async def test_older_evidence_cannot_prove_delay(self):
        before = event("failed", due=200, observed=100)
        self.assertEqual(replay([(100, before)], 300)[-1][2], "missing")
        after = event("failed", 2, due=200, observed=210)
        self.assertEqual(replay([(210, after)], 300)[-1][2], "delay")
        with self.assertRaises(ValueError):
            replay([(100, after)], 300)

    async def test_shadow_verdict_and_retraction(self):
        import io
        from contextlib import redirect_stdout

        from marlow_twin.config import digest
        from marlow_twin.watch import history, paths

        path, _ = paths(self.settings, False)
        w = Watch(path, profile=digest("me", "sandbox", "shadow"))
        path.chmod(0o600)
        self.addCleanup(w.db.close)
        w.step(100, [event()])
        history(self.settings, False, (1, "missed"))
        with self.assertRaises(ValueError):
            history(self.settings, False, (1, "useful"))
        with redirect_stdout(io.StringIO()) as out:
            history(self.settings, False, report=True)
        self.assertEqual(json.loads(out.getvalue())["verdict"], "missed")
        w.step(110, [event("revoked", 2, summary="-", evidence="-")])
        self.assertFalse(w.db.execute("SELECT * FROM votes").fetchall())

    async def test_overlapping_queues_do_not_cross(self):
        from marlow_twin.watch import consume, paths, spool, submit

        await submit(self.settings, False, [event("passed", until=3000000000)])
        w = Watch(live=True)
        self.addCleanup(w.db.close)
        consume(self.settings, w, spool(paths(self.settings, True)[1]))
        self.assertEqual(w.db.execute("SELECT count(*) FROM work").fetchone()[0], 0)

    async def test_expired_window_cannot_repeat(self):
        events = [
            (100, event("pending", window=300)),
            (150, event("pending", 2, window=300, evidence="forward")),
            (310, event("pending", 3, window=300)),
        ]
        rows = replay(events, 400)
        self.assertEqual([r[0] for r in rows if r[1] == "I"], [100])

    async def test_material_state_change_restarts_hold_even_with_identical_summary(
        self,
    ):
        w = Watch(live=True)
        self.addCleanup(w.db.close)
        w.step(36000, [event("partial", until=60000)])
        w.step(36080, [event("passed", 2, until=60000)])
        w.step(36100, [event("passed", 3, until=60000, evidence="forward")])
        self.assertEqual(w.next_time(), 36680)
        self.assertIsNone(w.claim(36600))
        row = w.claim(36680)
        self.assertEqual(row["rev"], 3)
        self.assertIn("本项已通过", row["body"])
        self.assertIn("forward", row["body"])


class DeliveryDefaults(unittest.TestCase):
    def test_cli_defaults(self):
        from marlow_twin.watch import parse_args
        from marlow_twin.watch_github import parse_args as github

        for parse, argv in (
            [(github, [])]
            + [(parse_args, [cmd]) for cmd in ("run", "submit", "history", "report")]
            + [(parse_args, ["rate", "2", "known"])]
        ):
            with self.subTest(argv=argv):
                self.assertTrue(parse(argv).live)
                self.assertTrue(parse([*argv, "--live"]).live)
                self.assertFalse(parse([*argv, "--shadow"]).live)
        self.assertFalse(hasattr(parse_args(["replay", "--until", "100"]), "live"))
        self.assertFalse(hasattr(parse_args(["analyze", "--allow-model"]), "live"))

    def test_conflicting_modes_rejected(self):
        import contextlib
        import io

        from marlow_twin.watch import parse_args

        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parse_args(["submit", "--live", "--shadow"])


def benchmark(model=None):
    """Model path receives only host clocks and synthetic observations, never labels."""
    from marlow_twin.watch_extract import extract

    counts = {"I": 0, "L": 0, "S": 0}
    errors = 0
    for text, (name, state, fields, level, reason) in zip(SCENES, CASES, strict=True):
        f = event(state, summary=text, **fields)
        if model:
            packet = {
                k: v
                for k, v in f.items()
                if k not in ("summary", "evidence", "state", "alternate")
            }
            packet["sources"] = {"work": text}
            try:
                f = extract(packet, model)
            except Exception as exc:
                print(name, "no result", type(exc).__name__)
                errors += 1
                continue
        records = replay([(100, f)], 299)
        _, actual, why, *_ = records[-1]
        counts[actual] += 1
        bad = (actual, why) != (level, reason)
        errors += bad
        print(name, actual, why, "expected " + level + "/" + reason if bad else "ok")
    print("extraction" if model else "normalized", counts, "mismatches", errors)
    return errors


if __name__ == "__main__":
    import argparse
    import os

    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--model", help="explicitly send synthetic scenarios to this model"
    )
    args = parser.parse_args()
    provider = None
    if args.model:
        from marlow_twin.provider import Responses

        provider = Responses(args.model, os.environ["MARLOW_TWIN_API_KEY"])
    raise SystemExit(bool(benchmark(provider)))
