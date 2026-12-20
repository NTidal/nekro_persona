"""日程 API 修复的静态契约测试 + 路由级单测（不依赖 NekroAgent 运行时）。

覆盖：
- webui.py 保持 LF；
- 固定日程 / 临时事件路由使用 load_strict、WRITE_LOCK、save 失败处理；
- 临时事件新建字段白名单、toggle 严格 bool、override_date、账号过滤顺序；
- 通过注入极简 fastapi/plugin 替身直接调用 build_router 注册的路由函数。

运行：
    python -m unittest tests.test_schedule_routes_static -v
"""
from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import re
import sys
import tempfile
import types
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
WEBUI = ROOT / "webui.py"
PKG = "_schedule_routes_test_pkg"


class _FakeHTTPException(Exception):
    def __init__(self, status_code: int = 500, detail: str = ""):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class _FakeAPIRouter:
    def __init__(self):
        self.routes = {}

    def _register(self, method: str, path: str):
        def _deco(fn):
            self.routes[(method, path)] = fn
            return fn
        return _deco

    def get(self, path: str, **kwargs):
        return self._register("GET", path)

    def post(self, path: str, **kwargs):
        return self._register("POST", path)


class _FakeResponse:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs


class _FakeLogger:
    def debug(self, *args, **kwargs): pass
    def info(self, *args, **kwargs): pass
    def warning(self, *args, **kwargs): pass
    def exception(self, *args, **kwargs): pass


class _FakeRequest:
    def __init__(self, body=None, query=None, headers=None):
        self._body = {} if body is None else body
        self.query_params = query or {}
        self.headers = headers if headers is not None else {"X-WebUI-Key": "test-key"}

    async def json(self):
        return self._body


def _source_tree():
    return ast.parse(WEBUI.read_text(encoding="utf-8"))


def _func_source(tree, name: str) -> str:
    text = WEBUI.read_text(encoding="utf-8")
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name:
            return ast.get_source_segment(text, node) or ""
    raise AssertionError(f"未找到路由函数 {name}")


class ScheduleRoutesStaticTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tree = _source_tree()
        cls.src = WEBUI.read_text(encoding="utf-8")

    def test_webui_is_lf(self):
        raw = WEBUI.read_bytes()
        self.assertNotIn(b"\r\n", raw)
        self.assertNotIn(b"\r", raw)

    def test_fixed_routes_contracts(self):
        get_src = _func_source(self.tree, "api_life_fixed_get")
        post_src = _func_source(self.tree, "api_life_fixed_post")
        self.assertIn("_fx.load_strict(", get_src)
        self.assertNotIn("_fx.load(", get_src)
        self.assertIn("_fx.load_strict(", post_src)
        self.assertNotIn("_fx.load(", post_src)
        self.assertIn("with _fx.WRITE_LOCK:", post_src)
        self.assertIn("_fx.valid_id(", post_src)
        self.assertIn("if not _fx.save(", post_src)
        self.assertIn("没找到该条目", post_src)
        self.assertIn("保存失败", post_src)
        # 非空 id 找不到必须报错，不能走 append 复活
        self.assertIn("if raw_id and existing is None:", post_src)
        # 编辑时未显式 enabled 保留旧值
        self.assertIn('if existing is not None and "enabled" not in raw_item:', post_src)
        self.assertIn('raw_item["enabled"] = existing.get("enabled", True)', post_src)

    def test_temp_routes_contracts(self):
        get_src = _func_source(self.tree, "api_life_temp_get")
        post_src = _func_source(self.tree, "api_life_temp_post")
        self.assertIn("_lt.load_strict(", get_src)
        self.assertNotIn("_lt.load(", get_src)
        self.assertIn("_lt.load_strict(", post_src)
        self.assertNotIn("_lt.load(", post_src)
        self.assertIn("_life_sync_channel", post_src)
        self.assertIn("with _lt.WRITE_LOCK:", post_src)
        self.assertIn("_lt.event_snapshot(", post_src)
        self.assertIn("if not _lt.save(", post_src)
        self.assertEqual(post_src.count("if not _lt.save("), 3)
        self.assertIn('type(body.get("enabled")) is not bool', post_src)
        self.assertIn('raw_id and existing is None', post_src)
        # fail-closed 顺序：先 load_strict 验证，再 await 同步，再重新 load_strict
        for src in (get_src, post_src):
            self.assertLess(src.index("_lt.load_strict("),
                            src.index("_life_sync_channel"))
        self.assertGreaterEqual(get_src.count("_lt.load_strict("), 2)

        # 新建只接受前端可编辑字段：提取字典推导式的字段白名单
        editable = None
        for node in ast.walk(ast.parse(post_src)):
            if isinstance(node, ast.DictComp):
                for gen in node.generators:
                    if isinstance(gen.iter, ast.Tuple):
                        vals = {e.value for e in gen.iter.elts
                                if isinstance(e, ast.Constant) and isinstance(e.value, str)}
                        if "all_day" in vals and "source" not in vals:
                            editable = vals
        expected = {"id", "doing", "label", "place", "date",
                    "start", "end", "note", "kind", "all_day"}
        self.assertEqual(editable, expected)

    def test_no_await_under_write_lock(self):
        names = ("api_life_fixed_post", "api_life_temp_post")
        for name in names:
            fn = next(n for n in ast.walk(self.tree)
                      if isinstance(n, ast.AsyncFunctionDef) and n.name == name)
            for node in ast.walk(fn):
                if not isinstance(node, ast.With):
                    continue
                is_lock = any(
                    isinstance(it.context_expr, ast.Attribute)
                    and it.context_expr.attr == "WRITE_LOCK"
                    for it in node.items
                )
                if not is_lock:
                    continue
                awaits = [n for stmt in node.body for n in ast.walk(stmt)
                          if isinstance(n, ast.Await)]
                self.assertFalse(awaits, f"{name} 在 WRITE_LOCK 内 await 了")

    def test_temp_get_override_date(self):
        get_src = _func_source(self.tree, "api_life_temp_get")
        self.assertIn("override_date", get_src)
        self.assertIn("%Y-%m-%d", get_src)
        self.assertIn('"override_date": override_date', get_src)
        self.assertIn("_lt.override_valid(d, override_date)", get_src)
        self.assertIn('.get(override_date)', get_src)
        self.assertIn('"override":', get_src)
        self.assertIn('"override_meta":', get_src)

    def test_temp_chats_scope_before_top24(self):
        src = _func_source(self.tree, "api_life_temp_chats")
        self.assertIn("fields_map", src)
        self.assertIn('"account_key" in fields_map', src)
        self.assertIn("Q(account_key=acct)", src)
        self.assertIn("DBChatMessage.all()", src)
        self.assertIn("_row_in_scope(r)", src)
        self.assertIn("_route_chat_scope_ok", src)
        self.assertLess(src.index("_row_in_scope(r)"), src.index("most_common(24)"))
        # 无后缀历史键的兼容可见性：不能按 owner 硬隐藏
        self.assertIn("return _route_chat_scope_ok", src)

    def test_life_pack_save_has_persona_pack_and_path(self):
        src = _func_source(self.tree, "api_life_pack_save")
        self.assertIn('"path": str(path)', src)
        self.assertIn('"persona_pack": _life._read_life_json().get("persona_pack") or {}', src)
        self.assertGreaterEqual(src.count('"path":'), 2)


class ScheduleRoutesBehaviorTests(unittest.TestCase):
    """用替身加载 webui.build_router，直接调用路由处理函数验证关键修复。"""

    @classmethod
    def setUpClass(cls):
        cls._saved = {}
        for name in ("fastapi", "fastapi.responses", PKG, PKG + ".plugin",
                     PKG + ".life_fixed", PKG + ".life_temp", PKG + ".card",
                     PKG + ".webui"):
            cls._saved[name] = sys.modules.get(name)

        fastapi = types.ModuleType("fastapi")
        fastapi.APIRouter = _FakeAPIRouter
        fastapi.HTTPException = _FakeHTTPException
        fastapi.Request = object
        responses = types.ModuleType("fastapi.responses")
        responses.HTMLResponse = _FakeResponse
        responses.Response = _FakeResponse
        fastapi.responses = responses
        sys.modules["fastapi"] = fastapi
        sys.modules["fastapi.responses"] = responses

        pkg = types.ModuleType(PKG)
        pkg.__path__ = [str(ROOT)]
        sys.modules[PKG] = pkg

        def load_sub(name):
            spec = importlib.util.spec_from_file_location(PKG + "." + name, ROOT / f"{name}.py")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[PKG + "." + name] = mod
            setattr(pkg, name, mod)
            spec.loader.exec_module(mod)
            return mod

        cls.life_fixed = load_sub("life_fixed")
        cls.life_temp = load_sub("life_temp")

        # build_router 末尾会局部 import card；本测试不触碰卡片渲染，只需模块可导入。
        class _AnyStub:
            def __init__(self, *a, **k):
                pass

            def __call__(self, *a, **k):
                return _AnyStub()

            def __getattr__(self, name):
                return _AnyStub()

            def __iter__(self):
                return iter(())

            def __getitem__(self, key):
                return _AnyStub()

        card_mod = types.ModuleType(PKG + ".card")
        card_mod.__getattr__ = lambda name: _AnyStub()
        sys.modules[PKG + ".card"] = card_mod
        pkg.card = card_mod

        cls.sync_calls = []
        cls.rewrite_calls = []
        plugin_mod = types.ModuleType(PKG + ".plugin")

        async def _sync(chat_key):
            cls.sync_calls.append(chat_key)
            return {"changed": False}

        async def _rewrite(chat_key, item):
            cls.rewrite_calls.append((chat_key, dict(item)))
            return {"ok": True}

        plugin_mod._life_sync_channel = _sync
        plugin_mod._life_temp_rewrite = _rewrite
        sys.modules[PKG + ".plugin"] = plugin_mod
        pkg.plugin = plugin_mod

        spec = importlib.util.spec_from_file_location(PKG + ".webui", WEBUI)
        web = importlib.util.module_from_spec(spec)
        sys.modules[PKG + ".webui"] = web
        spec.loader.exec_module(web)
        cls.web = web

        cls.plugin = SimpleNamespace(
            key="nekro_persona",
            data_dir=Path(tempfile.gettempdir()),
            logger=_FakeLogger(),
            get_plugin_data_dir=lambda: cls.plugin.data_dir,
        )
        cls.config = SimpleNamespace(WEBUI_ACCESS_KEY="test-key")
        cls.helpers = {
            "account_key": lambda: "",
            "chat_key_account": lambda _k: "",
        }
        memory = SimpleNamespace(bg_dir=lambda: str(cls.plugin.data_dir / "backgrounds"))
        cls.router = web.build_router(cls.plugin, cls.config, memory, cls.helpers)
        cls.handlers = cls.router.routes

    @classmethod
    def tearDownClass(cls):
        for name, old in cls._saved.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        type(self).plugin.data_dir = self.data_dir
        type(self).sync_calls.clear()
        type(self).rewrite_calls.clear()
        self.helpers = type(self).helpers
        self.helpers["account_key"] = lambda: ""
        self.helpers["chat_key_account"] = lambda _k: ""

    def tearDown(self):
        self._tmp.cleanup()

    def call(self, method: str, path: str, body=None, query=None):
        handler = self.handlers[(method, path)]
        req = _FakeRequest(body=body, query=query)
        # 不用 asyncio.run()，避免全量 discover 时清空后续旧测试的当前事件循环。
        return asyncio.get_event_loop().run_until_complete(handler(req))

    def fixed_body(self, **over):
        item = {
            "id": "", "doing": "上共鸣理论课", "label": "课程", "place": "教室",
            "start": "09:00", "end": "11:00", "weekdays": [0], "mood": None,
        }
        item.update(over)
        return {"item": item}

    def temp_body(self, ck, **over):
        item = {
            "id": "", "doing": "吃饭", "label": "饭局", "place": "食堂",
            "date": "2030-01-02", "start": "19:00", "end": "20:30",
            "note": "", "kind": "meal", "all_day": False,
        }
        item.update(over)
        return {"chat_key": ck, "item": item}

    def fixed_path(self):
        return self.data_dir / "backgrounds" / "life_fixed.json"

    # ---------------- 固定日程 ----------------

    def test_fixed_strict_load_and_no_overwrite(self):
        p = self.fixed_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{bad json", encoding="utf-8")
        res = self.call("GET", "/api/life_fixed")
        self.assertIs(res.get("ok"), False)
        self.assertTrue(res.get("error"))
        res = self.call("POST", "/api/life_fixed", body=self.fixed_body())
        self.assertIs(res.get("ok"), False)
        self.assertTrue(res.get("error"))
        self.assertEqual(p.read_text(encoding="utf-8"), "{bad json")

    def test_fixed_crud_enabled_preserve_and_errors(self):
        res = self.call("POST", "/api/life_fixed", body=self.fixed_body())
        self.assertIs(res.get("ok"), True)
        item = res["item"]
        self.assertRegex(item["id"], r"^fx_[0-9a-f]{8}$")
        fid = item["id"]

        # toggle 关掉；编辑时不显式传 enabled 应保留 False
        res = self.call("POST", "/api/life_fixed", body={"op": "toggle", "id": fid})
        self.assertIs(res.get("ok"), True)
        self.assertIs(res.get("enabled"), False)
        edit = self.fixed_body(id=fid, doing="改后的课")["item"]
        res = self.call("POST", "/api/life_fixed", body={"item": edit})
        self.assertIs(res.get("ok"), True)
        self.assertIs(res.get("replaced"), True)
        self.assertIs(res["item"]["enabled"], False)
        got = self.call("GET", "/api/life_fixed")
        self.assertIs(got["items"][0]["enabled"], False)
        self.assertEqual(got["items"][0]["doing"], "改后的课")

        # 非空 id 找不到 → 报错，不能复活/追加
        ghost = self.fixed_body(id="fx_deadbeef")["item"]
        res = self.call("POST", "/api/life_fixed", body={"item": ghost})
        self.assertIs(res.get("ok"), False)
        self.assertIn("没找到", res.get("error", ""))
        self.assertEqual(len(self.call("GET", "/api/life_fixed")["items"]), 1)
        # 自定义非法 id 被 valid_id 拒绝
        bad = self.fixed_body(id="custom-id")["item"]
        res = self.call("POST", "/api/life_fixed", body={"item": bad})
        self.assertIs(res.get("ok"), False)
        self.assertIn("id", res.get("error", ""))

        # delete 成功一次，第二次不存在报错；toggle 不存在报错
        res = self.call("POST", "/api/life_fixed", body={"op": "delete", "id": fid})
        self.assertIs(res.get("ok"), True)
        res = self.call("POST", "/api/life_fixed", body={"op": "delete", "id": fid})
        self.assertIs(res.get("ok"), False)
        res = self.call("POST", "/api/life_fixed", body={"op": "toggle", "id": fid})
        self.assertIs(res.get("ok"), False)
        self.assertEqual(self.call("GET", "/api/life_fixed")["items"], [])

        # save 失败：delete/toggle/save 都返回明确 error
        res = self.call("POST", "/api/life_fixed", body=self.fixed_body())
        fid2 = res["item"]["id"]
        orig_save = type(self).life_fixed.save
        type(self).life_fixed.save = lambda *a, **k: False
        try:
            res = self.call("POST", "/api/life_fixed", body=self.fixed_body(doing="新"))
            self.assertIs(res.get("ok"), False)
            self.assertIn("保存失败", res.get("error", ""))
            res = self.call("POST", "/api/life_fixed", body={"op": "toggle", "id": fid2})
            self.assertIs(res.get("ok"), False)
            self.assertIn("保存失败", res.get("error", ""))
            res = self.call("POST", "/api/life_fixed", body={"op": "delete", "id": fid2})
            self.assertIs(res.get("ok"), False)
            self.assertIn("保存失败", res.get("error", ""))
        finally:
            type(self).life_fixed.save = orig_save

    # ---------------- 临时事件 ----------------

    def test_temp_strict_load_and_no_overwrite(self):
        ck = "legacy_chat"
        p = type(self).life_temp.path(self.data_dir, ck)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{bad json", encoding="utf-8")
        res = self.call("GET", "/api/life_temp", query={"chat_key": ck})
        self.assertIs(res.get("ok"), False)
        self.assertTrue(res.get("error"))
        self.assertEqual(type(self).sync_calls, [])
        res = self.call("POST", "/api/life_temp", body=self.temp_body(ck))
        self.assertIs(res.get("ok"), False)
        self.assertTrue(res.get("error"))
        self.assertEqual(type(self).sync_calls, [])
        self.assertEqual(p.read_text(encoding="utf-8"), "{bad json")

    def test_temp_create_ignores_management_fields(self):
        ck = "legacy_chat"
        body = self.temp_body(
            ck,
            source="note", source_id="src1", source_hash="hash", status="expired",
            expired_at=123, expire_reason="过期", enabled=False, created_at=1,
        )
        res = self.call("POST", "/api/life_temp", body=body)
        self.assertIs(res.get("ok"), True, res)
        item = res["item"]
        self.assertEqual(item["source"], "")
        self.assertEqual(item["source_id"], "")
        self.assertEqual(item["source_hash"], "")
        self.assertEqual(item["status"], "active")
        self.assertEqual(item["expired_at"], 0)
        self.assertEqual(item["expire_reason"], "")
        self.assertIs(item["enabled"], True)
        self.assertNotEqual(item["created_at"], 1)
        self.assertGreater(item["created_at"], 1000000000)
        self.assertEqual(item["doing"], "吃饭")
        self.assertEqual(item["kind"], "meal")
        self.assertEqual(item["note"], "")
        self.assertEqual(item["place"], "食堂")
        self.assertTrue(item["id"].startswith("lt_"))

    def test_temp_edit_preserves_management_and_no_resurrect(self):
        ck = "legacy_chat"
        res = self.call("POST", "/api/life_temp", body=self.temp_body(ck))
        item = res["item"]
        eid = item["id"]
        # 构造一条手工过期历史事件（过去日期，不被自动恢复）
        data = type(self).life_temp.load(self.data_dir, ck)
        cur = data["items"][0]
        cur["date"] = "2020-01-01"
        cur["start_min"], cur["end_min"] = 0, 60
        cur["start"], cur["end"] = "00:00", "01:00"
        cur["status"] = "expired"
        cur["expired_at"] = 12345
        cur["expire_reason"] = "旧原因"
        cur["created_at"] = 777
        cur["enabled"] = False
        cur["source"] = ""
        self.assertIs(type(self).life_temp.save(self.data_dir, ck, data), True)

        res = self.call("POST", "/api/life_temp", body=self.temp_body(
            ck, id=eid, date="2020-01-01", start="00:00", end="01:00", doing="改后",
            source="note", source_id="fake", status="active", enabled=True, created_at=999,
        ))
        self.assertIs(res.get("ok"), True, res)
        edited = res["item"]
        self.assertEqual(edited["status"], "expired")
        self.assertEqual(edited["expired_at"], 12345)
        self.assertEqual(edited["expire_reason"], "旧原因")
        self.assertEqual(edited["created_at"], 777)
        self.assertIs(edited["enabled"], False)
        self.assertEqual(edited["doing"], "改后")

        # 来源事件不可编辑/删除/切换
        data = type(self).life_temp.load(self.data_dir, ck)
        data["items"][0]["source"] = "note"
        type(self).life_temp.save(self.data_dir, ck, data)
        res = self.call("POST", "/api/life_temp", body=self.temp_body(
            ck, id=eid, date="2020-01-01", start="00:00", end="01:00", doing="改后",
        ))
        self.assertIs(res.get("ok"), False)
        self.assertIn("来源事件", res.get("error", ""))
        res = self.call("POST", "/api/life_temp", body={"chat_key": ck, "op": "toggle", "id": eid, "enabled": True})
        self.assertIs(res.get("ok"), False)
        res = self.call("POST", "/api/life_temp", body={"chat_key": ck, "op": "delete", "id": eid})
        self.assertIs(res.get("ok"), False)

        # 非空 id 找不到：报错且不追加
        count_before = len(type(self).life_temp.load(self.data_dir, ck)["items"])
        res = self.call("POST", "/api/life_temp", body=self.temp_body(ck, id="lt_deadbeef"))
        self.assertIs(res.get("ok"), False)
        self.assertIn("没找到", res.get("error", ""))
        count_after = len(type(self).life_temp.load(self.data_dir, ck)["items"])
        self.assertEqual(count_before, count_after)

    def test_temp_toggle_requires_real_bool(self):
        ck = "legacy_chat"
        res = self.call("POST", "/api/life_temp", body=self.temp_body(ck))
        eid = res["item"]["id"]
        for bad in (1, 0, "true", "false", None, [], {}):
            res = self.call("POST", "/api/life_temp", body={
                "chat_key": ck, "op": "toggle", "id": eid, "enabled": bad,
            })
            self.assertIs(res.get("ok"), False, f"enabled={bad!r} 应被拒绝")
            self.assertIn("enabled", res.get("error", ""))
            cur = type(self).life_temp.load(self.data_dir, ck)["items"][0]
            self.assertIs(cur["enabled"], True)
        res = self.call("POST", "/api/life_temp", body={
            "chat_key": ck, "op": "toggle", "id": eid, "enabled": False,
        })
        self.assertIs(res.get("ok"), True)
        self.assertIs(res.get("enabled"), False)
        cur = type(self).life_temp.load(self.data_dir, ck)["items"][0]
        self.assertIs(cur["enabled"], False)
        res = self.call("POST", "/api/life_temp", body={
            "chat_key": ck, "op": "toggle", "id": eid, "enabled": True,
        })
        self.assertIs(res.get("ok"), True)
        self.assertIs(res.get("enabled"), True)

    def test_temp_override_date(self):
        ck = "legacy_chat"
        res = self.call("POST", "/api/life_temp", body=self.temp_body(
            ck, date="2026-01-02", start="09:00", end="10:00",
        ))
        item = res["item"]
        data = type(self).life_temp.load(self.data_dir, ck)
        data["overrides"] = {"2026-01-02": {"summary": "覆写摘要", "segments": []}}
        data["override_meta"] = {"2026-01-02": {"event_id": item["id"], "at": 5}}
        self.assertIs(type(self).life_temp.save(self.data_dir, ck, data), True)
        res = self.call("GET", "/api/life_temp", query={
            "chat_key": ck, "override_date": "2026-01-02",
        })
        self.assertIs(res.get("ok"), True, res)
        self.assertEqual(res.get("override_date"), "2026-01-02")
        self.assertEqual(res.get("override")["summary"], "覆写摘要")
        self.assertEqual(res.get("override_meta")["at"], 5)

        res = self.call("GET", "/api/life_temp", query={"chat_key": ck})
        self.assertIs(res.get("ok"), True)
        self.assertRegex(res.get("override_date", ""), r"^\d{4}-\d{2}-\d{2}$")
        self.assertIsNone(res.get("override"))

        for bad in ("2026-13-40", "2026-1-2", "20260102", "not-a-date"):
            res = self.call("GET", "/api/life_temp", query={
                "chat_key": ck, "override_date": bad,
            })
            self.assertIs(res.get("ok"), False, f"override_date={bad!r} 应被拒绝")
            self.assertTrue(res.get("error"))

    def test_temp_post_calls_sync_before_write(self):
        ck = "legacy_chat"
        res = self.call("POST", "/api/life_temp", body=self.temp_body(ck))
        self.assertIs(res.get("ok"), True)
        self.assertIn(ck, type(self).sync_calls)
        type(self).sync_calls.clear()
        res = self.call("GET", "/api/life_temp", query={"chat_key": ck})
        self.assertIs(res.get("ok"), True)
        self.assertIn(ck, type(self).sync_calls)

    def test_temp_save_failures_return_error(self):
        ck = "legacy_chat"
        res = self.call("POST", "/api/life_temp", body=self.temp_body(ck))
        eid = res["item"]["id"]
        orig_save = type(self).life_temp.save
        type(self).life_temp.save = lambda *a, **k: False
        try:
            res = self.call("POST", "/api/life_temp", body={
                "chat_key": ck, "op": "delete", "id": eid,
            })
            self.assertIs(res.get("ok"), False)
            self.assertIn("保存失败", res.get("error", ""))
            res = self.call("POST", "/api/life_temp", body={
                "chat_key": ck, "op": "toggle", "id": eid, "enabled": False,
            })
            self.assertIs(res.get("ok"), False)
            self.assertIn("保存失败", res.get("error", ""))
            res = self.call("POST", "/api/life_temp", body=self.temp_body(
                ck, id=eid, doing="保存失败编辑",
            ))
            self.assertIs(res.get("ok"), False)
            self.assertIn("保存失败", res.get("error", ""))
        finally:
            type(self).life_temp.save = orig_save
        cur = type(self).life_temp.load(self.data_dir, ck)["items"][0]
        self.assertEqual(cur["doing"], "吃饭")
        self.assertIs(cur["enabled"], True)

    # ---------------- life_temp_chats 账号过滤 ----------------

    def _rows(self, specs):
        return [SimpleNamespace(**spec) for spec in specs]

    def _install_db(self, model, q_cls=None):
        saved = {}
        names = ("nekro_agent", "nekro_agent.models",
                 "nekro_agent.models.db_chat_message", "tortoise", "tortoise.expressions")
        for name in names:
            saved[name] = sys.modules.get(name)

        @contextmanager
        def _ctx():
            try:
                na = types.ModuleType("nekro_agent")
                na.__path__ = []
                models = types.ModuleType("nekro_agent.models")
                models.__path__ = []
                db = types.ModuleType("nekro_agent.models.db_chat_message")
                db.DBChatMessage = model
                na.models = models
                models.db_chat_message = db
                sys.modules["nekro_agent"] = na
                sys.modules["nekro_agent.models"] = models
                sys.modules["nekro_agent.models.db_chat_message"] = db
                if q_cls is not None:
                    tort = types.ModuleType("tortoise")
                    tort.__path__ = []
                    expr = types.ModuleType("tortoise.expressions")
                    expr.Q = q_cls
                    tort.expressions = expr
                    sys.modules["tortoise"] = tort
                    sys.modules["tortoise.expressions"] = expr
                yield model
            finally:
                for name, old in saved.items():
                    if old is None:
                        sys.modules.pop(name, None)
                    else:
                        sys.modules[name] = old
        return _ctx()

    def test_temp_chats_account_column_prefilters_before_top24(self):
        class _Q:
            def __init__(self, _fn=None, **kw):
                if _fn is not None:
                    self._fn = _fn
                    return
                def _pred(row, items=list(kw.items())):
                    for key, val in items:
                        if key == "account_key__isnull":
                            if val and getattr(row, "account_key", None) is not None:
                                return False
                        elif key == "account_key":
                            if getattr(row, "account_key", "") != val:
                                return False
                    return True
                self._fn = _pred

            def match(self, row):
                return self._fn(row)

            def __or__(self, other):
                return _Q(lambda row: self.match(row) or other.match(row))

        class _Query:
            def __init__(self, rows):
                self.rows = list(rows)

            def order_by(self, *a, **k):
                return self

            def limit(self, n):
                self.rows = self.rows[:n]
                return self

            def __await__(self):
                async def _get():
                    return self.rows
                return _get().__await__()

        specs = []
        for i in range(25):
            specs += [{"chat_key": f"b{i}@acctB", "account_key": "acctB"}] * 3
        specs += [
            {"chat_key": "group_a@acctA", "account_key": "acctA"},
            {"chat_key": "legacy_no_suffix", "account_key": ""},
            {"chat_key": "other@acctB", "account_key": ""},
        ]
        rows = self._rows(specs)

        class _Model:
            _meta = SimpleNamespace(fields_map={"chat_key": object(), "account_key": object()})
            filter_calls = 0
            all_calls = 0

            @classmethod
            def filter(cls, q):
                cls.filter_calls += 1
                return _Query([r for r in rows if q.match(r)])

            @classmethod
            def all(cls):
                cls.all_calls += 1
                return _Query(rows)

        self.helpers["account_key"] = lambda: "acctA"
        self.helpers["chat_key_account"] = lambda k: (
            "acctA" if str(k).endswith("@acctA")
            else ("acctB" if str(k).endswith("@acctB") else "")
        )
        # 无后缀历史文件也要继续可见
        type(self).life_temp.save(self.data_dir, "file_legacy_key", {
            "version": 1, "chat_key": "file_legacy_key", "items": [],
        })
        with self._install_db(_Model, _Q) as model:
            res = self.call("GET", "/api/life_temp_chats")
        self.assertIs(res.get("ok"), True)
        keys = [x["key"] for x in res["chat_keys"]]
        self.assertIn("group_a@acctA", keys)
        self.assertIn("legacy_no_suffix", keys)
        self.assertIn("file_legacy_key", keys)
        self.assertNotIn("other@acctB", keys)
        self.assertFalse(any(k.startswith("b") and k.endswith("@acctB") for k in keys))
        self.assertGreaterEqual(_Model.filter_calls, 1)
        self.assertEqual(_Model.all_calls, 0)

    def test_temp_chats_old_framework_fallback_filters_before_top24(self):
        class _Query:
            def __init__(self, rows):
                self.rows = list(rows)

            def order_by(self, *a, **k):
                return self

            def limit(self, n):
                self.rows = self.rows[:n]
                return self

            def __await__(self):
                async def _get():
                    return self.rows
                return _get().__await__()

        specs = [{"chat_key": f"b{i}@acctB"} for i in range(25)] * 1
        specs += [
            {"chat_key": "group_a@acctA"},
            {"chat_key": "legacy_no_suffix"},
        ]
        rows = self._rows(specs)

        class _OldModel:
            _meta = SimpleNamespace(fields_map={"chat_key": object()})
            filter_calls = 0
            all_calls = 0

            @classmethod
            def filter(cls, q):
                cls.filter_calls += 1
                raise AssertionError("旧框架没有 account_key 列，不应走 filter")

            @classmethod
            def all(cls):
                cls.all_calls += 1
                return _Query(rows)

        self.helpers["account_key"] = lambda: "acctA"
        self.helpers["chat_key_account"] = lambda k: (
            "acctA" if str(k).endswith("@acctA")
            else ("acctB" if str(k).endswith("@acctB") else "")
        )
        with self._install_db(_OldModel) as model:
            res = self.call("GET", "/api/life_temp_chats")
        self.assertIs(res.get("ok"), True)
        keys = [x["key"] for x in res["chat_keys"]]
        self.assertIn("group_a@acctA", keys)
        self.assertIn("legacy_no_suffix", keys)
        self.assertNotIn("b0@acctB", keys)
        self.assertGreaterEqual(_OldModel.all_calls, 1)
        self.assertEqual(_OldModel.filter_calls, 0)


if __name__ == "__main__":
    unittest.main()
