"""临时事件后端（life_temp.py）与覆写竞态修复的回归测试。

覆盖：load 容错 / load_strict 严格读取 / 严格 HH:MM 与布尔解析 / 事件快照 /
override_valid 兼容与失效 / set_override_plan_if_current 条件写 / 原子保存，
以及（在具备 NekroAgent 运行时的情况下）plugin._life_temp_rewrite 的快照写入与竞态丢弃。

不依赖数据库或模型；life_temp 相关用例可在任意 Python 3 环境单独运行：
    python -m unittest tests/test_life_temp.py -v
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parent.parent


def _load_life_temp():
    spec = importlib.util.spec_from_file_location("_life_temp_fix291", ROOT / "life_temp.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


LT = _load_life_temp()
CHAT = "onebot_v11-group_291"
DAY = "2026-12-20"


def make_event(**over):
    raw = {
        "id": "lt_test0001",
        "label": "饭局邀请",
        "date": DAY,
        "start": "19:00",
        "end": "20:30",
        "doing": "去赴约吃饭",
        "place": "食堂",
        "note": "",
        "kind": "meal",
        "enabled": True,
        "all_day": False,
        "status": "active",
    }
    raw.update(over)
    item, err = LT.validate_item(raw)
    assert not err, err
    return item


def doc_with(*events, **extra):
    doc = {"version": 1, "chat_key": CHAT, "items": [dict(x) for x in events]}
    doc.update(extra)
    return doc


def write_doc(tmp, doc):
    p = LT.path(Path(tmp), CHAT)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return p


def read_raw(tmp):
    return LT.path(Path(tmp), CHAT).read_bytes()


class TestStrictLoad(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_missing_file_returns_empty_doc(self):
        for fn in (LT.load, LT.load_strict):
            d = fn(self.dir, CHAT)
            self.assertEqual(d, {"version": 1, "chat_key": CHAT, "items": []})

    def test_load_tolerates_corruption_but_strict_raises(self):
        p = LT.path(self.dir, CHAT)
        p.parent.mkdir(parents=True, exist_ok=True)
        bad_payloads = [
            "{not-json",
            "[]",
            json.dumps({"chat_key": CHAT, "items": "bad"}),
            json.dumps({"chat_key": CHAT, "items": [1, 2]}),
            json.dumps({"chat_key": "other_chat", "items": []}),
            json.dumps({"items": []}),
        ]
        for raw in bad_payloads:
            with self.subTest(raw=raw):
                p.write_text(raw, encoding="utf-8")
                self.assertIsInstance(LT.load(self.dir, CHAT), dict)
                with self.assertRaises(ValueError):
                    LT.load_strict(self.dir, CHAT)
        # 非法 UTF-8 属于「读取失败」
        p.write_bytes(b"\xff\xfe\x00")
        self.assertEqual(LT.load(self.dir, CHAT).get("items"), [])
        with self.assertRaises(ValueError):
            LT.load_strict(self.dir, CHAT)

    def test_load_strict_normal_keeps_overrides(self):
        doc = doc_with(make_event(), overrides={DAY: {"summary": "x", "segments": []}})
        write_doc(self.dir, doc)
        got = LT.load_strict(self.dir, CHAT)
        self.assertEqual(got["chat_key"], CHAT)
        self.assertEqual(len(got["items"]), 1)
        self.assertEqual(got["overrides"][DAY]["summary"], "x")


class TestBoolAndTime(unittest.TestCase):
    def test_parse_bool_does_not_treat_false_string_as_true(self):
        for value in ("false", "False", " FALSE ", "0", "no", "off", 0):
            with self.subTest(value=value):
                self.assertFalse(LT.parse_bool(value, default=True))
        for value in ("true", "True", "1", "yes", "on", True, 1):
            with self.subTest(value=value):
                self.assertTrue(LT.parse_bool(value))
        self.assertFalse(LT.parse_bool(None, default=False))
        self.assertTrue(LT.parse_bool(None, default=True))
        self.assertFalse(LT.parse_bool("garbage", default=False))
        self.assertTrue(LT.parse_bool("garbage", default=True))

    def test_validate_item_bool_fields(self):
        ev, err = LT.validate_item({
            "doing": "在家休息", "date": DAY, "start": "09:00", "end": "10:00",
            "all_day": "false", "enabled": "false"})
        self.assertEqual(err, "")
        self.assertFalse(ev["all_day"])
        self.assertFalse(ev["enabled"])
        self.assertEqual((ev["start_min"], ev["end_min"]), (540, 600))
        ev, err = LT.validate_item({"doing": "全天", "date": DAY, "all_day": "true"})
        self.assertEqual(err, "")
        self.assertTrue(ev["all_day"])
        self.assertEqual((ev["start_min"], ev["end_min"]), (0, 1440))
        self.assertEqual((ev["start"], ev["end"]), ("00:00", "24:00"))
        ev, err = LT.validate_item({"doing": "默认启用", "date": DAY, "start": "08:00", "end": "09:00"})
        self.assertEqual(err, "")
        self.assertTrue(ev["enabled"])

    def test_strict_time_format(self):
        self.assertEqual(LT._hm("09:30"), 570)
        self.assertEqual(LT._hm("23:59"), 1439)
        self.assertIsNone(LT._hm("24:00"))
        self.assertEqual(LT._hm("24:00", allow_end=True), 1440)
        for bad in ("9:30", "09:5", "09:30:00", "09:30:", "09:30:00:00",
                    "24:01", "25:00", "09:60", "-1:00", "", None, 930):
            with self.subTest(bad=bad):
                self.assertIsNone(LT._hm(bad))
                self.assertIsNone(LT._hm(bad, allow_end=True))
        for start, end in (("09:30", "09:30"), ("09:30", "09:00"), ("24:00", "24:00")):
            ev, err = LT.validate_item({"doing": "x", "date": DAY, "start": start, "end": end})
            self.assertIsNone(ev)
            self.assertTrue(err)

    def test_normal_date_time_and_end_2400(self):
        ev = make_event()
        self.assertEqual(ev["date"], DAY)
        self.assertEqual(ev["start"], "19:00")
        self.assertEqual(ev["end"], "20:30")
        self.assertEqual((ev["start_min"], ev["end_min"]), (1140, 1230))
        ev, err = LT.validate_item({"doing": "跨到午夜", "date": DAY, "start": "23:00", "end": "24:00"})
        self.assertEqual(err, "")
        self.assertEqual((ev["start_min"], ev["end_min"]), (1380, 1440))
        for bad_day in ("2026-02-30", "2026-1-2", "2026/12/20", "20261220"):
            ev, err = LT.validate_item({"doing": "x", "date": bad_day, "start": "09:00", "end": "10:00"})
            self.assertIsNone(ev)
            self.assertIn("日期", err)


class TestSnapshotAndOverrideValid(unittest.TestCase):
    def test_snapshot_stable_and_sensitive(self):
        ev = make_event()
        snap = LT.event_snapshot(ev)
        self.assertEqual(snap, LT.event_snapshot(dict(ev)))
        self.assertEqual(len(snap), 64)
        # JSON 往返后快照仍稳定
        self.assertEqual(snap, LT.event_snapshot(json.loads(json.dumps(ev))))
        changes = {
            "id": "lt_other",
            "date": "2026-12-21",
            "start_min": 1141,
            "end_min": 1231,
            "all_day": True,
            "doing": "改去别处",
            "enabled": False,
            "status": "expired",
            "label": "别的标签",
            "place": "别处",
            "note": "有备注",
            "kind": "other",
        }
        for key, value in changes.items():
            with self.subTest(key=key):
                changed = dict(ev)
                changed[key] = value
                self.assertNotEqual(snap, LT.event_snapshot(changed))

    def test_override_valid_with_snapshot(self):
        ev = make_event()
        meta = {"event_id": ev["id"], "event_snapshot": LT.event_snapshot(ev)}
        doc = doc_with(ev, overrides={DAY: {"summary": "x", "segments": []}},
                       override_meta={DAY: dict(meta)})
        self.assertTrue(LT.override_valid(doc, DAY))
        # 同一天其他字段不变时仍有效；事件字段变了则失效
        for key, value in (("doing", "改了"), ("place", "别处"),
                           ("start_min", 1141), ("enabled", False),
                           ("status", "expired"), ("all_day", True)):
            with self.subTest(key=key):
                bad = json.loads(json.dumps(doc))
                bad["items"][0][key] = value
                self.assertFalse(LT.override_valid(bad, DAY))
        # 事件被删、日期挪走也失效
        removed = json.loads(json.dumps(doc))
        removed["items"] = []
        self.assertFalse(LT.override_valid(removed, DAY))
        moved = json.loads(json.dumps(doc))
        moved["items"][0]["date"] = "2026-12-21"
        self.assertFalse(LT.override_valid(moved, DAY))

    def test_override_valid_legacy_compat_and_all_day_rejected(self):
        ev = make_event()
        # 旧格式：override + 仅 event_id 的 meta（无快照）
        legacy_meta = doc_with(ev, overrides={DAY: {"summary": "x", "segments": []}},
                               override_meta={DAY: {"event_id": ev["id"]}})
        self.assertTrue(LT.override_valid(legacy_meta, DAY))
        # 旧数据没有 meta 也保持兼容
        legacy_no_meta = doc_with(ev, overrides={DAY: {"summary": "x", "segments": []}})
        self.assertTrue(LT.override_valid(legacy_no_meta, DAY))
        # 旧 meta 无快照，但所有者变成全天 -> 失效
        all_day = json.loads(json.dumps(legacy_meta))
        all_day["items"][0]["all_day"] = True
        self.assertFalse(LT.override_valid(all_day, DAY))
        # 旧 meta 无快照但事件停用/过期/跨天同样失效
        for key, value in (("enabled", False), ("status", "expired"),
                           ("date", "2026-12-21"), ("enabled", "false")):
            with self.subTest(key=key, value=value):
                bad = json.loads(json.dumps(legacy_meta))
                bad["items"][0][key] = value
                self.assertFalse(LT.override_valid(bad, DAY))
        # 旧 event_ids 列表形式也兼容
        legacy_ids = doc_with(ev, overrides={DAY: {"summary": "x", "segments": []}},
                              override_meta={DAY: {"event_ids": [ev["id"]]}})
        self.assertTrue(LT.override_valid(legacy_ids, DAY))
        # 没有 override 本身自然无效
        self.assertFalse(LT.override_valid(doc_with(ev), DAY))
        # meta 带快照却缺少属主 id：无法比对，按失效处理
        orphan = doc_with(ev, overrides={DAY: {"summary": "x", "segments": []}},
                          override_meta={DAY: {"event_snapshot": LT.event_snapshot(ev)}})
        self.assertFalse(LT.override_valid(orphan, DAY))


class TestConditionalWrite(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.ev = make_event()
        self.plan = {"summary": "新日程", "segments": [{"start": 1140, "end": 1230, "doing": "吃饭"}]}
        self.meta = {"event_id": self.ev["id"], "event_snapshot": LT.event_snapshot(self.ev),
                     "trigger_minute": 600, "target": "", "ev_kind": "meal", "at": 1}

    def _write(self, *events):
        return write_doc(self.dir, doc_with(*events))

    def test_write_lock_is_exposed_rlock(self):
        self.assertTrue(hasattr(LT, "WRITE_LOCK"))
        self.assertTrue(LT.WRITE_LOCK.acquire(blocking=False))
        LT.WRITE_LOCK.release()
        self.assertTrue(LT.WRITE_LOCK.acquire(blocking=False))
        LT.WRITE_LOCK.release()

    def test_conditional_write_success(self):
        self._write(self.ev)
        ok = LT.set_override_plan_if_current(
            self.dir, CHAT, DAY, self.ev, self.plan, meta=self.meta)
        self.assertTrue(ok)
        d = LT.load_strict(self.dir, CHAT)
        self.assertEqual(d["overrides"][DAY], self.plan)
        self.assertEqual(d["override_meta"][DAY]["event_snapshot"], LT.event_snapshot(self.ev))
        self.assertTrue(LT.override_valid(d, DAY))
        # 不留下临时文件
        names = [p.name for p in LT.path(self.dir, CHAT).parent.iterdir()]
        self.assertEqual(names, [LT.path(self.dir, CHAT).name])

    def test_conditional_write_fails_when_event_changed(self):
        self._write(self.ev)
        changed = dict(self.ev)
        changed["doing"] = "已被改成别的事"
        self._write(changed)
        before = read_raw(self.dir)
        ok = LT.set_override_plan_if_current(
            self.dir, CHAT, DAY, self.ev, self.plan, meta=self.meta)
        self.assertFalse(ok)
        self.assertEqual(read_raw(self.dir), before)
        self.assertNotIn(DAY, LT.load_strict(self.dir, CHAT).get("overrides") or {})

    def test_conditional_write_fails_for_missing_disabled_expired_allday_and_day(self):
        cases = {
            "missing": None,
            "disabled": dict(self.ev, enabled=False),
            "expired": dict(self.ev, status="expired"),
            "all_day": dict(self.ev, all_day=True, start="00:00", end="24:00",
                             start_min=0, end_min=1440),
        }
        for name, current in cases.items():
            with self.subTest(case=name):
                if current is None:
                    write_doc(self.dir, doc_with())
                    expected = self.ev
                else:
                    write_doc(self.dir, doc_with(current))
                    expected = current
                before = read_raw(self.dir)
                ok = LT.set_override_plan_if_current(
                    self.dir, CHAT, DAY, expected, self.plan, meta=self.meta)
                self.assertFalse(ok)
                self.assertEqual(read_raw(self.dir), before)
        # day 参数与事件日期不一致（事件快照一致但不能写错天）
        write_doc(self.dir, doc_with(self.ev))
        before = read_raw(self.dir)
        ok = LT.set_override_plan_if_current(
            self.dir, CHAT, "2026-12-21", self.ev, self.plan, meta=self.meta)
        self.assertFalse(ok)
        self.assertEqual(read_raw(self.dir), before)

    def test_conditional_write_fails_closed_on_corrupt_or_missing_file(self):
        p = LT.path(self.dir, CHAT)
        p.parent.mkdir(parents=True, exist_ok=True)
        # 文件不存在 -> load_strict 空文档 -> 事件不存在 -> 不写
        ok = LT.set_override_plan_if_current(
            self.dir, CHAT, DAY, self.ev, self.plan, meta=self.meta)
        self.assertFalse(ok)
        self.assertFalse(p.exists())
        # 损坏文件 -> 不覆盖
        for raw in ("{bad json", "[]", json.dumps({"chat_key": "other", "items": []}),
                    json.dumps({"chat_key": CHAT, "items": "bad"})):
            with self.subTest(raw=raw):
                p.write_text(raw, encoding="utf-8")
                before = read_raw(self.dir)
                ok = LT.set_override_plan_if_current(
                    self.dir, CHAT, DAY, self.ev, self.plan, meta=self.meta)
                self.assertFalse(ok)
                self.assertEqual(read_raw(self.dir), before)

    def test_conditional_write_returns_false_when_save_fails(self):
        self._write(self.ev)
        with mock.patch.object(LT, "save", return_value=False):
            ok = LT.set_override_plan_if_current(
                self.dir, CHAT, DAY, self.ev, self.plan, meta=self.meta)
        self.assertFalse(ok)
        d = LT.load_strict(self.dir, CHAT)
        self.assertNotIn(DAY, d.get("overrides") or {})

    def test_save_is_atomic_and_returns_bool(self):
        self.assertFalse(LT.save(self.dir, "", doc_with(self.ev)))
        self.assertFalse(LT.save(self.dir, CHAT, "not-a-dict"))  # type: ignore[arg-type]
        self.assertTrue(LT.save(self.dir, CHAT, doc_with(self.ev)))
        d = LT.load_strict(self.dir, CHAT)
        self.assertEqual(d["chat_key"], CHAT)
        self.assertEqual(d["version"], 1)
        self.assertEqual(len(d["items"]), 1)
        parent = LT.path(self.dir, CHAT).parent
        self.assertEqual(sorted(p.name for p in parent.iterdir()), [LT.path(self.dir, CHAT).name])


class TestPluginRewrite(unittest.TestCase):
    """plugin._life_temp_rewrite 的快照写入与竞态丢弃（需要 NekroAgent 运行时）。"""

    @classmethod
    def setUpClass(cls):
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from _bootstrap import load_plugin_module
            cls.plugin_mod = load_plugin_module()
        except Exception as exc:  # noqa: BLE001
            raise unittest.SkipTest(f"插件运行时不可用，跳过: {exc}")
        cls.lt = cls.plugin_mod.persona_life_temp

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.ev = make_event()
        self.lt.save(self.dir, CHAT, doc_with(self.ev))

    class _Plan:
        def to_json(self):
            return {"summary": "新日程", "segments": []}

    class _FakeEngine:
        on = True

        def __init__(self, during=None):
            self.during = during
            self.calls = 0

        async def rewrite_future_plan(self, date_key, event, base_plan=None):
            self.calls += 1
            if self.during is not None:
                self.during(date_key, event)
            return {"ok": True, "plan": TestPluginRewrite._Plan(),
                    "trigger_minute": 600, "target": "", "ev_kind": "meal"}

    def _run(self, engine, event=None):
        plugin_mod = self.plugin_mod
        fake_plugin = types.SimpleNamespace(
            get_plugin_data_dir=lambda: self.dir,
            logger=plugin_mod.plugin.logger,
        )
        with mock.patch.object(plugin_mod, "plugin", fake_plugin), \
                mock.patch.object(plugin_mod.persona_life, "engine", return_value=engine), \
                mock.patch.object(plugin_mod.persona_life_fixed, "load", return_value={}), \
                mock.patch.object(plugin_mod.persona_life_fixed, "blocks_for", return_value=[]):
            # 与旧测试共用当前事件循环；asyncio.run() 会把后续 test_mood 的循环置空。
            return asyncio.get_event_loop().run_until_complete(
                plugin_mod._life_temp_rewrite(CHAT, event or self.ev))

    def test_rewrite_writes_snapshot_in_meta(self):
        engine = self._FakeEngine()
        info = self._run(engine)
        self.assertTrue(info.get("ok"), info)
        self.assertTrue(info.get("saved"))
        d = self.lt.load_strict(self.dir, CHAT)
        meta = d["override_meta"][DAY]
        self.assertEqual(meta["event_snapshot"], self.lt.event_snapshot(self.ev))
        self.assertEqual(meta["event_id"], self.ev["id"])
        self.assertEqual(d["overrides"][DAY]["summary"], "新日程")
        self.assertTrue(self.lt.override_valid(d, DAY))

    def test_rewrite_discards_stale_override_after_concurrent_edit(self):
        lt = self.lt

        def mutate(_date_key, _event):
            cur = lt.load_strict(self.dir, CHAT)
            cur["items"][0]["doing"] = "并发改成别的事"
            self.assertTrue(lt.save(self.dir, CHAT, cur))

        engine = self._FakeEngine(during=mutate)
        info = self._run(engine)
        self.assertFalse(info.get("ok"), info)
        self.assertIn("事件已变化", info.get("skipped", ""))
        d = lt.load_strict(self.dir, CHAT)
        self.assertNotIn(DAY, d.get("overrides") or {})
        self.assertNotIn(DAY, d.get("override_meta") or {})

    def test_rewrite_reports_save_failure(self):
        lt = self.lt
        with mock.patch.object(lt, "save", return_value=False):
            info = self._run(self._FakeEngine())
        self.assertFalse(info.get("ok"), info)
        self.assertIn("保存失败", info.get("skipped", ""))

    def test_rewrite_discards_all_day_event_without_writing(self):
        all_day = make_event(all_day=True)
        self.lt.save(self.dir, CHAT, doc_with(all_day))
        engine = self._FakeEngine()
        info = self._run(engine, event=all_day)
        self.assertFalse(info.get("ok"), info)
        self.assertIn("事件已变化", info.get("skipped", ""))
        self.assertNotIn(DAY, self.lt.load_strict(self.dir, CHAT).get("overrides") or {})

    def test_manage_cancel_only_drops_owned_override(self):
        other = make_event(id="lt_other02", doing="另一件事")
        d = doc_with(
            self.ev, other,
            overrides={DAY: {"summary": "其他事件的日程", "segments": []}},
            override_meta={DAY: {
                "event_id": other["id"],
                "event_snapshot": self.lt.event_snapshot(other),
            }},
        )
        self.assertTrue(self.lt.save(self.dir, CHAT, d))
        plugin_mod = self.plugin_mod
        fake_plugin = types.SimpleNamespace(
            get_plugin_data_dir=lambda: self.dir,
            logger=plugin_mod.plugin.logger,
        )
        ctx = types.SimpleNamespace(chat_key=CHAT)
        with mock.patch.object(plugin_mod, "plugin", fake_plugin), \
                mock.patch.object(plugin_mod.persona_life, "is_on", return_value=True), \
                mock.patch.object(plugin_mod, "_life_sync_channel", new=mock.AsyncMock(return_value={})):
            result = asyncio.get_event_loop().run_until_complete(
                plugin_mod.manage_life_temp(ctx, "cancel", id=self.ev["id"]))
            self.assertIn("已删除", result)
            cur = self.lt.load_strict(self.dir, CHAT)
            self.assertEqual([x["id"] for x in cur["items"]], [other["id"]])
            self.assertIn(DAY, cur.get("overrides") or {}, "不能误删其他事件的 override")
            result = asyncio.get_event_loop().run_until_complete(
                plugin_mod.manage_life_temp(ctx, "cancel", id=other["id"]))
            self.assertIn("已删除", result)
            cur = self.lt.load_strict(self.dir, CHAT)
            self.assertNotIn(DAY, cur.get("overrides") or {})


if __name__ == "__main__":
    unittest.main()
