"""日程临时事件（会话隔离）。

临时事件是「只在某个会话里成立的临时安排」：比如某人在群里临时请她吃饭，
只在该群（chat_key）的生活块里注入；不写进全局的 ``life_state``，
也不会出现在其它会话里。

存储：<插件数据目录>/backgrounds/life_temp/<sha1(chat_key)[:16]>.json
{
  "version": 1,
  "chat_key": "onebot_v11-group_xxx",
  "items": [
    {"id": "lt_xxx", "label": "饭局邀请",
     "date": "2026-12-20", "start": "19:00", "end": "20:30",
     "doing": "去赴约吃饭", "place": "食堂", "note": "",
     "enabled": true, "created_at": 179769...}
  ],
  "overrides": {"2026-12-20": {"summary": "...", "segments": [...]}}
}

会话隔离：
- 读取/写入都必须传 ``chat_key``；路径由 chat_key 的 sha1 推导；
- 文件里再存一次 chat_key，读取时校验一致，防止哈希偶然相同或文件串用；
- 只影响本会话的注入，全局自动日程 / 固定式日程 / 其它会话互不影响。
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


# 路由/条件写用它包裹 read-modify-write，避免并发写丢更新；可重入。
WRITE_LOCK = threading.RLock()

_TIME_RE = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")
_END_TIME_RE = re.compile(r"24:00|(?:[01]\d|2[0-3]):[0-5]\d")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")

_TRUE_TEXT = {"1", "true", "yes", "y", "on", "是"}
_FALSE_TEXT = {"0", "false", "no", "n", "off", "否"}


def parse_bool(value: Any, default: bool = False) -> bool:
    """严格布尔解析：字符串 'false'/'0'/'no' 不会被当成 True。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return bool(default)
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        text = value.strip().lower()
        if not text:
            return bool(default)
        if text in _TRUE_TEXT:
            return True
        if text in _FALSE_TEXT:
            return False
        return bool(default)
    return bool(default)


# 兼容可能的路由命名。
as_bool = parse_bool


def _hash(chat_key: str) -> str:
    return hashlib.sha1(str(chat_key).encode("utf-8")).hexdigest()[:16]


def path(data_dir: Path, chat_key: str) -> Path:
    """该会话的临时事件文件（路径即隔离键）。"""
    return Path(data_dir) / "backgrounds" / "life_temp" / f"{_hash(chat_key)}.json"


def load(data_dir: Path, chat_key: str) -> Dict[str, Any]:
    chat_key = str(chat_key or "").strip()
    empty: Dict[str, Any] = {"version": 1, "chat_key": chat_key, "items": []}
    if not chat_key:
        return empty
    try:
        d = json.loads(path(data_dir, chat_key).read_text(encoding="utf-8"))
        if not isinstance(d, dict):
            raise ValueError("bad root")
    except Exception:  # noqa: BLE001
        return empty
    # 会话隔离校验：文件里的 chat_key 必须与访问键完全一致，否则按空处理。
    if str(d.get("chat_key") or "").strip() != chat_key:
        return empty
    d.setdefault("version", 1)
    d["chat_key"] = chat_key
    items = d.get("items")
    d["items"] = items if isinstance(items, list) else []
    return d


def load_strict(data_dir: Path, chat_key: str) -> Dict[str, Any]:
    """严格读取临时事件：损坏/串会话时抛 ValueError，供条件写 fail closed。

    - 文件不存在 → 空文档；
    - 文件存在但读取失败 / JSON 非法 / root 不是对象 / items 不是对象数组
      / 文件内 chat_key 与访问键不一致 → 抛 ValueError。
    """
    chat_key = str(chat_key or "").strip()
    empty: Dict[str, Any] = {"version": 1, "chat_key": chat_key, "items": []}
    if not chat_key:
        return empty
    p = path(data_dir, chat_key)
    try:
        raw = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return empty
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"临时事件读取失败: {exc}") from exc
    try:
        d = json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"临时事件 JSON 非法: {exc}") from exc
    if not isinstance(d, dict):
        raise ValueError("临时事件根节点必须是对象")
    if str(d.get("chat_key") or "").strip() != chat_key:
        raise ValueError("临时事件 chat_key 不匹配")
    items = d.get("items", [])
    if not isinstance(items, list) or any(not isinstance(x, dict) for x in items):
        raise ValueError("临时事件 items 必须是对象数组")
    d.setdefault("version", 1)
    d["chat_key"] = chat_key
    d["items"] = items
    return d


def save(data_dir: Path, chat_key: str, d: Dict[str, Any]) -> bool:
    chat_key = str(chat_key or "").strip()
    if not chat_key or not isinstance(d, dict):
        return False
    # 所有写入口共同 fail closed，避免同步/覆写路径把损坏文件当空数据覆盖。
    try:
        load_strict(data_dir, chat_key)
    except ValueError:
        return False
    try:
        p = path(data_dir, chat_key)
        p.parent.mkdir(parents=True, exist_ok=True)
        out = dict(d)
        out["version"] = 1
        out["chat_key"] = chat_key
        if not isinstance(out.get("items"), list):
            out["items"] = []
        tmp = p.with_name(f"{p.name}.{uuid.uuid4().hex[:10]}.tmp")
        try:
            tmp.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(p)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        return True
    except Exception:  # noqa: BLE001
        return False


def _hm(text: Any, allow_end: bool = False) -> Optional[int]:
    """严格 'HH:MM' → 分钟；非法返回 None。

    只接受两位小时/两位分钟（00:00–23:59），多余冒号/小数/秒一律拒绝；
    ``allow_end=True`` 时额外允许 '24:00' 作为结束边界。
    """
    if not isinstance(text, str):
        return None
    pattern = _END_TIME_RE if allow_end else _TIME_RE
    if pattern.fullmatch(text) is None:
        return None
    h, m = text.split(":")
    return int(h) * 60 + int(m)


def _fmt(minute: int) -> str:
    minute = max(0, min(24 * 60, int(minute)))
    return f"{minute // 60:02d}:{minute % 60:02d}"


def validate_item(raw: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], str]:
    """校验并归一化一条临时事件。返回 (item, 错误)。"""
    if not isinstance(raw, dict):
        return None, "条目必须是对象"
    label = str(raw.get("label") or "").strip()[:40]
    doing = str(raw.get("doing") or "").strip()[:120]
    if not doing:
        return None, "「在做什么」不能为空"
    day = str(raw.get("date") or "").strip() or date.today().isoformat()
    if _DATE_RE.fullmatch(day) is None:
        return None, "日期格式必须是 YYYY-MM-DD"
    try:
        day = datetime.strptime(day, "%Y-%m-%d").date().isoformat()
    except ValueError:
        return None, "日期格式必须是 YYYY-MM-DD"
    all_day = parse_bool(raw.get("all_day"), default=False)
    if all_day:
        start, end = 0, 24 * 60
    else:
        start, end = _hm(raw.get("start")), _hm(raw.get("end"), allow_end=True)
        if start is None or end is None:
            return None, "时间格式必须是 HH:MM"
        if end <= start:
            return None, "结束时间必须晚于开始时间"
    kind = str(raw.get("kind") or "").strip().lower()
    if kind not in ("meal", "entertainment", "other"):
        kind = ""
    source = str(raw.get("source") or "").strip().lower()[:20]
    if source not in ("", "commitment", "note"):
        source = ""
    source_id = str(raw.get("source_id") or "").strip()[:80]
    status = str(raw.get("status") or "active").strip().lower()
    if status not in ("active", "expired"):
        status = "active"
    item = {
        "id": str(raw.get("id") or "").strip() or
              "lt_" + hashlib.sha1(
                  f"{doing}|{day}|{start}|{end}|{time.time()}".encode("utf-8")
              ).hexdigest()[:8],
        "label": label or doing[:16],
        "date": day,
        "start": _fmt(start),
        "end": _fmt(end),
        "start_min": start,
        "end_min": end,
        "all_day": all_day,
        "doing": doing,
        "place": str(raw.get("place") or "").strip()[:40],
        "note": str(raw.get("note") or "").strip()[:80],
        "kind": kind,
        "source": source,
        "source_id": source_id,
        "source_hash": str(raw.get("source_hash") or "").strip()[:64],
        "status": status,
        "expired_at": int(raw.get("expired_at") or 0),
        "expire_reason": str(raw.get("expire_reason") or "").strip()[:80],
        "enabled": parse_bool(raw.get("enabled", True), default=True),
        "created_at": raw.get("created_at") or int(time.time()),
    }
    return item, ""


def items_for_day(d: Dict[str, Any], day: Optional[date] = None) -> List[Dict[str, Any]]:
    """某天生效的临时事件（按开始时间排序）。day 默认今天。"""
    key = (day or date.today()).isoformat() if isinstance(day, date) else str(day or date.today().isoformat())
    out = [x for x in (d.get("items") or [])
           if isinstance(x, dict)
           and parse_bool(x.get("enabled", True), default=True)
           and x.get("status", "active") == "active"
           and str(x.get("date") or "") == key]
    out.sort(key=lambda x: int(x.get("start_min") or 0))
    return out


def current_items(items: List[Dict[str, Any]], now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """此刻落在哪些临时事件里（重叠则全部返回）。"""
    now = now or datetime.now()
    minute = now.hour * 60 + now.minute
    return [x for x in items if int(x.get("start_min") or 0) <= minute < int(x.get("end_min") or 0)]


def render_block(items: List[Dict[str, Any]], now: Optional[datetime] = None) -> str:
    """本会话的临时安排注入块；没有今天剩下的事件时返回空串。

    - 此刻在窗口内的事件 → 「此刻（HH:MM-HH:MM）」；优先于日常日程；
    - 今天稍后的事件 → 「稍后（HH:MM-HH:MM）」，让模型提前知道。
    """
    if not items:
        return ""
    now = now or datetime.now()
    minute = now.hour * 60 + now.minute
    active = []
    upcoming = []
    allday = []
    for x in items:
        if parse_bool(x.get("all_day"), default=False):
            allday.append(x)
            continue
        st, en = int(x.get("start_min") or 0), int(x.get("end_min") or 0)
        if st <= minute < en:
            active.append(x)
        elif minute < st:
            upcoming.append(x)
    if not active and not upcoming and not allday:
        return ""
    lines = ["## 临时安排（临时变化，优先于上面的日常日程）"]
    for x in allday:
        place = f"，在{x['place']}" if x.get("place") else ""
        note = f"（{x['note']}）" if x.get("note") else ""
        lines.append(f"- 今天：{x.get('doing')}{place}{note}")
    for x in active:
        place = f"，在{x['place']}" if x.get("place") else ""
        note = f"（{x['note']}）" if x.get("note") else ""
        lines.append(f"- 此刻（{x['start']}-{x['end']}）：{x.get('doing')}{place}{note}")
    for x in upcoming:
        place = f"，在{x['place']}" if x.get("place") else ""
        lines.append(f"- 稍后（{x['start']}-{x['end']}）：{x.get('doing')}{place}")
    return "\n".join(lines)


def list_chats(data_dir: Path) -> List[Dict[str, Any]]:
    """列出已有临时事件文件的会话（只返回元信息，供管理页选择会话）。"""
    out: List[Dict[str, Any]] = []
    root = Path(data_dir) / "backgrounds" / "life_temp"
    try:
        files = sorted(root.glob("*.json"))
    except Exception:  # noqa: BLE001
        return out
    for f in files:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        ck = str(d.get("chat_key") or "").strip() if isinstance(d, dict) else ""
        if ck:
            out.append({"chat_key": ck, "count": len(d.get("items") or [])})
    return out


def override_meta_ids(meta: Any) -> List[str]:
    """override 的属主事件 id（优先 event_id；只有旧 event_ids 时才退回列表）。"""
    if not isinstance(meta, dict):
        return []
    eid = str(meta.get("event_id") or "").strip()
    if eid:
        return [eid]
    out: List[str] = []
    for x in (meta.get("event_ids") or []):
        x = str(x or "").strip()
        if x and x not in out:
            out.append(x)
    return out


def event_snapshot(event: Any) -> str:
    """事件状态快照（稳定 sha256）：用于判断异步改写期间事件是否已被修改。

    覆盖 id/date/start_min/end_min/all_day/doing/enabled/status，并带上
    label/place/note/kind 这几项展示字段；对同一条事件稳定、字段变动即变。
    """
    e = event if isinstance(event, dict) else {}

    def _minute(value: Any) -> int:
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    payload = {
        "id": str(e.get("id") or ""),
        "date": str(e.get("date") or ""),
        "start_min": _minute(e.get("start_min")),
        "end_min": _minute(e.get("end_min")),
        "all_day": parse_bool(e.get("all_day"), default=False),
        "doing": str(e.get("doing") or ""),
        "enabled": parse_bool(e.get("enabled", True), default=True),
        "status": str(e.get("status") or "active"),
        "label": str(e.get("label") or ""),
        "place": str(e.get("place") or ""),
        "note": str(e.get("note") or ""),
        "kind": str(e.get("kind") or ""),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def override_valid(d: Dict[str, Any], day: str) -> bool:
    """override 对应的参与事件是否仍 active + enabled + 同一天，且非全天。

    兼容旧数据：没有 meta 时保留原行为；meta 没有 event_snapshot 时只做字段校验。
    meta 带 event_snapshot 时必须与当前事件快照完全一致。
    """
    if not isinstance(d, dict):
        return False
    ov = d.get("overrides")
    if not isinstance(ov, dict) or not isinstance(ov.get(day), dict):
        return False
    meta = (d.get("override_meta") or {}).get(day)
    ids = override_meta_ids(meta)
    if not ids:
        if isinstance(meta, dict) and "event_snapshot" in meta:
            return False  # 带快照却找不到属主，无法校验，按失效处理
        return True  # 旧数据没有 meta：保留兼容
    by_id = {str(x.get("id") or ""): x for x in (d.get("items") or [])
             if isinstance(x, dict)}
    for eid in ids:
        x = by_id.get(eid)
        if (x is None
                or str(x.get("status") or "active") != "active"
                or not parse_bool(x.get("enabled", True), default=True)
                or parse_bool(x.get("all_day"), default=False)
                or str(x.get("date") or "") != str(day)):
            return False
    if isinstance(meta, dict) and "event_snapshot" in meta:
        expected = str(meta.get("event_snapshot") or "")
        if not expected or not any(
                event_snapshot(by_id[eid]) == expected for eid in ids):
            return False
    return True


def drop_override(d: Dict[str, Any], day: str) -> bool:
    """从内存中的 d 删除某天 override（不落盘）。返回是否有改动。"""
    changed = False
    if not isinstance(d, dict):
        return False
    ov = d.get("overrides")
    if isinstance(ov, dict) and day in ov:
        ov.pop(day, None)
        changed = True
    om = d.get("override_meta")
    if isinstance(om, dict) and day in om:
        om.pop(day, None)
        changed = True
    return changed


def drop_override_if_event(d: Dict[str, Any], day: str, event_ids: Any) -> bool:
    """仅当受影响事件是该 override 的参与者（或旧数据无 meta）时删除该天 override。"""
    ids = set(str(x) for x in (event_ids or []) if str(x or "").strip())
    if not ids:
        return False
    meta = (d.get("override_meta") or {}).get(day) if isinstance(d, dict) else None
    owners = set(override_meta_ids(meta))
    if not owners or (owners & ids):
        return drop_override(d, day)
    return False


def has_any(d: Dict[str, Any], day: Optional[date] = None) -> bool:
    return bool(items_for_day(d, day))


# ---------------- 会话级后续日程覆写 ----------------
# 临时事件触发后，按触发时刻改写「未发生」的日程。改写结果只存在本会话文件里，
# 不写全局 life_state —— 其它会话仍看到原始日程（会话隔离）。
# overrides: {date: DayPlan.to_json()}；override_meta: 最近一次改写的原因/时间。

def get_override_plan(data_dir: Path, chat_key: str, day: str) -> Optional[Dict[str, Any]]:
    d = load(data_dir, chat_key)
    ov = d.get("overrides")
    if not isinstance(ov, dict):
        return None
    raw = ov.get(str(day))
    return raw if isinstance(raw, dict) else None


def set_override_plan(data_dir: Path, chat_key: str, day: str,
                      plan_raw: Dict[str, Any], meta: Optional[Dict[str, Any]] = None) -> bool:
    with WRITE_LOCK:
        d = load(data_dir, chat_key)
        ov = d.get("overrides") if isinstance(d.get("overrides"), dict) else {}
        ov = dict(ov)
        ov[str(day)] = plan_raw
        d["overrides"] = ov
        if meta is not None:
            om = d.get("override_meta") if isinstance(d.get("override_meta"), dict) else {}
            om = dict(om)
            om[str(day)] = meta
            d["override_meta"] = om
        return save(data_dir, chat_key, d)


def set_override_plan_if_current(data_dir: Path, chat_key: str, day: str,
                                 expected_event: Dict[str, Any],
                                 plan_raw: Dict[str, Any],
                                 meta: Optional[Dict[str, Any]] = None) -> bool:
    """仅当事件仍是触发时的那个状态时写入 override（条件写，防覆写竞态）。

    在 WRITE_LOCK 内重新 load_strict；当前事件必须仍存在、快照与 expected_event
    完全一致、active + enabled + 非全天且属于 day，否则返回 False 且不写文件。
    """
    if not isinstance(expected_event, dict) or not isinstance(plan_raw, dict):
        return False
    chat_key = str(chat_key or "").strip()
    day_key = str(day or "").strip()
    eid = str(expected_event.get("id") or "").strip()
    if not chat_key or not day_key or not eid:
        return False
    expected_snap = event_snapshot(expected_event)
    with WRITE_LOCK:
        try:
            d = load_strict(data_dir, chat_key)
        except ValueError:
            return False
        current = next((
            x for x in (d.get("items") or [])
            if isinstance(x, dict) and str(x.get("id") or "") == eid), None)
        if current is None:
            return False
        if event_snapshot(current) != expected_snap:
            return False
        if str(current.get("status") or "active") != "active":
            return False
        if not parse_bool(current.get("enabled", True), default=True):
            return False
        if parse_bool(current.get("all_day"), default=False):
            return False
        if str(current.get("date") or "") != day_key:
            return False
        ov = d.get("overrides") if isinstance(d.get("overrides"), dict) else {}
        ov = dict(ov)
        ov[day_key] = plan_raw
        d["overrides"] = ov
        if meta is not None:
            om = d.get("override_meta") if isinstance(d.get("override_meta"), dict) else {}
            om = dict(om)
            om[day_key] = meta
            d["override_meta"] = om
        return save(data_dir, chat_key, d)


def clear_override_plan(data_dir: Path, chat_key: str, day: Optional[str] = None) -> bool:
    d = load(data_dir, chat_key)
    if day is None:
        if "overrides" not in d and "override_meta" not in d:
            return True
        d.pop("overrides", None)
        d.pop("override_meta", None)
        return save(data_dir, chat_key, d)
    ov = d.get("overrides")
    changed = False
    if isinstance(ov, dict) and str(day) in ov:
        ov = dict(ov)
        ov.pop(str(day), None)
        d["overrides"] = ov
        changed = True
    om = d.get("override_meta")
    if isinstance(om, dict) and str(day) in om:
        om = dict(om)
        om.pop(str(day), None)
        d["override_meta"] = om
        changed = True
    return save(data_dir, chat_key, d) if changed else True
