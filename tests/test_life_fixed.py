"""固定式日程（life_fixed.py）的回归测试：严格读取 / 时间与 id 校验 / 写锁 / 保存 / 区块与当前时段。

不依赖 NekroAgent 运行时，可直接在插件目录运行：
    python -m unittest discover -s tests -p "test_life_fixed.py" -v
    python tests/test_life_fixed.py -v
"""
from __future__ import annotations

import importlib.util
import json
import tempfile
import threading
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

PLUGIN_DIR = Path(__file__).resolve().parent.parent


def _import_life_fixed():
    spec = importlib.util.spec_from_file_location("life_fixed_under_test", PLUGIN_DIR / "life_fixed.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


FX = _import_life_fixed()


def _raw(**over):
    raw = {
        "label": "共鸣理论课",
        "weekdays": [0, 2, 4],
        "start": "09:00",
        "end": "11:30",
        "doing": "在星炬学院上共鸣理论课",
        "place": "教室",
        "mood": 5,
    }
    raw.update(over)
    return raw


def _item(**over):
    item, err = FX.validate_item(_raw(**over))
    if err or item is None:
        raise AssertionError(f"测试数据不合法: {err}")
    return item


def _modes(fixed_weekdays=()):
    """文档里的星期模式：给定星期几为 fixed，其余 auto。"""
    fixed = set(int(x) for x in fixed_weekdays)
    return {str(w): ("fixed" if w in fixed else "auto") for w in range(7)}


class _TempDirCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = Path(self._tmp.name)
        self.file = FX.path(self.data_dir)

    def _write(self, text):
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.file.write_text(text, encoding="utf-8")

    def _write_bytes(self, data):
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.file.write_bytes(data)


class TestLoadRuntimeTolerance(_TempDirCase):
    """load() 保留运行时容错：任何损坏都回落为空文档，不抛异常。"""

    def test_missing_file_returns_empty_doc(self):
        self.assertEqual(FX.load(self.data_dir),
                         {"version": 1, "items": [], "weekday_modes": _modes()})

    def test_corrupt_json_falls_back_to_empty_doc(self):
        self._write("{not json")
        self.assertEqual(FX.load(self.data_dir),
                         {"version": 1, "items": [], "weekday_modes": _modes()})

    def test_bad_root_falls_back_to_empty_doc(self):
        for text in ("[]", '"x"', "1", "null"):
            with self.subTest(text=text):
                self._write(text)
                self.assertEqual(FX.load(self.data_dir),
                                 {"version": 1, "items": [], "weekday_modes": _modes()})

    def test_bad_items_is_coerced_to_empty_list(self):
        self._write(json.dumps({"version": 3, "items": {"a": 1}}))
        d = FX.load(self.data_dir)
        self.assertEqual(d, {"version": 3, "items": [], "weekday_modes": _modes()})

    def test_bad_utf8_falls_back_to_empty_doc(self):
        self._write_bytes(b"\xff\xfe\x00")
        self.assertEqual(FX.load(self.data_dir),
                         {"version": 1, "items": [], "weekday_modes": _modes()})

    def test_valid_doc_round_trips(self):
        doc = {
            "version": 1,
            "items": [
                {
                    "id": "fx_0123abcd",
                    "label": "共鸣理论课",
                    "weekdays": [0, 2, 4],
                    "start": "09:00",
                    "end": "11:30",
                    "start_min": 540,
                    "end_min": 690,
                    "doing": "在星炬学院上共鸣理论课",
                    "place": "教室",
                    "mood": 5,
                    "enabled": True,
                }
            ],
        }
        self._write(json.dumps(doc, ensure_ascii=False))
        expected = dict(doc, weekday_modes=_modes([0, 2, 4]))
        self.assertEqual(FX.load(self.data_dir), expected)


class TestLoadStrict(_TempDirCase):
    """load_strict() 供 WebUI fail closed：不存在=空文档，损坏=ValueError。"""

    def test_missing_file_returns_empty_doc(self):
        self.assertEqual(FX.load_strict(self.data_dir),
                         {"version": 1, "items": [], "weekday_modes": _modes()})

    def test_valid_doc_is_returned(self):
        doc = {
            "version": 1,
            "items": [{"id": "fx_0123abcd", "doing": "自习", "weekdays": [0], "start": "09:00", "end": "10:00"}],
        }
        self._write(json.dumps(doc, ensure_ascii=False))
        self.assertEqual(FX.load_strict(self.data_dir), dict(doc, weekday_modes=_modes([0])))

    def test_missing_version_and_items_use_defaults(self):
        self._write("{}")
        self.assertEqual(FX.load_strict(self.data_dir),
                         {"version": 1, "items": [], "weekday_modes": _modes()})
        self._write(json.dumps({"version": 2}))
        self.assertEqual(FX.load_strict(self.data_dir),
                         {"version": 2, "items": [], "weekday_modes": _modes()})

    def test_corrupt_json_raises_value_error(self):
        for text in ("", "{", "[1, 2]", "{\"items\": [}", "not json"):
            with self.subTest(text=text):
                self._write(text)
                with self.assertRaises(ValueError):
                    FX.load_strict(self.data_dir)

    def test_bad_root_raises_value_error(self):
        for text in ("[]", '"x"', "1", "null", "true"):
            with self.subTest(text=text):
                self._write(text)
                with self.assertRaises(ValueError):
                    FX.load_strict(self.data_dir)

    def test_bad_items_raises_value_error(self):
        for data in ({"items": {}}, {"items": 1}, {"items": "x"}, {"items": [1]}, {"items": [None]}, {"items": [{"a": 1}, "x"]}):
            with self.subTest(data=data):
                self._write(json.dumps(data))
                with self.assertRaises(ValueError):
                    FX.load_strict(self.data_dir)

    def test_bad_utf8_raises_value_error(self):
        self._write_bytes(b"\xff\xfe\x00")
        with self.assertRaises(ValueError):
            FX.load_strict(self.data_dir)

    def test_unreadable_path_raises_value_error(self):
        self.file.mkdir(parents=True, exist_ok=True)
        with self.assertRaises(ValueError):
            FX.load_strict(self.data_dir)


class TestTimeValidation(unittest.TestCase):
    def test_hm_accepts_normal_times(self):
        self.assertEqual(FX._hm("00:00"), 0)
        self.assertEqual(FX._hm("09:30"), 570)
        self.assertEqual(FX._hm("23:59"), 1439)

    def test_hm_rejects_non_strict_formats(self):
        for bad in ("", "9:00", "09:0", "09:00:00", "0900", "09-00", " 09:00", "09:00 ", "09:60", "25:00", "24:00", "24:01", "-1:00", "09:0a", None, 900):
            with self.subTest(bad=bad):
                self.assertIsNone(FX._hm(bad))

    def test_hm_allows_24_00_only_as_end_boundary(self):
        self.assertEqual(FX._hm("24:00", allow_end=True), 1440)
        self.assertEqual(FX._hm("24:00", True), 1440)
        self.assertEqual(FX._hm("23:59", allow_end=True), 1439)
        self.assertEqual(FX._hm("09:00", allow_end=True), 540)
        for bad in ("24:01", "24:30", "24:59", "24:60", "24:0", "24:00:00", "2400", " 24:00", "24:00 "):
            with self.subTest(bad=bad):
                self.assertIsNone(FX._hm(bad, allow_end=True))

    def test_validate_accepts_boundary_times(self):
        cases = [
            ("00:00", "00:01"),
            ("00:00", "23:59"),
            ("09:00", "24:00"),
            ("23:59", "24:00"),
            ("09:30", "09:31"),
            ("12:00", "23:59"),
        ]
        for start, end in cases:
            with self.subTest(start=start, end=end):
                item, err = FX.validate_item(_raw(start=start, end=end))
                self.assertEqual(err, "")
                self.assertIsNotNone(item)
                self.assertEqual(item["start"], start)
                self.assertEqual(item["end"], end)
                self.assertEqual(item["start_min"], FX._hm(start))
                self.assertEqual(item["end_min"], FX._hm(end, allow_end=True))
                self.assertGreater(item["end_min"], item["start_min"])

    def test_validate_rejects_bad_start(self):
        for bad in ("", "9:00", "09:0", "09:00:00", "09:00:00:00", "0900", " 09:00", "09:00 ", "09:60", "25:00", "24:00", "24:01", "24:59", "-1:00", None, 900):
            with self.subTest(bad=bad):
                item, err = FX.validate_item(_raw(start=bad))
                self.assertIsNone(item)
                self.assertEqual(err, "时间格式必须是 HH:MM")

    def test_validate_rejects_bad_end(self):
        for bad in ("", "9:00", "11:3", "11:30:00", "11:30:00:00", "1130", " 11:30", "11:30 ", "11:60", "25:00", "24:01", "24:30", "24:59", "24:0", "24:60", None, 1130):
            with self.subTest(bad=bad):
                item, err = FX.validate_item(_raw(end=bad))
                self.assertIsNone(item)
                self.assertEqual(err, "时间格式必须是 HH:MM")

    def test_validate_rejects_end_not_after_start(self):
        for start, end in (("10:00", "10:00"), ("10:01", "10:00"), ("09:00", "08:59"), ("12:00", "11:59"), ("23:00", "22:59")):
            with self.subTest(start=start, end=end):
                item, err = FX.validate_item(_raw(start=start, end=end))
                self.assertIsNone(item)
                self.assertEqual(err, "结束时间必须晚于开始时间")


class TestValidId(unittest.TestCase):
    def test_valid_ids(self):
        for value in ("", "fx_00000000", "fx_0123abcd", "fx_deadbeef", "fx_ffffffff"):
            with self.subTest(value=value):
                self.assertTrue(FX.valid_id(value))

    def test_invalid_ids(self):
        for value in (
            "fx_",
            "fx_1234abc",
            "fx_1234abcde",
            "fx_1234ABCd",
            "FX_1234abcd",
            "fx-1234abcd",
            "fx_1234abcg",
            " fx_1234abcd",
            "fx_1234abcd ",
            "fx_12345678\n",
            "custom",
            "fx_1234567",
            None,
            123,
            b"fx_0123abcd",
            ["fx_0123abcd"],
        ):
            with self.subTest(value=value):
                self.assertFalse(FX.valid_id(value))


class TestWriteLock(unittest.TestCase):
    def test_write_lock_is_reentrant_rlock(self):
        self.assertIsInstance(FX.WRITE_LOCK, type(threading.RLock()))
        with FX.WRITE_LOCK:
            with FX.WRITE_LOCK:
                self.assertTrue(FX.WRITE_LOCK.acquire(blocking=False))
                FX.WRITE_LOCK.release()

    def test_write_lock_excludes_other_threads(self):
        results = []
        release = threading.Event()
        acquired = threading.Event()

        def worker():
            ok = FX.WRITE_LOCK.acquire(blocking=False)
            results.append(ok)
            if ok:
                FX.WRITE_LOCK.release()
            acquired.set()

        with FX.WRITE_LOCK:
            t = threading.Thread(target=worker)
            t.start()
            acquired.wait(2)
            t.join(2)
            release.set()
        self.assertEqual(results, [False])


class TestSave(_TempDirCase):
    def test_save_success_replaces_atomically_and_returns_bool(self):
        doc = {"version": 1, "items": [{"id": "fx_0123abcd", "doing": "自习"}]}
        result = FX.save(self.data_dir, doc)
        self.assertIs(result, True)
        self.assertEqual(FX.load_strict(self.data_dir), dict(doc, weekday_modes=_modes()))
        self.assertFalse(self.file.with_suffix(".tmp").exists())

        doc2 = {"version": 1, "items": []}
        self.assertIs(FX.save(self.data_dir, doc2), True)
        self.assertEqual(FX.load_strict(self.data_dir), dict(doc2, weekday_modes=_modes()))
        self.assertFalse(self.file.with_suffix(".tmp").exists())

    def test_save_serialization_failure_returns_false_and_keeps_old_file(self):
        old = {"version": 1, "items": [{"id": "fx_0123abcd", "doing": "旧"}]}
        self.assertIs(FX.save(self.data_dir, old), True)
        bad = {"version": 1, "items": [], "boom": object()}
        self.assertIs(FX.save(self.data_dir, bad), False)
        self.assertEqual(FX.load_strict(self.data_dir), dict(old, weekday_modes=_modes()))

    def test_save_replace_failure_returns_false_and_keeps_old_file(self):
        old = {"version": 1, "items": [{"id": "fx_0123abcd", "doing": "旧"}]}
        self.assertIs(FX.save(self.data_dir, old), True)
        with mock.patch.object(Path, "replace", side_effect=OSError("boom")):
            self.assertIs(FX.save(self.data_dir, {"version": 1, "items": []}), False)
        self.assertEqual(FX.load_strict(self.data_dir), dict(old, weekday_modes=_modes()))

    def test_save_directory_failure_returns_false_without_raising(self):
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            (data_dir / "backgrounds").write_text("not a dir", encoding="utf-8")
            self.assertIs(FX.save(data_dir, {"version": 1, "items": []}), False)


class TestValidateItemContract(unittest.TestCase):
    def test_full_item_normalization_and_default_enabled(self):
        raw = _raw(
            id="fx_0123abcd",
            label="  共鸣理论课  ",
            weekdays=[4, 0, 2, 2, 9, -1, "x"],
            start="09:00",
            end="11:30",
            doing="  在星炬学院上共鸣理论课  ",
            place="  教室  ",
            mood="5",
        )
        item, err = FX.validate_item(raw)
        self.assertEqual(err, "")
        self.assertEqual(
            item,
            {
                "id": "fx_0123abcd",
                "label": "共鸣理论课",
                "weekdays": [0, 2, 4],
                "start": "09:00",
                "end": "11:30",
                "start_min": 540,
                "end_min": 690,
                "doing": "在星炬学院上共鸣理论课",
                "place": "教室",
                "mood": 5,
                "enabled": True,
            },
        )

    def test_enabled_defaults_true_and_explicit_false_is_kept(self):
        item, err = FX.validate_item(_raw())
        self.assertEqual(err, "")
        self.assertIs(item["enabled"], True)
        item, err = FX.validate_item(_raw(enabled=True))
        self.assertIs(item["enabled"], True)
        item, err = FX.validate_item(_raw(enabled=False))
        self.assertIs(item["enabled"], False)

    def test_mood_normalization(self):
        cases = [
            (None, None),
            ("", None),
            (5, 5),
            ("5", 5),
            (100, 40),
            (-100, -40),
            (0, 0),
            ("bad", None),
        ]
        for mood, expected in cases:
            with self.subTest(mood=mood):
                item, err = FX.validate_item(_raw(mood=mood))
                self.assertEqual(err, "")
                self.assertEqual(item["mood"], expected)

    def test_label_falls_back_to_doing_prefix(self):
        item, err = FX.validate_item(_raw(label="", doing="0123456789abcdefXYZ"))
        self.assertEqual(err, "")
        self.assertEqual(item["label"], "0123456789abcdef")

    def test_doing_required(self):
        for doing in ("", "   ", None):
            with self.subTest(doing=doing):
                item, err = FX.validate_item(_raw(doing=doing))
                self.assertIsNone(item)
                self.assertEqual(err, "「在做什么」不能为空")

    def test_weekdays_required(self):
        for weekdays in ([], None, [7, -1, "x"], "abc"):
            with self.subTest(weekdays=weekdays):
                item, err = FX.validate_item(_raw(weekdays=weekdays))
                self.assertIsNone(item)
                self.assertEqual(err, "至少选一个星期几")

    def test_non_dict_raw_is_rejected(self):
        for raw in (None, [], "x"):
            with self.subTest(raw=raw):
                item, err = FX.validate_item(raw)
                self.assertIsNone(item)
                self.assertEqual(err, "条目必须是对象")

    def test_generated_id_matches_valid_id(self):
        for i in range(3):
            with self.subTest(i=i):
                item, err = FX.validate_item(_raw(doing=f"自习{i}", id=""))
                self.assertEqual(err, "")
                self.assertTrue(FX.valid_id(item["id"]))
                self.assertRegex(item["id"], r"^fx_[0-9a-f]{8}$")


class TestBlocksAndRender(unittest.TestCase):
    def test_blocks_for_filters_enabled_and_weekday_then_sorts(self):
        a = _item(doing="A", start="09:00", end="11:30", weekdays=[0, 2])
        b = _item(doing="B", start="10:00", end="12:00", weekdays=[0])
        off = _item(doing="off", start="08:00", end="09:00", weekdays=[0], enabled=False)
        tue = _item(doing="tue", start="08:00", end="09:00", weekdays=[1])
        d = {"version": 1, "items": [b, a, off, tue]}
        monday = date(2024, 1, 1)
        self.assertEqual(monday.weekday(), 0)
        self.assertEqual([x["doing"] for x in FX.blocks_for(d, monday)], ["A", "B"])
        self.assertEqual([x["doing"] for x in FX.blocks_for(d, date(2024, 1, 2))], ["tue"])
        self.assertEqual([x["doing"] for x in FX.blocks_for(d, date(2024, 1, 3))], ["A"])
        self.assertTrue(FX.has_any(d, monday))
        self.assertFalse(FX.has_any({"version": 1, "items": []}, monday))

    def test_current_blocks_start_inclusive_end_exclusive_and_overlaps(self):
        a = _item(doing="A", start="09:00", end="11:30", weekdays=[0])
        b = _item(doing="B", start="10:00", end="12:00", weekdays=[0])
        c = _item(doing="C", start="12:00", end="13:00", weekdays=[0])
        items = [a, b, c]
        cases = [
            (datetime(2024, 1, 1, 8, 59), []),
            (datetime(2024, 1, 1, 9, 0), ["A"]),
            (datetime(2024, 1, 1, 10, 0), ["A", "B"]),
            (datetime(2024, 1, 1, 11, 29), ["A", "B"]),
            (datetime(2024, 1, 1, 11, 30), ["B"]),
            (datetime(2024, 1, 1, 12, 0), ["C"]),
            (datetime(2024, 1, 1, 13, 0), []),
        ]
        for now, expected in cases:
            with self.subTest(now=now):
                self.assertEqual([x["doing"] for x in FX.current_blocks(items, now)], expected)

    def test_current_blocks_accepts_24_00_as_end_boundary(self):
        late = _item(doing="late", start="23:00", end="24:00", weekdays=[0])
        self.assertEqual(late["end"], "24:00")
        self.assertEqual(late["end_min"], 1440)
        self.assertEqual([x["doing"] for x in FX.current_blocks([late], datetime(2024, 1, 1, 23, 0))], ["late"])
        self.assertEqual([x["doing"] for x in FX.current_blocks([late], datetime(2024, 1, 1, 23, 59))], ["late"])
        self.assertEqual(FX.current_blocks([late], datetime(2024, 1, 1, 0, 0)), [])

    def test_render_block(self):
        self.assertEqual(FX.render_block([]), "")
        a = _item(doing="在星炬学院上共鸣理论课", place="教室", start="09:00", end="11:30")
        b = _item(doing="自习", place="", start="10:00", end="12:00")
        self.assertEqual(
            FX.render_block([a, b]),
            "\n".join(
                [
                    "## 现在这个时段",
                    "- 此刻：在星炬学院上共鸣理论课，在教室（09:00-11:30）",
                    "- 此刻：自习（10:00-12:00）",
                ]
            ),
        )


if __name__ == "__main__":
    unittest.main()


class TestWeekdayModes(_TempDirCase):
    """weekday_modes：auto（自然生成）/ fixed（整天固定，未填即空）。"""

    def test_missing_field_migrates_from_items(self):
        doc = {"version": 1, "items": [
            {"id": "fx_0123abcd", "doing": "自习", "weekdays": [0, 3], "enabled": True},
            {"id": "fx_89abcdef", "doing": "旧区块", "weekdays": [5], "enabled": False},
        ]}
        self._write(json.dumps(doc, ensure_ascii=False))
        d = FX.load(self.data_dir)
        self.assertEqual(d["weekday_modes"], _modes([0, 3]))
        self.assertTrue(FX.is_fixed_day(d, date(2026, 12, 21)))   # 周一
        self.assertFalse(FX.is_fixed_day(d, date(2026, 12, 22)))  # 周二

    def test_explicit_auto_ignores_blocks(self):
        doc = {"version": 1, "weekday_modes": _modes(), "items": [
            {"id": "fx_0123abcd", "doing": "自习", "weekdays": [0], "enabled": True}]}
        self._write(json.dumps(doc, ensure_ascii=False))
        d = FX.load_strict(self.data_dir)
        self.assertFalse(FX.is_fixed_day(d, date(2026, 12, 21)))
        self.assertEqual(FX.mode_for(d, date(2026, 12, 21)), "auto")

    def test_set_mode_persists_and_normalizes(self):
        doc = {"version": 1, "items": []}
        self._write(json.dumps(doc, ensure_ascii=False))
        d = FX.load_strict(self.data_dir)
        modes = FX.set_mode(d, 2, "fixed")
        self.assertEqual(modes["2"], "fixed")
        self.assertEqual(sorted(modes), [str(w) for w in range(7)])
        self.assertTrue(FX.save(self.data_dir, d))
        again = FX.load_strict(self.data_dir)
        self.assertEqual(FX.mode_for(again, date(2026, 12, 23)), "fixed")

    def test_set_mode_rejects_bad_input(self):
        d = {"version": 1, "items": []}
        with self.assertRaises(ValueError):
            FX.set_mode(d, 0, "weird")
        with self.assertRaises(ValueError):
            FX.set_mode(d, 7, "auto")
