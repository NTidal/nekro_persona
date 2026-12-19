"""临时邀约（突发临时事件）的赴约评估。

在「临时事件 add」真正写入前，按硬规则 + 软因素判断：
- 硬规则：日期/时间已过、离开始太近、安静时段、与本频道临时事件重叠、
  与当天日程里的上课/工作/睡觉重叠、当天突发邀约数量超限；
- 软因素：当前体力/心情偏低、与对方好感低于阈值（软拒绝可用 force 越过；
  硬冲突不可越过）。

只返回决策，不改任何文件。实际保存与日程覆写由 plugin 完成。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple

from . import life as _life

_DEFAULTS: Dict[str, Any] = {
    "eval_enabled": True,
    "min_lead_minutes": 30,
    "daily_limit": 2,
    "quiet_start": "23:00",
    "quiet_end": "07:00",
    "energy_min": 25,
    "mood_min": -25,
    "favor_min": 0,
}


def _hhmm_minutes(value: Any, default: int) -> int:
    s = str(value or "").strip().replace("：", ":")
    if ":" in s:
        parts = s.split(":", 1)
        try:
            h, m = int(parts[0]), int(parts[1])
        except (TypeError, ValueError):
            return default
        if 0 <= h < 24 and 0 <= m < 60:
            return h * 60 + m
    return default


def _quiet_overlap(start: int, end: int, qs: int, qe: int) -> bool:
    if qs == qe:
        return False
    if qs < qe:
        return start < qe and end > qs
    # 跨午夜：[qs, 24:00) ∪ [00:00, qe)
    return end > qs or start < qe


def _seg_values(seg: Any) -> Optional[Tuple[int, int, str]]:
    if isinstance(seg, dict):
        return (int(seg.get("start") or seg.get("start_min") or 0),
                int(seg.get("end") or seg.get("end_min") or 0),
                str(seg.get("doing") or ""))
    if isinstance(seg, (tuple, list)) and len(seg) >= 3:
        return int(seg[0]), int(seg[1]), str(seg[2] or "")
    return None


def evaluate_event(item: Dict[str, Any], *, now: Optional[datetime] = None,
                   segments: Optional[List[Any]] = None,
                   existing: Optional[List[Dict[str, Any]]] = None,
                   favor_score: int = 0, energy: int = 72, mood: int = 0,
                   settings: Optional[Dict[str, Any]] = None,
                   force: bool = False) -> Dict[str, Any]:
    """返回 {decision: accept|counter|decline, hard, code, reasons, soft_reasons, forced}。"""
    cfg = dict(_DEFAULTS)
    cfg.update(settings or {})
    if not bool(cfg.get("eval_enabled", True)):
        return {"decision": "accept", "hard": False, "code": "disabled",
                "reasons": [], "soft_reasons": [], "forced": False}
    now = now or datetime.now()
    today = now.date()
    day_s = str((item or {}).get("date") or "")
    try:
        day = date.fromisoformat(day_s)
    except ValueError:
        return {"decision": "decline", "hard": True, "code": "bad_date",
                "reasons": ["日期格式不对"], "soft_reasons": [], "forced": False}

    all_day = bool(item.get("all_day"))
    start = int(item.get("start_min") or 0)
    end = int(item.get("end_min") or 0)
    now_minute = now.hour * 60 + now.minute

    hard_reasons: List[str] = []
    codes: List[str] = []
    decision = "accept"
    hard = False

    def _block(code: str, reason: str, kind: str = "counter") -> None:
        nonlocal decision, hard
        hard = True
        codes.append(code)
        hard_reasons.append(reason)
        if decision == "accept":
            decision = kind
        elif kind == "decline":
            decision = "decline"

    if day < today:
        _block("date_past", "这件事的日期已经过去了", "decline")
    if day == today and not all_day:
        if end <= now_minute:
            _block("time_past", "这个时间已经过去了", "decline")
        elif start <= now_minute < end:
            _block("already_started", "这个时间已经开始了，来不及准备", "decline")

    if all_day:
        if decision != "accept":
            return {"decision": decision, "hard": hard, "code": codes[0] if codes else "",
                    "reasons": hard_reasons[:4], "soft_reasons": [], "forced": False}
        return {"decision": "accept", "hard": False, "code": "all_day",
                "reasons": [], "soft_reasons": [], "forced": False}

    if decision == "accept":
        lead = int(cfg.get("min_lead_minutes", 30) or 0)
        if day == today and lead > 0:
            until = start - now_minute
            if 0 <= until < lead:
                _block("too_sudden", f"太突然了，离开始只剩 {until} 分钟", "decline")

        qs = _hhmm_minutes(cfg.get("quiet_start"), 23 * 60)
        qe = _hhmm_minutes(cfg.get("quiet_end"), 7 * 60)
        if _quiet_overlap(start, end, qs, qe):
            _block("quiet_hours", "那个点太晚了，或者还没起来", "counter")

        # 同频道已有临时事件（忽略全天提醒；同 id 不跟自己比）
        for ex in existing or []:
            if not isinstance(ex, dict):
                continue
            if str(ex.get("status") or "active") != "active" or ex.get("enabled", True) is False:
                continue
            if str(ex.get("id") or "") == str(item.get("id") or ""):
                continue
            if str(ex.get("date") or "") != day_s or ex.get("all_day"):
                continue
            es, ee = int(ex.get("start_min") or 0), int(ex.get("end_min") or 0)
            if max(es, start) < min(ee, end):
                _block("conflict_temp", "这个时间已经有临时安排了", "counter")
                break

        # 当天日程里的上课/工作/睡觉段
        for raw_seg in segments or []:
            vals = _seg_values(raw_seg)
            if vals is None:
                continue
            a, b, doing = vals
            if max(a, start) >= min(b, end):
                continue
            kind = _life._activity_kind(doing, a)
            if kind == "sleep":
                _block("conflict_sleep", "这个时间正在睡觉", "counter")
                break
            if kind == "work":
                _block("conflict_work", "这个时间要上课/做实验/忙正事", "counter")
                break

        limit = int(cfg.get("daily_limit", 2) or 0)
        if limit > 0:
            cnt = 0
            for ex in existing or []:
                if not isinstance(ex, dict):
                    continue
                if str(ex.get("status") or "active") != "active" or ex.get("enabled", True) is False:
                    continue
                if ex.get("all_day") or str(ex.get("date") or "") != day_s:
                    continue
                # 只数人工接受的突发邀约；笔记/约定同步事件不算
                if str(ex.get("source") or "").strip():
                    continue
                if str(ex.get("id") or "") == str(item.get("id") or ""):
                    continue
                cnt += 1
            if cnt >= limit:
                _block("daily_limit", f"当天已经应了 {cnt} 场临时约，排不过来了", "decline")

    if decision != "accept":
        return {"decision": decision, "hard": True, "code": codes[0] if codes else "",
                "reasons": hard_reasons[:4], "soft_reasons": [], "forced": False}

    # 软因素：当前体力/心情（只在当天有意义）+ 好感（任何日期）
    soft_reasons: List[str] = []
    energy_min = int(cfg.get("energy_min", 25) or 0)
    mood_min = int(cfg.get("mood_min", -25) if cfg.get("mood_min") is not None else -25)
    favor_min = int(cfg.get("favor_min", 0) or 0)
    if day == today:
        if energy_min > 0 and int(energy) < energy_min:
            soft_reasons.append(f"今天体力只剩 {int(energy)}，有点撑不住")
        if mood_min > -100 and int(mood) < mood_min:
            soft_reasons.append(f"今天心情偏低（{int(mood)}），不太想临时出门")
    if favor_min > 0 and int(favor_score) < favor_min:
        soft_reasons.append(f"关系还没到能随便临时约的程度（好感 {int(favor_score)}）")

    if soft_reasons:
        if force:
            return {"decision": "accept", "hard": False, "code": "forced_soft",
                    "reasons": [], "soft_reasons": soft_reasons, "forced": True}
        return {"decision": "decline", "hard": False, "code": "soft_state",
                "reasons": soft_reasons[:3], "soft_reasons": soft_reasons, "forced": False}
    return {"decision": "accept", "hard": False, "code": "ok",
            "reasons": [], "soft_reasons": [], "forced": False}
