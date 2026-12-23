"""对外只读日程查询接口（供同一 NA 进程内其他插件或内部工具使用）。

设计约束：
- 只读：不写 life_state、不触发 notes/commitments 同步、不改临时事件文件；
- 不暴露内部 store key / 临时文件 hash / 账号目录拼接；
- 有效日程按与注入一致的优先级合并：
  固定式（该日模式=fixed，没填的区块就是空日程） > 本频道 override > 全局日计划；
- 临时事件在当前存储状态下附加返回，不把它们混进 base segments；
- 返回值带 version，后续调整字段时按版本兼容。

同进程导入示例：
    from nekro_persona import life_public
    data = await life_public.get_effective_day(chat_key, date="2026-12-20")

外部/跨进程建议走 WebUI 只读端点：
    GET /api/life_public/effective_schedule?chat_key=...&date=YYYY-MM-DD
"""

from __future__ import annotations

import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import life as _life
from . import life_fixed as _fixed
from . import life_temp as _temp

PUBLIC_VERSION = 1
_TEMP_FIELDS = (
    "id", "label", "date", "start", "end", "start_min", "end_min", "all_day",
    "doing", "place", "note", "kind", "source", "status", "expired_at",
    "expire_reason", "enabled",
)


def _resolve_data_dir(data_dir: Optional[Path] = None) -> Path:
    if data_dir is not None:
        return Path(data_dir)
    # 延迟导入：只有真正需要目录时才依赖 plugin 对象，避免同进程插件导入期循环。
    from .plugin import plugin as _plugin
    return Path(_plugin.get_plugin_data_dir())


def _parse_day(value: Optional[str], now: Optional[datetime] = None) -> Optional[str]:
    raw = str(value or "").strip()
    if not raw:
        return (now or datetime.now()).date().isoformat()
    try:
        return date.fromisoformat(raw).isoformat()
    except ValueError:
        return None


def _hhmm(minute: Any) -> str:
    try:
        m = int(minute)
    except (TypeError, ValueError):
        m = 0
    m = max(0, min(24 * 60, m))
    return f"{m // 60:02d}:{m % 60:02d}"


def _plan_segments(plan: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for s in (getattr(plan, "segments", None) or []):
        out.append({
            "start": int(getattr(s, "start", 0)),
            "end": int(getattr(s, "end", 0)),
            "window": str(getattr(s, "window", "") or
                          f"{_hhmm(getattr(s, 'start', 0))}-{_hhmm(getattr(s, 'end', 0))}"),
            "doing": str(getattr(s, "doing", "") or ""),
            "feel": str(getattr(s, "feel", "") or ""),
            "mood": int(getattr(s, "mood", 0) or 0),
        })
    return out


def _fixed_segments(blocks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for b in blocks or []:
        st = int(b.get("start_min") or 0)
        en = int(b.get("end_min") or 0)
        out.append({
            "start": st, "end": en,
            "window": f"{_hhmm(st)}-{_hhmm(en)}",
            "doing": str(b.get("doing") or ""),
            "feel": "",
            "mood": int(b.get("mood") or 0),
            "place": str(b.get("place") or ""),
            "label": str(b.get("label") or ""),
        })
    return out


def _public_temp(d: Dict[str, Any], day_key: str) -> List[Dict[str, Any]]:
    try:
        day_obj = date.fromisoformat(day_key)
    except ValueError:
        return []
    items = _temp.items_for_day(d, day_obj)
    out: List[Dict[str, Any]] = []
    for it in items:
        row = {k: it.get(k) for k in _TEMP_FIELDS if k in it}
        row.setdefault("status", "active")
        out.append(row)
    return out


def _override_for(d: Dict[str, Any], chat_key: str, day_key: str) -> Optional[Dict[str, Any]]:
    if not chat_key:
        return None
    ov = d.get("overrides")
    if not isinstance(ov, dict):
        return None
    raw = ov.get(day_key)
    if not isinstance(raw, dict):
        return None
    # override 的参与事件必须都仍 active + enabled + 同一天
    if not _temp.override_valid(d, day_key):
        return None
    return raw


def _now_from_segments(segments: List[Dict[str, Any]],
                       now_dt: datetime) -> Optional[Dict[str, Any]]:
    minute = now_dt.hour * 60 + now_dt.minute
    for s in segments:
        try:
            a, b = int(s.get("start", 0)), int(s.get("end", 0))
        except (TypeError, ValueError):
            continue
        if a <= minute < b:
            return {
                "source": "schedule", "all_day": False,
                "start": a, "end": b, "window": s.get("window", ""),
                "doing": s.get("doing", ""), "feel": s.get("feel", ""),
                "mood": s.get("mood", 0),
            }
    return None


def _public_vitals(state: Any) -> Optional[Dict[str, Any]]:
    vit = getattr(state, "vitals", None)
    if vit is None:
        return None
    out = {
        "energy": int(getattr(vit, "energy", 0) or 0),
        "mood": str(getattr(vit, "mood", "") or ""),
    }
    aches = getattr(vit, "aches", None) or []
    try:
        out["aches"] = [str(a.get("label") or "") for a in aches if isinstance(a, dict)]
    except Exception:  # noqa: BLE001
        out["aches"] = []
    return out


async def get_effective_day(chat_key: str = "", date_value: Optional[str] = None, *,
                            data_dir: Optional[Path] = None,
                            engine: Optional[Any] = None,
                            now: Optional[datetime] = None,
                            score: int = 100, mood: int = 0) -> Dict[str, Any]:
    """返回某频道某天的有效日程（只读）。

    :param chat_key: 为空时只返回全局/固定式日程，不含本频道 override/临时事件
    :param date_value: YYYY-MM-DD；空 = 服务器今天
    :param now: 测试/调用方指定“此刻”
    :param score: 用于生成 block 文本的好感等级（默认 100 展开细节）
    :param mood: 用于 block 文本的语气底子
    """
    now_dt = now or datetime.now()
    day_key = _parse_day(date_value, now_dt)
    if day_key is None:
        return {"ok": False, "version": PUBLIC_VERSION,
                "error": "date 格式必须是 YYYY-MM-DD"}
    ck = str(chat_key or "").strip()
    base = {
        "ok": True, "version": PUBLIC_VERSION, "date": day_key, "chat_key": ck,
        "generated_at": int(time.time()), "plan_source": "",
    }
    eng = engine or _life.engine()
    if eng is None or not getattr(eng, "on", False):
        base.update({
            "enabled": False, "reason": "生活时间轴未启用",
            "source": "disabled", "summary": "", "segments": [],
            "now": None, "temp_events": [], "vitals": None,
            "block": "",
        })
        return base
    try:
        dd = _resolve_data_dir(data_dir)
        state = await eng.load()
        day_obj = date.fromisoformat(day_key)
        fx = _fixed.load(dd)
        fx_blocks = _fixed.blocks_for(fx, day_obj)
        d = _temp.load(dd, ck) if ck else {"items": [], "overrides": {}}
        temp_events = _public_temp(d, day_key) if ck else []

        plan = None
        source = "empty"
        plan_source = ""
        summary = ""
        segments: List[Dict[str, Any]] = []
        if _fixed.is_fixed_day(fx, day_obj):
            source = "fixed"
            segments = _fixed_segments(fx_blocks)
        else:
            raw = _override_for(d, ck, day_key)
            if isinstance(raw, dict):
                try:
                    plan = _life.DayPlan.from_json(raw)
                    source = "session_override"
                    plan_source = str(getattr(plan, "source", "") or "")
                except Exception:  # noqa: BLE001
                    plan = None
            if plan is None:
                plan = (state.plans or {}).get(day_key)
                if plan is not None:
                    source = "global"
                    plan_source = str(getattr(plan, "source", "") or "")
            if plan is not None:
                summary = str(getattr(plan, "summary", "") or "")
                segments = _plan_segments(plan)

        now_info = None
        if day_key == now_dt.date().isoformat():
            minute = now_dt.hour * 60 + now_dt.minute
            for it in temp_events:
                if it.get("all_day"):
                    continue
                try:
                    a, b = int(it.get("start_min") or 0), int(it.get("end_min") or 0)
                except (TypeError, ValueError):
                    continue
                if a <= minute < b:
                    now_info = {
                        "source": "temp", "id": it.get("id", ""), "all_day": False,
                        "window": f"{it.get('start', '')}-{it.get('end', '')}",
                        "doing": it.get("doing", ""),
                        "place": it.get("place", ""),
                        "mood": 0,
                    }
                    break
            if now_info is None:
                for it in temp_events:
                    if it.get("all_day"):
                        now_info = {
                            "source": "temp", "id": it.get("id", ""), "all_day": True,
                            "window": "全天", "start": 0, "end": 1440,
                            "doing": it.get("doing", ""),
                            "place": it.get("place", ""),
                            "mood": 0,
                        }
                        break
            if now_info is None:
                now_info = _now_from_segments(segments, now_dt)

        block = ""
        try:
            if day_key == now_dt.date().isoformat():
                if _fixed.is_fixed_day(fx, day_obj):
                    block = _fixed.render_block(_fixed.current_blocks(fx_blocks, now_dt))
                else:
                    st2 = _life.DayState.from_json(state.to_json())
                    st2.date = day_key
                    if plan is not None:
                        st2.plans[day_key] = plan
                    try:
                        block = eng.render(st2, chat_key=ck, score=int(score),
                                           mood=int(mood), now=now_dt)
                    except TypeError:
                        block = eng.render(st2, chat_key=ck, score=int(score), mood=int(mood))
        except Exception:  # noqa: BLE001
            block = ""

        base.update({
            "enabled": True,
            "source": source,
            "plan_source": plan_source,
            "summary": summary,
            "segments": segments,
            "now": now_info,
            "temp_events": temp_events,
            "vitals": _public_vitals(state),
            "block": block,
        })
        return base
    except Exception as exc:  # noqa: BLE001
        base.update({"ok": False, "error": f"读取日程失败: {exc}"})
        return base


async def get_now(chat_key: str = "", *, data_dir: Optional[Path] = None,
                  engine: Optional[Any] = None,
                  now: Optional[datetime] = None) -> Dict[str, Any]:
    """只取“此刻”结果；内部复用 get_effective_day。"""
    full = await get_effective_day(chat_key, now.date().isoformat() if now else None,
                                   data_dir=data_dir, engine=engine, now=now)
    return {
        "ok": bool(full.get("ok")),
        "version": full.get("version", PUBLIC_VERSION),
        "enabled": bool(full.get("enabled", False)),
        "date": full.get("date", ""),
        "now": full.get("now"),
        "temp_events": full.get("temp_events", []),
        **({"error": full["error"]} if full.get("error") else {}),
    }
