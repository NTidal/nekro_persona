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
import time
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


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


def save(data_dir: Path, chat_key: str, d: Dict[str, Any]) -> bool:
    chat_key = str(chat_key or "").strip()
    if not chat_key or not isinstance(d, dict):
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
        tmp.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(p)
        return True
    except Exception:  # noqa: BLE001
        return False


def _hm(text: str) -> Optional[int]:
    """'09:30' → 570 分钟；非法返回 None。24:00 允许。"""
    try:
        h, m = str(text).strip().split(":")[:2]
        h, m = int(h), int(m)
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h * 60 + m
        if h == 24 and m == 0:
            return 24 * 60
    except Exception:  # noqa: BLE001
        pass
    return None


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
    try:
        day = datetime.strptime(day, "%Y-%m-%d").date().isoformat()
    except ValueError:
        return None, "日期格式必须是 YYYY-MM-DD"
    all_day = bool(raw.get("all_day"))
    if all_day:
        start, end = 0, 24 * 60
    else:
        start, end = _hm(raw.get("start")), _hm(raw.get("end"))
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
        "enabled": bool(raw.get("enabled", True)),
        "created_at": raw.get("created_at") or int(time.time()),
    }
    return item, ""


def items_for_day(d: Dict[str, Any], day: Optional[date] = None) -> List[Dict[str, Any]]:
    """某天生效的临时事件（按开始时间排序）。day 默认今天。"""
    key = (day or date.today()).isoformat() if isinstance(day, date) else str(day or date.today().isoformat())
    out = [x for x in (d.get("items") or [])
           if x.get("enabled", True) and x.get("status", "active") == "active"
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
        if x.get("all_day"):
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


def override_valid(d: Dict[str, Any], day: str) -> bool:
    """override 对应的参与事件是否仍 active + enabled + 同一天。"""
    if not isinstance(d, dict):
        return False
    ov = d.get("overrides")
    if not isinstance(ov, dict) or not isinstance(ov.get(day), dict):
        return False
    meta = (d.get("override_meta") or {}).get(day)
    ids = override_meta_ids(meta)
    if not ids:
        return True  # 旧数据没有 meta：保留兼容
    by_id = {str(x.get("id") or ""): x for x in (d.get("items") or [])}
    for eid in ids:
        x = by_id.get(eid)
        if (x is None
                or str(x.get("status") or "active") != "active"
                or x.get("enabled", True) is False
                or str(x.get("date") or "") != str(day)):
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
