"""频道隔离的临时日程 ↔ 频道笔记 / 约定 联动。

- 约定（commitments.json，scope=chat_key，带 due）→ 在该频道临时事件里排一条
  关联 event（source=commitment / source_id=约定 id）；
- 频道笔记（tier4 note，scope=chat_key）里能识别出日期（必要时还有时间/「七点半」）
  的，也排一条关联 event（source=note / source_id=笔记 id）；
- 来源状态变化（约定 done/cancelled/expired/superseded、笔记被删/过期）或事件时间
  已过 → 把关联事件按规则标识为 expired（保留条目 + expired_at + expire_reason）。
- 所有事件只写该 chat_key 自己的 life_temp 文件，不跨频道、不改全局 life_state。
"""

from __future__ import annotations

import hashlib
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import commitments as _cm
from . import life_temp as _lt

_CN_DIGITS = {
    "零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_PERIOD_ADD12 = ("下午", "傍晚", "晚上", "夜里", "深夜", "今晚")
_NOTE_PLAN_WORDS = (
    "约定", "约好", "约了", "约着", "之约", "约", "答应", "说好",
    "碰面", "见面", "集合", "一起", "请客", "请我", "带我",
    "欠", "安排", "行程", "出差", "开会", "活动", "预约", "报名",
)


def _apply_period(h: int, period: str) -> int:
    if period in ("下午", "傍晚"):
        if h < 12:
            h += 12
    elif period in ("晚上", "夜里", "深夜", "今晚"):
        if h == 12:
            h = 0
        elif h < 12:
            h += 12
    elif period == "中午" and h < 11:
        h += 12
    elif period == "凌晨" and h == 12:
        h = 0
    return h


def _cn_int(text: str) -> Optional[int]:
    s = str(text or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if "十" in s:
        left, right = s.split("十", 1)
        tens = 1 if left == "" else _CN_DIGITS.get(left)
        ones = 0 if right == "" else _CN_DIGITS.get(right)
        if tens is None or ones is None:
            return None
        return tens * 10 + ones
    if all(ch in _CN_DIGITS for ch in s):
        n = 0
        for ch in s:
            n = n * 10 + _CN_DIGITS[ch]
        return n
    return None


def parse_time_text(text: str) -> Optional[Tuple[int, int]]:
    """从文本里猜一个时间窗（HH:MM → 分钟）。找不到返回 None。

    支持 19:30、晚上7点、下午三点、七点半、7点30；没给结束时间时默认 60 分钟。
    """
    t = str(text or "")
    m = re.search(r"(凌晨|清晨|早上|上午|中午|下午|傍晚|晚上|夜里|深夜|今晚)?"
                  r"\s*([0-9]{1,2}|[零一二两三四五六七八九十]{1,3})\s*[点時时]"
                  r"\s*(半|\d{1,2})?\s*分?", t)
    if m:
        period = m.group(1) or ""
        tail = m.group(3) or ""
        # 过滤「细一点 / 早一点 / 差一点」这类程度副词，不是时间
        before = t[max(0, m.start() - 1):m.start()]
        if (m.group(2) == "一" and not period and not tail
                and before and before in "细微差多少快慢早晚好大小高低长短深浅有再"):
            m = None
    if m:
        period = m.group(1) or ""
        h = _cn_int(m.group(2))
        if h is None:
            return None
        tail = m.group(3) or ""
        if tail == "半":
            mi = 30
        elif tail:
            mi = int(tail)
        else:
            mi = 0
        h = _apply_period(h, period)
        if 0 <= h <= 23 and 0 <= mi <= 59:
            start = h * 60 + mi
            return start, min(1440, start + 60)
    # 冒号格式也要读前面的时段词：下午3:30 → 15:30
    m = re.search(r"(凌晨|清晨|早上|上午|中午|下午|傍晚|晚上|夜里|深夜|今晚)?"
                  r"\s*([01]?\d|2[0-3])[:：]([0-5]\d)", t)
    if m:
        period = m.group(1) or ""
        h = _apply_period(int(m.group(2)), period)
        start = h * 60 + int(m.group(3))
        return start, min(1440, start + 60)
    return None


def parse_date_text(text: str, today: Optional[date] = None,
                    roll_year: bool = True) -> Optional[str]:
    """优先显式 YYYY-MM-DD / M月D日，再退回 commitments.parse_due 的今天/明天/周几。

    roll_year=False 时，M月D日没有年份就按 today 所在年份，不自动滚到下一年
    （频道笔记记录的是当时发生/约定的事，不应把旧日期猜成未来）。
    """
    today = today or date.today()
    t = str(text or "")
    m = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", t)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
        except ValueError:
            pass
    m = re.search(r"(\d{1,2})月(\d{1,2})[日号]", t)
    if m:
        try:
            mo, dd = int(m.group(1)), int(m.group(2))
            y = today.year + (1 if roll_year and (mo, dd) < (today.month, today.day) else 0)
            return date(y, mo, dd).isoformat()
        except ValueError:
            pass
    try:
        # parse_due 对「月日」仍可能滚年；M月D日 已在上面用 roll_year 处理
        return _cm.parse_due(t, base=today)
    except Exception:  # noqa: BLE001
        return None


def _hash_source(parts: str) -> str:
    return hashlib.sha1(str(parts or "").encode("utf-8")).hexdigest()[:24]


def _make_id(source: str, source_id: str) -> str:
    return "lt_" + hashlib.sha1(f"{source}|{source_id}".encode("utf-8")).hexdigest()[:8]


def _note_schedule(note: Dict[str, Any], today: date) -> Optional[Dict[str, Any]]:
    nid = str(note.get("id") or "").strip()
    if not nid:
        return None
    title = str(note.get("title") or "").strip()
    content = str(note.get("content") or "").strip()
    text = f"{title} {content}"
    if not any(w in text for w in _NOTE_PLAN_WORDS):
        return None
    # 相对日期固定在笔记创建时间；编辑旧笔记刷新 updated_at 不应让「明天」漂移
    base_ts = int(note.get("created_at") or 0) or int(note.get("updated_at") or 0)
    base_dt = datetime.fromtimestamp(base_ts) if base_ts else datetime.now()
    day = parse_date_text(text, base_dt.date(), roll_year=False)
    tm = parse_time_text(text)
    if not day and tm:
        # 只写了「七点半」没写日期：按笔记时间落到当天/次日（之后再按今天过滤）
        cand = base_dt.date()
        if tm[0] <= base_dt.hour * 60 + base_dt.minute:
            cand = cand + timedelta(days=1)
        day = cand.isoformat()
    if not day:
        return None
    if tm:
        start, end = tm
        all_day = False
    else:
        start, end = 0, 24 * 60
        all_day = True
    return {
        "id": _make_id("note", nid),
        "source": "note", "source_id": nid,
        "source_hash": _hash_source(
            f"{title}|{content}|{note.get('expire_at') or 0}|{base_ts}"),
        "label": title or "笔记", "date": day,
        "start": _lt._fmt(start), "end": _lt._fmt(end),
        "start_min": start, "end_min": end, "all_day": all_day,
        "doing": title or content[:40],
        "place": "", "note": content[:80],
        "kind": "", "status": "active",
        "enabled": True,
    }


def _commitment_schedule(cm: Dict[str, Any], today: date) -> Optional[Dict[str, Any]]:
    cid = str(cm.get("id") or "").strip()
    if not cid:
        return None
    text = str(cm.get("text") or "").strip()
    day = str(cm.get("due") or "").strip() or parse_date_text(text, today)
    if not day:
        return None
    try:
        day = datetime.strptime(day, "%Y-%m-%d").date().isoformat()
    except ValueError:
        return None
    tm = parse_time_text(text)
    if tm:
        start, end = tm
        all_day = False
    else:
        start, end = 0, 24 * 60
        all_day = True
    return {
        "id": _make_id("commitment", cid),
        "source": "commitment", "source_id": cid,
        "source_hash": _hash_source(f"{text}|{day}"),
        "label": "约定", "date": day,
        "start": _lt._fmt(start), "end": _lt._fmt(end),
        "start_min": start, "end_min": end, "all_day": all_day,
        "doing": text[:120] or "约定", "place": "", "note": "来自约定",
        "kind": "", "status": "active", "enabled": True,
    }


def _expire(item: Dict[str, Any], reason: str, now_ts: float) -> bool:
    if str(item.get("status") or "active") != "active":
        return False
    item["status"] = "expired"
    item["expired_at"] = int(now_ts)
    item["expire_reason"] = reason[:80]
    return True


def _spec_future(spec: Dict[str, Any], today_s: str, now_minute: int) -> bool:
    """该排期是否尚未过去（今天的全天事件算今天有效；定时事件看 end_min）。"""
    day = str(spec.get("date") or "")
    if day < today_s:
        return False
    if day > today_s:
        return True
    if spec.get("all_day"):
        return True
    return now_minute < int(spec.get("end_min") or 0)


def _apply_spec(item: Dict[str, Any], spec: Dict[str, Any]) -> bool:
    changed = False
    for k in ("label", "date", "start", "end", "start_min", "end_min", "all_day",
              "doing", "place", "note", "kind", "source", "source_id", "source_hash"):
        if k in spec and item.get(k) != spec.get(k):
            item[k] = spec.get(k)
            changed = True
    if item.get("status") != "active":
        item["status"] = "active"
        item["expired_at"] = 0
        item["expire_reason"] = ""
        changed = True
    if not item.get("enabled", True):
        item["enabled"] = True
        changed = True
    return changed


def sync_channel(data_dir: Path, chat_key: str, notes: List[Dict[str, Any]],
                 commitments_data: Dict[str, Any], *, now: Optional[float] = None) -> Dict[str, Any]:
    """把当前频道的 notes / commitments 同步进该频道的临时事件，并按规则标识过期。"""
    chat_key = str(chat_key or "").strip()
    if not chat_key:
        return {"changed": False, "created": 0, "updated": 0, "expired": 0}
    now_ts = float(now or time.time())
    now_dt = datetime.fromtimestamp(now_ts)
    today = now_dt.date()
    today_s = today.isoformat()
    now_minute = now_dt.hour * 60 + now_dt.minute
    d = _lt.load(data_dir, chat_key)
    items = d.get("items") or []
    changed = False
    created = updated = expired = 0
    affected: Dict[str, set] = {}

    def _mark(day: Any, eid: Any) -> None:
        _day = str(day or "").strip()
        _eid = str(eid or "").strip()
        if _day and _eid:
            affected.setdefault(_day, set()).add(_eid)

    notes_by_id: Dict[str, Dict[str, Any]] = {}
    for n in notes or []:
        if not isinstance(n, dict):
            continue
        if str(n.get("kind") or "note") != "note":
            continue
        if str(n.get("scope") or "") != chat_key:
            continue
        nid = str(n.get("id") or "").strip()
        if nid:
            notes_by_id[nid] = n

    cm_by_id: Dict[str, Dict[str, Any]] = {}
    for c in (commitments_data or {}).get("items") or []:
        if isinstance(c, dict) and str(c.get("scope") or "") == chat_key:
            cid = str(c.get("id") or "").strip()
            if cid:
                cm_by_id[cid] = c

    # ① 过期规则：来源状态 / 时间已过
    for it in items:
        if str(it.get("status") or "active") != "active":
            continue
        reason = ""
        src = str(it.get("source") or "")
        sid = str(it.get("source_id") or "")
        if src == "commitment":
            c = cm_by_id.get(sid)
            if c is None:
                reason = "来源约定已删除"
            elif str(c.get("status") or "pending") != "pending":
                reason = {
                    "done": "约定已完成", "cancelled": "约定已取消",
                    "expired": "约定已过期", "superseded": "约定已改约",
                }.get(str(c.get("status")), "约定已了结")
        elif src == "note":
            n = notes_by_id.get(sid)
            if n is None:
                reason = "来源笔记已删除"
            else:
                exp = int(n.get("expire_at") or 0)
                if exp and now_ts >= exp:
                    reason = "来源笔记已过期"
        if not reason:
            day = str(it.get("date") or "")
            if day and day < today_s:
                reason = "时间已过"
            elif day == today_s and not it.get("all_day"):
                if now_minute >= int(it.get("end_min") or 0):
                    reason = "时间已过"
        if reason and _expire(it, reason, now_ts):
            changed = True
            expired += 1
            _mark(it.get("date"), it.get("id"))

    def _find(src: str, sid: str) -> Optional[Dict[str, Any]]:
        for x in items:
            if str(x.get("source") or "") == src and str(x.get("source_id") or "") == sid:
                return x
        return None

    # ② 同步约定
    for cid, c in cm_by_id.items():
        if str(c.get("status") or "pending") != "pending":
            continue
        spec = _commitment_schedule(c, today)
        it = _find("commitment", cid)
        if spec is None:
            if it is not None and _expire(it, "来源约定没有可排期的时间", now_ts):
                changed = True; expired += 1
                _mark(it.get("date"), it.get("id"))
            continue
        if not _spec_future(spec, today_s, now_minute):
            if it is not None and _expire(it, "来源排期已过", now_ts):
                changed = True; expired += 1
                _mark(it.get("date"), it.get("id"))
            continue
        if it is None:
            new_item, err = _lt.validate_item(spec)
            if not err and new_item:
                items.append(new_item); changed = True; created += 1
        elif _apply_spec(it, spec):
            changed = True; updated += 1
            _mark(it.get("date"), it.get("id"))

    # ③ 同步频道笔记（有明确日期才排）
    for nid, n in notes_by_id.items():
        it = _find("note", nid)
        if int(n.get("min_favor") or 0) > 0:
            # 笔记有好感门槛：不自动排进共享临时事件，避免低分用户通过临时块看到内容
            if it is not None and _expire(it, "来源笔记设置了好感门槛", now_ts):
                changed = True; expired += 1
                _mark(it.get("date"), it.get("id"))
            continue
        exp = int(n.get("expire_at") or 0)
        if exp and now_ts >= exp:
            continue
        spec = _note_schedule(n, today)
        if spec is None:
            if it is not None and _expire(it, "来源笔记没有可排期的时间", now_ts):
                changed = True; expired += 1
                _mark(it.get("date"), it.get("id"))
            continue
        if not _spec_future(spec, today_s, now_minute):
            if it is not None and _expire(it, "来源排期已过", now_ts):
                changed = True; expired += 1
                _mark(it.get("date"), it.get("id"))
            continue
        if it is None:
            new_item, err = _lt.validate_item(spec)
            if not err and new_item:
                items.append(new_item); changed = True; created += 1
        elif _apply_spec(it, spec):
            changed = True; updated += 1
            _mark(it.get("date"), it.get("id"))

    for _day, _ids in affected.items():
        if _lt.drop_override_if_event(d, _day, _ids):
            changed = True
    # 防御：override 的参与事件已过期/停用/不存在/改期 → 让 override 失效
    ov_all = d.get("overrides")
    if isinstance(ov_all, dict):
        for _day in list(ov_all.keys()):
            if not _lt.override_valid(d, _day):
                if _lt.drop_override(d, _day):
                    changed = True
    d["items"] = items
    if changed:
        _lt.save(data_dir, chat_key, d)
    return {"changed": changed, "created": created, "updated": updated, "expired": expired}
