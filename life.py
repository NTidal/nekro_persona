"""生活时间轴（B1 地基）—— 给角色一条「日子在往前走」的线。

被 `plugin.py` 装配，负责三件事：

- **一天的骨架**：今天在哪里过、两段小插曲、十几段「此刻在做什么」
- **身体的手感**：能量 / 心情词 / 身上那点小状况（纯本地算，不花 token）
- **昨夜的一点残影**：梦，只用来解释「醒来时的状态」，不进正文叙事

设计要点（与 persona 既有模块保持一致）：

- **数据驱动**：场景 / 插曲 / 状况词全部来自 `backgrounds/life.json`，内置包只作兜底；
  和 `favor.json` 的 `mood_bands` 同一个思路 —— 文案归运营，逻辑归代码
- **确定性可复现**：同一天 + 同一份冷却历史 → 抽出同一张卡（`blake2b(date|salt)` 播种），
  便于复现「昨天为什么这么说」，也避免同进程内重复抽签
- **不信任模型输出**：模型给的时间段一律过 `validate_plan()`（段数 / 空档 / 覆盖率），
  不合格先试着 `repair_plan()` 接缝，接不上就老实说今天没什么安排
- **来源可追溯**：每份日程带 `source`（`model` / `repaired` / `template`），
  兜底日渲染成含糊措辞，绝不假装「今天过得很具体」
- **作用域是全局**：她在不同人面前心情可以不同（那是 mood），
  但「今天在做什么」只有一份 —— 否则会出现"同时在不同人面前过不同日子"
- 本模块**不 import plugin.py**，外部依赖全部注入 `Engine`，单测脱离容器也能跑

`LIFE_ENABLED` 默认关闭：B1 只铺地基，注入合并与三向联动由后续批次接上。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

from nekro_agent.core.logger import get_sub_logger

logger = get_sub_logger("persona_life")

# ---------------- 常量 ----------------

STATE_KEY = "life_state"           # global 作用域：一份人生
HISTORY_KEY = "life_history"       # 场景 / 插曲的冷却历史
GLOBAL_CHAT_KEY = "global"

SCENE_COOLDOWN = 6                 # 最近 N 次用过的场景不再抽
INTERLUDE_COOLDOWN = 10            # 最近 N 段用过的插曲不再抽
INTERLUDE_PER_DAY = 2

PLAN_MIN_SEGMENTS = 12             # 「像样的一天」至少这么多段
PLAN_MAX_SEGMENTS = 20
PLAN_MAX_GAP_MIN = 240             # 相邻两段之间的空档上限（分钟）
PLAN_MIN_COVER_MIN = 1200          # 各段时长之和至少 20 小时
MERGE_SLACK_MIN = 15               # 修补时把 ≤15 分钟的小缝直接接上

ENERGY_TICK_SECONDS = 600
BLOCK_LINE_CAP = 60
BLOCK_BODY_CAP = 380

# 注入路径的开销：每轮都读一次 store 不值得，渲染结果按频道缓存一会儿。
# 60 秒足够覆盖同一轮的多条消息，又不至于让「此刻」明显落后于时间。
BLOCK_CACHE_TTL = 60

SALT = "persona-life-v1"           # 换掉它就换一整套抽签结果（内容包换代时用）


# ---------------- 小工具 ----------------

def _now() -> float:
    return time.time()


def _today(now: Optional[datetime] = None) -> str:
    return (now or datetime.now()).strftime("%Y-%m-%d")


def _clip_seg_mood(raw: Any) -> int:
    """把模型给的段级 mood 夹到 ±MOOD_SEG_CAP。非数字一律 0（不猜）。"""
    try:
        value = int(round(float(raw)))
    except (TypeError, ValueError):
        return 0
    return max(-MOOD_SEG_CAP, min(MOOD_SEG_CAP, value))


def _squeeze(text: Any, cap: int = 100) -> str:
    """压成单行 —— 注入块里出现换行会把条目结构撕开。"""
    return " ".join(str(text or "").split())[:cap]


def _flatten_text(raw: Any, cap: int = 24) -> str:
    """把"可能不是字符串"的字段压成一句话。

    实测模型有时把 feel 写成数组 ``["松", "困"]`` —— 直接 str() 会得到
    ``['松', '困']`` 这种东西出现在页面上，所以这里单独归一化。
    """
    if isinstance(raw, (list, tuple)):
        parts = [_squeeze(x, 12) for x in raw]
        return "、".join(p for p in parts if p)[:cap]
    text = _squeeze(raw, cap)
    if text.startswith("[") and text.endswith("]") and ("'" in text or '"' in text):
        inner = text[1:-1]
        parts = [_squeeze(x.strip().strip("'\""), 12) for x in inner.split(",")]
        text = "、".join(p for p in parts if p)[:cap]
    return text


def _hhmm(minute_of_day: int) -> str:
    total = int(minute_of_day)
    if total == 24 * 60:                 # 一天的收尾写成 24:00，不是 00:00
        return "24:00"
    total %= 24 * 60
    return f"{total // 60:02d}:{total % 60:02d}"


def _minute(text: str) -> Optional[int]:
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(text or ""))
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    # 24:00 是合法收尾（模型很爱这么写）；24:30 之类不认
    if hour == 24 and minute == 0:
        return 24 * 60
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour * 60 + minute


def _seed(*parts: Any) -> int:
    raw = "|".join(str(p) for p in parts)
    return int.from_bytes(hashlib.blake2b(raw.encode("utf-8"), digest_size=8).digest(), "big")


def _rng(*parts: Any) -> random.Random:
    return random.Random(_seed(SALT, *parts))


def _loose_json(raw: Optional[str]) -> Any:
    """从模型输出里抠 JSON：容忍 ``` 围栏与前后废话。"""
    if not raw:
        return None
    text = str(raw).strip()
    fence = re.search(r"```(?:json)?\s*(.+?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    for left, right in (("{", "}"), ("[", "]")):
        i, j = text.find(left), text.rfind(right)
        if i != -1 and j > i:
            try:
                return json.loads(text[i:j + 1])
            except Exception:  # noqa: BLE001
                continue
    return None


try:  # 节假日是可选增强，装不上就工作日 / 周末二分
    import chinese_calendar as _cal  # type: ignore
except Exception:  # noqa: BLE001
    _cal = None

_WEEKDAY = "一二三四五六日"


def day_label(now: Optional[datetime] = None) -> str:
    """如「2026-06-15 周一 工作日 14:30」。判定失败不抛错。"""
    cur = now or datetime.now()
    kind = "周末" if cur.weekday() >= 5 else "工作日"
    if _cal is not None:
        try:
            holiday = None
            try:
                detail = _cal.get_holiday_detail(cur.date())
                holiday = detail[1] if detail and detail[1] else None
            except Exception:  # noqa: BLE001
                holiday = None
            if _cal.is_holiday(cur.date()) and holiday:
                kind = f"法定节假日（{holiday}）"
            elif _cal.is_holiday(cur.date()):
                kind = "假日"
            elif _cal.is_workday(cur.date()) and cur.weekday() >= 5:
                kind = "调休工作日"
        except Exception:  # noqa: BLE001
            pass
    return f"{cur.strftime('%Y-%m-%d')} 周{_WEEKDAY[cur.weekday()]} {kind} {cur.strftime('%H:%M')}"


# ---------------- 词元包（种子式内容：抽词，不抽整句） ----------------
#
# 为什么不做"整句池"：整句池里每一句都是作者的世界观，抽到即定型；
# 而词元池只提供**在世界观之内**的名词与动作，句子交给模型按当天语境去串 ——
# 既能每天不重样（组合数上万），又天然不会冒出"上班打卡"这类不存在的场景。

@dataclass(frozen=True)
class WorldPack:
    """一个角色的生活词元。字段全可空，空则回落内置通用包。"""

    setting: str = ""                       # 一句世界设定（写进提示词）
    places: Tuple[str, ...] = ()            # 在哪：星炬学院、食堂、绿洲边…
    props: Tuple[str, ...] = ()             # 手里有什么：终端、数据坞、旧磁带…
    verbs: Tuple[str, ...] = ()             # 会做的事：听课、做同步率练习、修终端…
    feels: Tuple[str, ...] = ()             # 体感词：沉、钝、松快、心里发空…
    events: Tuple[str, ...] = ()            # 可能发生的小事：终端收到旧消息…
    forbidden: Tuple[str, ...] = ()         # 这个世界里不存在的东西（上班/打卡/通勤…）

    def usable(self) -> bool:
        return bool(self.places and self.verbs)


#: 内置默认禁词（"现代都市日常"口径）。可在 life.json 里整体替换。
DEFAULT_FORBIDDEN: Tuple[str, ...] = (
    "上班", "下班", "打卡", "通勤", "开会", "同事", "领导", "工位",
    "加班", "公司", "办公室", "地铁", "公交", "外卖", "便利店", "工资", "房贷",
)

BUILTIN_WORLD = WorldPack(
    setting="普通人的日常：待在屋里、出门办点事、吃饭、发呆。",
    places=("屋子里", "窗边", "楼下", "街角", "常去的店", "半路的站台"),
    props=("杯子", "书", "手机", "钥匙", "袋子", "外套"),
    verbs=("待着", "整理东西", "出门一趟", "煮点吃的", "发呆", "翻旧东西", "走了一段路"),
    feels=("沉", "钝", "松快", "发闷", "暖", "心里发空", "有点烦", "安宁"),
    events=("碰到一件小事打断了安排", "翻出很久没碰的东西", "外面天气变了",
            "听到别人聊起一件事", "临时改了主意", "多花了不少时间"),
    forbidden=("上班", "下班", "打卡", "通勤", "开会", "同事", "领导", "工位",
               "加班", "公司", "办公室", "地铁", "公交", "外卖", "便利店", "工资", "房贷"),
)


def load_world_pack() -> WorldPack:
    """读 ``backgrounds/life.json`` 的 ``world`` 段；缺什么就用内置包补什么。"""
    path = None
    try:
        from . import memory as _mem

        getter = getattr(_mem, "_bg_dir", None)
        path = getter() / "life.json" if callable(getter) else None
    except Exception:  # noqa: BLE001
        path = None
    payload: Dict[str, Any] = {}
    if path is not None:
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                payload = loaded.get("world") if isinstance(loaded.get("world"), dict) else {}
        except Exception:  # noqa: BLE001
            payload = {}

    # ⚠️ 禁词表以**文件为准**：只要 life.json 里出现了 forbidden 键（哪怕是空数组），
    #    就用文件里的，不再并内置那份。理由：内置那份是"现代都市日常"的默认值，
    #    真要去演一个城市上班族时，这份禁词必须能整体换掉 —— 锁死就没法换。
    #    键不存在（老文件/只写了别的字段）时才回落内置默认值。
    has_forbidden = isinstance(payload.get("forbidden"), list)

    def words(key: str, fallback: Tuple[str, ...], cap: int = 40) -> Tuple[str, ...]:
        rows = []
        for item in (payload.get(key) or []):
            text = _squeeze(item, 24)
            if text and text not in rows:
                rows.append(text)
            if len(rows) >= cap:
                break
        return tuple(rows) or fallback

    return WorldPack(
        setting=_squeeze(payload.get("setting"), 200) or BUILTIN_WORLD.setting,
        places=words("places", BUILTIN_WORLD.places),
        props=words("props", BUILTIN_WORLD.props),
        verbs=words("verbs", BUILTIN_WORLD.verbs),
        feels=words("feels", BUILTIN_WORLD.feels),
        events=words("events", BUILTIN_WORLD.events),
        forbidden=(tuple(dict.fromkeys(words("forbidden", ())))
                   if has_forbidden else BUILTIN_WORLD.forbidden),
    )


# ---------------- 人设词元包（preset + tier1 自动抽词，缓存于 life.json） ----------------
#
# 设计（2026-12 定稿）：
# - 来源只有两处：人设预设的性格/习惯小节（preset，w4）、tier1 身份记忆（t1，w3）。
#   tier2/3/4 实测不进：t2 是剧情回忆（时态与情绪尺度都不对）、t3 是世界知识
#   （实测线上实例的 t3 里混着 56 条异世界词条，直接污染日程）、t4 是群友客串。
# - 缓存放 life.json 的 persona_pack 段，按**源的 md5** 失效：源没变零模型成本。
# - 抽出的词过四道校验：禁词表、数字/链接/@、聊天行为词、**原文证据**（反幻觉）。
# - 抽签权重：manual(人工策展) 5 > preset 4 > t1 3；冷却机制与手工词元共用。

PERSONA_SRC_W = {"manual": 5, "preset": 4, "t1": 3}
PERSONA_CAP = 12                                   # 每源每类词数上限

# 自动词元的格式硬闸：QQ 号/链接/@ 提及一律不进日程
_AUTO_WORD_BAD = re.compile(r"\d{5,}|https?://|www\.|\.com|\.git|@")
# 聊天行为词：是对话动作不是生活动作，且部分隐含职场语义（摸鱼≈上班）
_AUTO_WORD_BLOCK = ("摸鱼", "划水", "插科打诨", "贫嘴", "抬杠", "复读", "刷屏",
                     "水群", "潜水", "玩梗", "整活", "发疯文学")

_EXTRACT_SYSTEM = "你在给一个角色的生活日程抽词元。只输出 JSON，不要解释，不要围栏。"

_PRESET_EXTRACT_PROMPT = (
    "从下面这段角色的性格与习惯描述里，抽出能安排进**日常日程**的词元。\n"
    "只抽四类：她感兴趣的物件 props、常做的动作 verbs、"
    "生活里会发生的小事 events、常有的体感 feels。\n"
    "要求：\n"
    "- 每词 ≤10 字，必须是「能写进一天日程」的具体词；\n"
    "- 不要抽象性格词（温柔/嘴硬/傲娇）；\n"
    "- 不要对话与聊天行为词（插科打诨/贫嘴/抬杠/刷屏/@人）；\n"
    "- 不要隐含职场语义的词（摸鱼/划水/下班）；\n"
    "- 不要编造原文没有的词。\n"
    '输出：{"props":[...],"verbs":[...],"events":[...],"feels":[...]} '
    "每类最多 10 个，没有就空数组。\n\n【原文】\n{text}"
)

_T1_EXTRACT_PROMPT = (
    "从身份记忆里抽出她**日常会用到**的两类词：常在的地点 places、珍视或常用的物件 props。\n"
    "要求：每词 ≤10 字；地点要具体（宿舍/食堂/栈道），不要大而空的词（「学校」「地方」）；"
    "物件要她真的会碰的；不要编造原文没有的词。\n"
    '输出：{"places":[...],"props":[...]} 每类最多 10 个。\n\n【原文】\n{text}'
)


def _life_json_path():
    try:
        from pathlib import Path  # noqa: F401  （仅类型提示）

        from . import memory as _mem

        getter = getattr(_mem, "_bg_dir", None)
        return getter() / "life.json" if callable(getter) else None
    except Exception:  # noqa: BLE001
        return None


def _read_life_json() -> Dict[str, Any]:
    path = _life_json_path()
    if path is None:
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _write_life_json(data: Dict[str, Any]) -> bool:
    path = _life_json_path()
    if path is None:
        return False
    try:
        if path.exists():
            path.with_suffix(".json.bak_before_extract").write_bytes(path.read_bytes())
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[life] 写 life.json 失败: {exc!r}")
        return False


def load_persona_words() -> Dict[str, List[Tuple[str, str]]]:
    """读 persona_pack.words → {类: [(词, 来源)]}；旧格式（纯字符串）按 preset 兼容。"""
    data = _read_life_json()
    pack = data.get("persona_pack") if isinstance(data.get("persona_pack"), dict) else {}
    words = pack.get("words") if isinstance(pack, dict) else {}
    out: Dict[str, List[Tuple[str, str]]] = {}
    if not isinstance(words, dict):
        return out
    for cat, rows in words.items():
        if cat not in ("places", "props", "verbs", "feels", "events") or not isinstance(rows, list):
            continue
        items: List[Tuple[str, str]] = []
        for r in rows:
            if isinstance(r, dict):
                w, src = _squeeze(r.get("w"), 24), str(r.get("src") or "preset")
            elif isinstance(r, str):
                w, src = _squeeze(r, 24), "preset"
            else:
                continue
            if w and src in ("preset", "t1"):
                items.append((w, src))
        out[cat] = items
    return out


def _tier1_text(cap: int = 8000) -> str:
    """tier1 身份记忆全文（给抽词用）。与 plugin 的身份段同源，但保留完整条目。"""
    try:
        from . import memory as _mem

        base = getattr(_mem, "_bg_dir", None)() / "tier1"
    except Exception:  # noqa: BLE001
        return ""
    out: List[str] = []
    try:
        for path in sorted(base.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            for e in (data.get("entries") or []) if isinstance(data, dict) else []:
                if not isinstance(e, dict):
                    continue
                text = _squeeze(str(e.get("title") or "") + " " + str(e.get("content") or ""), 200)
                if text:
                    out.append(text)
    except Exception:  # noqa: BLE001
        return ""
    return "；".join(out)[:cap]


def _evidence_ok(word: str, text: str) -> bool:
    """反幻觉闸：词必须能在原文找到依据。

    短词（≤4 字）逐字命中才算；长词按 2-gram 覆盖率 ≥60% 放行 ——
    模型常把「夜深了自然互道晚安」缩写成「夜深道晚安」，逐字会误杀，覆盖率能接住。
    """
    w, body = str(word or ""), str(text or "")
    if not w:
        return False
    if w in body:
        return True
    if len(w) <= 4:
        return False
    grams = [w[i:i + 2] for i in range(len(w) - 1)]
    hit = sum(1 for g in grams if g in body)
    return hit >= int(len(grams) * 0.6 + 0.999)


def _draw_pools() -> Dict[str, List[Tuple[str, str]]]:
    """合并抽签池：手工词元（manual·w5）+ 人设/t1 自动词元；**去重按类**，manual 优先。"""
    pack = load_world_pack()
    persona = load_persona_words()
    pools: Dict[str, List[Tuple[str, str]]] = {}
    for cat, manual in (("places", pack.places), ("props", pack.props),
                        ("verbs", pack.verbs), ("feels", pack.feels),
                        ("events", pack.events)):
        items = [(str(w), "manual") for w in manual if str(w or "").strip()]
        seen = {w for w, _ in items}
        for w, src in persona.get(cat) or []:
            if w and w not in seen:
                items.append((w, src))
                seen.add(w)
        pools[cat] = items
    return pools


def _wpick(rng: random.Random, items: List[Tuple[str, str]], k: int) -> List[Tuple[str, str]]:
    """不放回加权抽签：按来源权重（manual 5 / preset 4 / t1 3）。"""
    pool = [x for x in items if x[0]]
    picked: List[Tuple[str, str]] = []
    for _ in range(min(max(0, k), len(pool))):
        ws = [PERSONA_SRC_W.get(s, 1) for _, s in pool]
        idx = rng.choices(range(len(pool)), weights=ws, k=1)[0]
        picked.append(pool.pop(idx))
    return picked


# ---------------- 旧整句池（保留兼容：没有 world 段的旧 life.json 仍能用） ----------------

@dataclass(frozen=True)
class Scene:
    id: str
    name: str          # 「安静的屋子」
    constraint: str    # 一句约束，写进生成提示词


@dataclass(frozen=True)
class Interlude:
    id: str
    text: str


BUILTIN_SCENES: Tuple[Scene, ...] = (
    Scene("quiet_room", "安静的屋子", "大部分时间待在熟悉的屋子里，节奏很慢。"),
    Scene("errands", "出门办事", "有几件必须出门处理的小事，来回占掉不少时间。"),
    Scene("windowsill", "临窗坐着", "靠窗待着，看外面的光和人来人往。"),
    Scene("rain_inside", "雨天不出门", "雨下了一整天，原本想做的事都往回收。"),
    Scene("one_deadline", "赶一件事", "有件必须今天弄完的事，节奏比平时紧。"),
    Scene("low_battery", "身上不舒服", "整个人提不起劲，做什么都慢半拍。"),
    Scene("visitors", "有人来过", "有人来了一趟，一天被切成前后两半。"),
    Scene("nothing_planned", "什么都没安排", "醒了就随它去，没有计划。"),
)

BUILTIN_INTERLUDES: Tuple[Interlude, ...] = (
    Interlude("old_object", "翻出一样很久没碰过的东西，手上停了一会儿"),
    Interlude("wrong_call", "接到一通打错的电话，对方的声音莫名有点耳熟"),
    Interlude("time_skip", "回过神发现天已经暗了，中间那段记不清"),
    Interlude("stuck", "一件本以为很容易的事卡住了，来回试了几遍"),
    Interlude("praised", "被一个不太熟的人夸了一句"),
    Interlude("spilled", "手一滑碰洒了东西，收拾了好一阵"),
    Interlude("old_song", "听到一首很久没听过的歌，停下来听完了"),
    Interlude("oversleep", "本来只想躺一会儿，结果睡过去了一个钟头"),
    Interlude("sudden_rain", "雨来得突然，原来的安排被迫改掉"),
    Interlude("good_bite", "吃到一样意外好吃的东西，记住了那个味道"),
    Interlude("long_wait", "等了很久，等到后面反而不着急了"),
    Interlude("old_message", "翻到一条很久以前的消息，看了一会儿"),
)

BUILTIN_ACHES: Tuple[Dict[str, Any], ...] = (
    {"label": "肩膀有点酸", "hours": (3, 6)},
    {"label": "脑子有点钝", "hours": (2, 4)},
    {"label": "眼睛发干", "hours": (2, 5)},
    {"label": "手有点凉", "hours": (3, 5)},
    {"label": "胃里空落落的", "hours": (1, 3)},
    {"label": "整个人轻飘飘的", "hours": (2, 4)},
)

#: 每段「初始 mood」的幅度上限。
#: 线上 float（per 频道情绪）常态是 0 或个位数 —— 底子只给 ±5 的话，
#: "今天什么调子"就无处体现。放到 ±40：base 单独也能说清一天的心情，
#: 而好感度判罚只看 float，不会因此全局影响判分。
MOOD_SEG_CAP = 40

MOOD_WORDS_HIGH = ("轻快", "有点期待", "平静", "松松散散", "心情不错")
MOOD_WORDS_LOW = ("有点蔫", "提不起劲", "发闷", "平平的", "懒得动")

# 兜底骨架：刻意含糊，不编造细节
TEMPLATE_DAY: Tuple[Tuple[str, str, str], ...] = (
    ("00:00-07:30", "睡着，夜里偶尔翻个身", "沉"),
    ("07:30-09:30", "醒过来，慢慢把早上过完", "有点钝"),
    ("09:30-12:30", "做点手上的事，中间起身走了走", "平平的"),
    ("12:30-15:00", "停下来歇了一阵，什么也没干", "松"),
    ("15:00-18:30", "接着做，被一件小事分神", "有点烦"),
    ("18:30-21:30", "收尾，顺手整理了一下周围", "松下来"),
    ("21:30-00:00", "安静下来，等这一天过去", "安宁"),
)


def load_content_pack() -> Tuple[Tuple[Scene, ...], Tuple[Interlude, ...], Tuple[Dict[str, Any], ...]]:
    """读 `backgrounds/life.json`；缺文件 / 坏 JSON / 字段不对 → 全部退回内置包。"""
    path = None
    try:
        from . import memory as _mem

        getter = getattr(_mem, "_bg_dir", None)
        path = getter() / "life.json" if callable(getter) else None
    except Exception:  # noqa: BLE001
        path = None
    if path is None:
        return BUILTIN_SCENES, BUILTIN_INTERLUDES, BUILTIN_ACHES
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return BUILTIN_SCENES, BUILTIN_INTERLUDES, BUILTIN_ACHES
    if not isinstance(payload, dict):
        return BUILTIN_SCENES, BUILTIN_INTERLUDES, BUILTIN_ACHES

    scenes: List[Scene] = []
    for item in payload.get("scenes") or []:
        if isinstance(item, dict) and str(item.get("id") or "").strip():
            scenes.append(Scene(str(item["id"]).strip(), _squeeze(item.get("name"), 24),
                                _squeeze(item.get("constraint"), 120)))

    interludes: List[Interlude] = []
    for item in payload.get("interludes") or []:
        if isinstance(item, dict) and str(item.get("id") or "").strip():
            interludes.append(Interlude(str(item["id"]).strip(), _squeeze(item.get("text"), 60)))

    aches: List[Dict[str, Any]] = []
    for item in payload.get("aches") or []:
        if not isinstance(item, dict) or not _squeeze(item.get("label"), 16):
            continue
        hours = item.get("hours") or [2, 5]
        if isinstance(hours, (list, tuple)) and len(hours) == 2:
            aches.append({"label": _squeeze(item.get("label"), 16),
                          "hours": (int(hours[0]), int(hours[1]))})

    return (tuple(scenes) or BUILTIN_SCENES,
            tuple(interludes) or BUILTIN_INTERLUDES,
            tuple(aches) or BUILTIN_ACHES)


# ---------------- 数据结构 ----------------

@dataclass
class Segment:
    start: int                 # 当天第几分钟
    end: int                   # 可 > 1440（跨天）
    doing: str
    feel: str = ""
    mood: int = 0              # 这一段的初始心情底子（±MOOD_SEG_CAP），生成时给

    @property
    def window(self) -> str:
        return f"{_hhmm(self.start)}-{_hhmm(self.end)}"

    def covers(self, minute_of_day: int) -> bool:
        return (self.start <= minute_of_day < self.end
                or self.start <= minute_of_day + 24 * 60 < self.end)


@dataclass
class DayPlan:
    summary: str
    segments: List[Segment]
    source: str = "model"            # model / repaired / template
    built_at: float = field(default_factory=_now)

    def to_json(self) -> Dict[str, Any]:
        return {
            "summary": self.summary,
            "source": self.source,
            "built_at": self.built_at,
            "segments": [{"start": s.start, "end": s.end, "doing": s.doing,
                          "feel": s.feel, "mood": s.mood}
                         for s in self.segments],
        }

    @staticmethod
    def from_json(raw: Any) -> Optional["DayPlan"]:
        if not isinstance(raw, dict) or not isinstance(raw.get("segments"), list):
            return None
        segments: List[Segment] = []
        for item in raw["segments"]:
            if not isinstance(item, dict):
                return None
            try:
                segments.append(Segment(int(item["start"]), int(item["end"]),
                                        _squeeze(item.get("doing"), 120), _flatten_text(item.get("feel"), 24),
                                        _clip_seg_mood(item.get("mood"))))
            except Exception:  # noqa: BLE001
                return None
        if not segments:
            return None
        return DayPlan(_squeeze(raw.get("summary"), 80) or "普通的一天", segments,
                       str(raw.get("source") or "model"), float(raw.get("built_at") or _now()))


@dataclass
class Vitals:
    energy: int = 72
    mood: str = "平静"
    aches: List[Dict[str, Any]] = field(default_factory=list)
    stamped: float = field(default_factory=_now)

    def to_json(self) -> Dict[str, Any]:
        return asdict(self)

    @staticmethod
    def from_json(raw: Any) -> Optional["Vitals"]:
        if not isinstance(raw, dict):
            return None
        try:
            return Vitals(int(raw.get("energy", 72)), _squeeze(raw.get("mood"), 16) or "平静",
                          [a for a in (raw.get("aches") or []) if isinstance(a, dict)],
                          float(raw.get("stamped") or _now()))
        except Exception:  # noqa: BLE001
            return None


@dataclass
class Dream:
    text: str = ""
    mood: str = "平静"
    afterglow: str = ""
    date: str = ""

    def to_json(self) -> Dict[str, Any]:
        return asdict(self)

    @staticmethod
    def from_json(raw: Any) -> Optional["Dream"]:
        if not isinstance(raw, dict):
            return None
        return Dream(_squeeze(raw.get("text"), 500), _squeeze(raw.get("mood"), 16) or "平静",
                     _squeeze(raw.get("afterglow"), 80), str(raw.get("date") or ""))


@dataclass
class DaySeed:
    """今天抽到的词元组合。这是「素材」，不是成品句子。"""

    date: str = ""
    place: str = ""
    prop: str = ""
    verbs: List[str] = field(default_factory=list)
    events: List[str] = field(default_factory=list)
    feels: List[str] = field(default_factory=list)

    def to_json(self) -> Dict[str, Any]:
        return asdict(self)

    @staticmethod
    def from_json(raw: Any) -> Optional["DaySeed"]:
        if not isinstance(raw, dict):
            return None
        return DaySeed(
            date=str(raw.get("date") or ""),
            place=_squeeze(raw.get("place"), 24),
            prop=_squeeze(raw.get("prop"), 24),
            verbs=[_squeeze(x, 24) for x in (raw.get("verbs") or []) if _squeeze(x, 24)],
            events=[_squeeze(x, 40) for x in (raw.get("events") or []) if _squeeze(x, 40)],
            feels=[_squeeze(x, 16) for x in (raw.get("feels") or []) if _squeeze(x, 16)],
        )


def seed_block(seed: Optional[DaySeed], pack: Optional[WorldPack] = None) -> str:
    """把抽到的词元写成「今日素材」块，交给模型去串成具体的生活。"""
    if seed is None:
        return ""
    pack = pack or load_world_pack()
    lines = ["【今日素材（必须用上，不要换成别的场景）】"]
    if pack.setting:
        lines.append(f"世界设定：{pack.setting}")
    if seed.place:
        lines.append(f"在哪：{seed.place}")
    if seed.prop:
        lines.append(f"手边：{seed.prop}")
    if seed.verbs:
        lines.append("会做：" + "、".join(seed.verbs))
    if seed.events:
        lines.append("会发生：" + " / ".join(seed.events))
    if seed.feels:
        lines.append("体感词（挑着用，别全塞进去）：" + "、".join(seed.feels))
    lines.append("要求：把上面的词串成具体的动作与场景，可以加细节，"
                 "但**不要引入这个世界没有的东西**（她不存在于现代职场/校园之外的地方）。")
    return "\n".join(lines)


def world_hits(text: str, pack: Optional[WorldPack] = None) -> List[str]:
    """文本里命中了哪些「这个世界不存在」的词。"""
    pack = pack or load_world_pack()
    body = str(text or "")
    return [w for w in pack.forbidden if w and w in body]


@dataclass
class Card:
    date: str
    scene_id: str
    scene_name: str
    constraint: str
    interludes: List[Interlude] = field(default_factory=list)

    def to_json(self) -> Dict[str, Any]:
        return {"date": self.date, "scene_id": self.scene_id, "scene_name": self.scene_name,
                "constraint": self.constraint,
                "interludes": [{"id": i.id, "text": i.text} for i in self.interludes]}

    @staticmethod
    def from_json(raw: Any) -> Optional["Card"]:
        if not isinstance(raw, dict) or not raw.get("scene_id"):
            return None
        items = [Interlude(str(i.get("id") or ""), _squeeze(i.get("text"), 60))
                 for i in (raw.get("interludes") or []) if isinstance(i, dict)]
        return Card(str(raw.get("date") or ""), str(raw.get("scene_id")),
                    _squeeze(raw.get("scene_name"), 24), _squeeze(raw.get("constraint"), 120), items)


@dataclass
class DayState:
    """一天以上的生活状态。

    ``plans`` 以日期为键，可以同时存今天与后几天的骨架（``LIFE_PLAN_HORIZON``）。
    ``plan`` 是「今天那份」的读写别名 —— 上层（渲染 / 当前时段 / 梦境）不必关心
    一次排了几天，只关心今天。
    """

    date: str = ""                       # 今天（滚动指针）
    plans: Dict[str, DayPlan] = field(default_factory=dict)
    vitals: Optional[Vitals] = None
    dream: Optional[Dream] = None
    seed: Optional[DaySeed] = None
    recent: List[Dict[str, Any]] = field(default_factory=list)   # 最近几天骨架，给"别重复"用

    def __init__(self, date: str = "", plans: Optional[Dict[str, DayPlan]] = None,
                 vitals: Optional[Vitals] = None, dream: Optional[Dream] = None,
                 seed: Optional[DaySeed] = None, recent: Optional[List[Dict[str, Any]]] = None,
                 plan: Optional[DayPlan] = None):
        # 手写 __init__ 而不是让 dataclass 生成：老调用点（含测试）还在写 ``plan=``，
        # 那是「今天这份」的简写，等价于 plans[date]=plan。
        self.date = str(date or "")
        self.plans = dict(plans or {})
        self.vitals = vitals
        self.dream = dream
        self.seed = seed
        self.recent = list(recent or [])
        if plan is not None and self.date:
            self.plans[self.date] = plan

    @property
    def plan(self) -> Optional[DayPlan]:
        return self.plans.get(self.date)

    @plan.setter
    def plan(self, value: Optional[DayPlan]) -> None:
        if value is None:
            self.plans.pop(self.date, None)
        else:
            self.plans[self.date] = value

    def to_json(self) -> Dict[str, Any]:
        return {
            "date": self.date,
            "plans": {d: p.to_json() for d, p in self.plans.items() if p is not None},
            # 兼容：老版本只认 "plan"，写一份今天的进去，回退旧代码时也读得懂
            "plan": self.plan.to_json() if self.plan else None,
            "vitals": self.vitals.to_json() if self.vitals else None,
            "dream": self.dream.to_json() if self.dream else None,
            "seed": self.seed.to_json() if self.seed else None,
            "recent": self.recent[-7:],
        }

    @staticmethod
    def from_json(raw: Any) -> "DayState":
        if not isinstance(raw, dict):
            return DayState()
        date_key = str(raw.get("date") or "")
        plans: Dict[str, DayPlan] = {}
        for day, item in (raw.get("plans") or {}).items():
            plan = DayPlan.from_json(item)
            if plan is not None and str(day):
                plans[str(day)] = plan
        if not plans:
            # 旧数据：只有单日 "plan"，归到 state.date 名下
            legacy = DayPlan.from_json(raw.get("plan"))
            if legacy is not None and date_key:
                plans[date_key] = legacy
        return DayState(
            date=date_key,
            plans=plans,
            vitals=Vitals.from_json(raw.get("vitals")),
            dream=Dream.from_json(raw.get("dream")),
            seed=DaySeed.from_json(raw.get("seed")) or DaySeed.from_json(raw.get("card")),
            recent=[r for r in (raw.get("recent") or []) if isinstance(r, dict)],
        )



def extract_day_objects(raw: str) -> List[Dict[str, Any]]:
    """从（可能被截断的）多日输出里，切出**每个完整的** day 对象。

    为什么需要：三天一批的输出有 3-6k 字，模型撞上 max_tokens 会被拦腰截断。
    没有这一步，一次截断就丢掉全部三天（都退兜底模板）；有了它，
    完整的前两天照样能用，只有被截断的那天走兜底。
    """
    text = str(raw or "")
    out: List[Dict[str, Any]] = []
    i = 0
    while True:
        start = text.find('{"date"', i)
        if start == -1:
            start = text.find('{ "date"', i)
        if start == -1:
            break
        depth, j, in_str, esc = 0, start, False, False
        while j < len(text):
            ch = text[j]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        break
            j += 1
        if depth != 0:
            break                      # 这个对象没闭合 → 后面都不用看了
        try:
            item = json.loads(text[start:j + 1])
        except Exception:              # noqa: BLE001
            item = None
        if isinstance(item, dict):
            out.append(item)
        i = j + 1
    return out

# ---------------- 校验与修补 ----------------

def validate_plan(segments: List[Segment]) -> Tuple[bool, str]:
    """能不能用：段数够、没有大空档、覆盖一整天。返回 (合格, 原因)。"""
    if len(segments) < 3:
        return False, f"段数太少({len(segments)})"
    ordered = sorted(segments, key=lambda s: s.start)
    if ordered[0].start > PLAN_MAX_GAP_MIN:
        return False, f"开头缺 {ordered[0].start} 分钟"
    if any(not s.doing for s in ordered):
        return False, "有空白的段落"
    for prev, cur in zip(ordered, ordered[1:]):
        if cur.start < prev.start:
            return False, "时间段乱序"
        if cur.start - prev.end > PLAN_MAX_GAP_MIN:
            return False, f"{_hhmm(prev.end)}-{_hhmm(cur.start)} 空了太久"
    # 覆盖率按「各段时长之和」算：段与段之间的空档由上面那条单独判，
    # 不能用「下一段起点 - 上一段起点」来累加 —— 那会把空档算成已覆盖时间。
    covered = sum(max(0, min(24 * 60, s.end) - s.start) for s in ordered)
    if covered < PLAN_MIN_COVER_MIN:
        return False, f"只覆盖 {covered} 分钟"
    return True, "ok"


def repair_plan(segments: List[Segment]) -> List[Segment]:
    """能救就救：丢坏段、裁越界、接上相邻的空缝。救不动返回空列表。"""
    usable: List[Segment] = []
    for seg in segments:
        if not seg.doing or seg.end <= seg.start or seg.start >= 1440:
            continue
        usable.append(Segment(max(0, seg.start), min(1440, seg.end), seg.doing, seg.feel))
    if len(usable) < 3:
        return []
    usable.sort(key=lambda s: s.start)
    # 夜里那一段模型经常漏掉（它习惯从早上开排）。补上而不是整份作废：
    # 「00:00-08:10 在睡」是事实，不是编造。
    if usable and usable[0].start > 0:
        head_end = usable[0].start
        usable.insert(0, Segment(0, head_end, "睡着，夜里偶尔翻个身", "沉"))
    if usable and usable[-1].end < 24 * 60:
        usable.append(Segment(usable[-1].end, 24 * 60, "睡下了，等这一天过去", "安宁"))

    merged: List[Segment] = []
    for seg in usable:
        # 只接「真正的小缝」（0 < 空档 ≤ 15 分钟）。
        # ⚠️ 不能把 gap == 0 的相邻段也并掉：一份正常日程里每段本来就是首尾相接的，
        # 那样会一路合并成一段，反而过不了段数下限。
        gap = seg.start - merged[-1].end if merged else 0
        if merged and 0 < gap <= MERGE_SLACK_MIN:
            merged[-1].end = max(merged[-1].end, seg.end)
            if seg.doing and seg.doing not in merged[-1].doing:
                merged[-1].doing = _squeeze(f"{merged[-1].doing}；{seg.doing}", 120)
        else:
            merged.append(seg)
    return merged


def scrub_plan(plan: DayPlan, pack: Optional[WorldPack] = None) -> DayPlan:
    """把命中越界词的段落改写成世界观内的中性说法（只动命中的段）。

    不整天作废的理由：一份 10 段的日程里可能只有 1 段写了"下班路上"，
    其余 9 段都是好的 —— 整天丢掉反而是更大的信息损失。
    """
    pack = pack or load_world_pack()
    place = (pack.places[0] if pack.places else "自己的地方")
    verb = (pack.verbs[0] if pack.verbs else "待着")
    feel = (pack.feels[0] if pack.feels else "平静")
    segments: List[Segment] = []
    for seg in plan.segments:
        if world_hits(f"{seg.doing} {seg.feel}", pack):
            segments.append(Segment(seg.start, seg.end, f"在{place}{verb}", feel))
        else:
            segments.append(seg)
    summary = plan.summary
    if world_hits(summary, pack):
        summary = "普通的一天"
    return DayPlan(summary, segments, source="repaired", built_at=plan.built_at)


def template_plan(summary: str = "没什么安排的一天") -> DayPlan:
    segments: List[Segment] = []
    for window, doing, feel in TEMPLATE_DAY:
        left, right = window.split("-", 1)
        start = _minute(left) or 0
        end = _minute(right) or 24 * 60
        segments.append(Segment(start, end if end > start else end + 24 * 60, doing, feel))
    return DayPlan(summary, segments, source="template")


def recent_doings(recent: List[Dict[str, Any]], days: int = 3) -> List[str]:
    rows = [r for r in (recent or []) if isinstance(r, dict)]
    if not rows or days <= 0:
        return []
    picked = sorted(rows, key=lambda r: str(r.get("date") or ""))[-days:]
    out: List[str] = []
    for row in picked:
        for item in row.get("doings") or []:
            text = _squeeze(item, 40)
            if text:
                out.append(text)
    return out


def avoid_hint(doings: List[str], limit: int = 6) -> str:
    items: List[str] = []
    for text in doings or []:
        text = _squeeze(text, 40)
        if text:
            items.append(text)
        if len(items) >= limit:
            break
    return f"最近几天已经出现过这些安排，别重复：{'、'.join(items)}。" if items else ""


# ---------------- 能量曲线（贴昼夜节律，不是随机游走） ----------------

_HOUR_ENERGY = {
    0: 18, 1: 15, 2: 13, 3: 12, 4: 13, 5: 16,
    6: 26, 7: 42, 8: 58, 9: 70, 10: 78, 11: 80,
    12: 68, 13: 58, 14: 62, 15: 70, 16: 74, 17: 72,
    18: 66, 19: 60, 20: 54, 21: 46, 22: 34, 23: 24,
}


def energy_target(hour: int) -> int:
    """一天里的能量基准：清晨低、上午起、午后小落、傍晚次高、深夜最低。"""
    return int(_HOUR_ENERGY.get(int(hour) % 24, 60))



# ---------------- 三向联动（B3）：状态 → 情绪 / 语气 ----------------

#: 判「她这会儿腾不出手」的动词/状态词。宁可少判：误判会把正常对话压短。
BUSY_MARKERS = ("赶", "一直在做", "忙", "路上", "排队", "睡着", "没空")

#: 判「她这天本来就不顺」的体感词（只看当前段的 feel 与当天 summary）
NEG_FEEL_MARKERS = ("烦", "沉", "闷", "累", "钝", "发空", "发酸", "发紧", "空", "疲", "晃")


@dataclass
class MoodBias:
    """一次情绪波动的「当下权重」。只调幅度与耐久，不改符号。"""

    factor: float = 1.0
    half_life_mult: float = 1.0
    notes: List[str] = field(default_factory=list)

    def describe(self) -> str:
        return "、".join(self.notes) if self.notes else "无调整"


def mood_bias(state: DayState, *, score: int = 0, mood: int = 0,
              now: Optional[datetime] = None) -> MoodBias:
    """此刻该怎么读这句话。返回乘数与半衰期倍数（纯函数，便于单测）。

    四条规则，各自只在"说得通"的时候生效：

    ① **累了就钝**：深夜或能量见底 → 正负都收着（对负向 ×0.8、对正向 ×0.6）。
       累的时候不容易炸，也没力气高兴 —— 比"越累越敏感"更接近真人。
    ② **本来就不顺**：当前时段体感或当天底色偏负 → 负向 ×1.15（同一句话落在坏日子里更重）。
    ③ **熟的人更耐读**：score≥60 → 负向 ×0.85 且衰减半衰期 ×1.5（信任是缓冲，气也散得慢）；
       score<20 → 负向 ×1.15 且半衰期 ×0.8（还不熟，一句越界就够呛，但忘得也快）。
    ④ 乘数钳在 [0.5, 1.35]：单次调整不该由这些旁路因素主导。
    """
    bias = MoodBias()
    cur = now or datetime.now()
    hour = cur.hour
    energy = state.vitals.energy if state.vitals else 70

    # ① 钝化
    if hour >= 23 or hour < 6:
        bias.factor *= 0.8 if mood <= 0 else 0.6
        bias.notes.append("深夜")
    elif energy < 25:
        bias.factor *= 0.8 if mood <= 0 else 0.6
        bias.notes.append(f"体力见底({energy})")

    # ② 坏日子
    glimpse = []
    seg = None
    if state.plan is not None:
        for cand in state.plan.segments:
            if cand.covers(cur.hour * 60 + cur.minute):
                seg = cand
                break
        glimpse.append(state.plan.summary or "")
    if seg is not None:
        glimpse.append(seg.feel or "")
        glimpse.append(seg.doing or "")
    if any(m in " ".join(glimpse) for m in NEG_FEEL_MARKERS):
        if mood <= 0:
            bias.factor *= 1.15
            bias.notes.append("今天本来就不顺")

    # ③ 关系深浅
    if score >= 60:
        if mood <= 0:
            bias.factor *= 0.85
            bias.half_life_mult *= 1.5
            bias.notes.append("关系深(缓冲)")
    elif score < 20:
        if mood <= 0:
            bias.factor *= 1.15
            bias.half_life_mult *= 0.8
            bias.notes.append("还不熟")

    # ⑤ 此刻的底色：这一段生成时就带了初始 mood。同向放大一点、背向收一点 ——
    #    幅度刻意小（±5%），只是"今天本来是什么调子"，不该压过真实互动。
    if seg is not None and seg.mood:
        if mood and mood * seg.mood > 0:
            bias.factor *= 1.05
        elif mood:
            bias.factor *= 0.95
        if abs(seg.mood) >= 8:
            bias.notes.append(f"此刻底色{seg.mood:+d}")

    bias.factor = max(0.5, min(1.35, bias.factor))
    bias.half_life_mult = max(0.5, min(2.0, bias.half_life_mult))
    return bias


def compose_mood(float_mood: int, base_mood: int, *, weight: float = 1.0) -> Dict[str, int]:
    """把「per 频道 float」与「日程 base」合成一个展示值。

    设计分工（重要）：
    - **判罚**（好感度倍率、符号分支）只看 float —— 否则全局的 base 会污染每个频道；
    - **展示 / 语气**用合成值：float 常态是 0，只看它等于"心情"永远停在平静，
      而 base 正是"今天这一天什么调子"。

    ``weight`` 是 base 的折算系数（默认 1.0）：base 已放宽到 ±40，
    与 float 的 ±100 同量级，直接相加即可；要压低就调小。
    """
    try:
        w = float(weight) if weight is not None else 1.0
    except (TypeError, ValueError):
        w = 1.0
    base = int(base_mood or 0)
    flt = int(float_mood or 0)
    display = flt + int(round(base * w))
    return {"float": flt, "base": base, "weight": w, "display": display}


def seed_mood(state: DayState, now: Optional[datetime] = None) -> int:
    """此刻时段的初始 mood（生成日程时由模型给出）。

    给上层"打底"用：没有日程、或那一段没给值就是 0（= 中性，不偏）。
    """
    if state.plan is None:
        return 0
    cur = now or datetime.now()
    minute = cur.hour * 60 + cur.minute
    for seg in state.plan.segments:
        if seg.covers(minute):
            return int(seg.mood)
    return 0


def hold_hint(state: DayState, *, mood: int = 0, now: Optional[datetime] = None) -> str:
    """此刻要不要把话收着说。返回一句约束（空串=不用）。

    只在**三条同时成立才不打扰**：她腾不出手 / 体力见底 / 情绪明显不好。
    这是语气约束，不是拒答 —— 对方真有事（见 URGENT）时照常回应。
    """
    cur = now or datetime.now()
    if state.plan is not None:
        for seg in state.plan.segments:
            if seg.covers(cur.hour * 60 + cur.minute):
                if any(m in f"{seg.doing} {seg.feel}" for m in BUSY_MARKERS):
                    return "（你这会儿正忙着手上的事，回得短一点，别展开）"
                break
    if state.vitals is not None and state.vitals.energy < 20:
        return "（你这会儿很累，话少一点，别硬撑）"
    if mood <= -30:
        return "（你心里还堵着，语气淡一点，别刻意热络）"
    return ""


#: 对方真有事时不收着 —— 语气约束不能压过求救信号
URGENT_MARKERS = ("救命", "出事", "紧急", "医院", "受伤", "害怕", "崩溃", "想不开")


def is_urgent(text: str) -> bool:
    return any(m in str(text or "") for m in URGENT_MARKERS)



# ---------------- 约定（B4）：她答应过 ta 的事 ----------------

#: 认得出这是"一件答应了的事"
PROMISE_MARKERS = ("答应", "约好", "说好", "约定", "别忘", "记得", "要还", "要带",
                   "要交给", "见面", "回消息", "提醒")

#: 相对日期词 → 偏移天数。**不写"下周""月底"这类模糊词**：
#: 判不准就不提醒，宁可漏一次，也别天天在她耳边念同一件事。
REL_DAY_WORDS = (("昨天", -1), ("昨日", -1), ("今天", 0), ("今晚", 0), ("今日", 0),
                  ("明天", 1), ("明日", 1), ("后天", 2))

#: 抽关键词时丢掉的虚词（只用于切词，别拿去过滤抓手）
_TERM_STOP = set("你我他她它们的了吗呢吧啊呀哦嗯和跟与在是有要会把被给对就都也很还再又才")

#: 抓手（笔记标题）只用轻过滤：标点与语气词。
#: ⚠️ 这里不能复用 _TERM_STOP ——「还书」的「还」在虚词表里，
#:    按虚词过滤会把抓手削成一个字，于是"换种说法"永远认不出来。
_HANDLE_STOP = set("的了呢吧啊呀哦嗯，。！？、~～「」『』（）()【】 \t\n")


@dataclass
class Promise:
    due: str                 # YYYY-MM-DD
    text: str                # 原话（截断）
    terms: List[str] = field(default_factory=list)   # 用来判"用户是不是在提这件事"
    handle: str = ""         # 短抓手（笔记标题那种两三个字），换种说法也认得出


def _shift_date(today: str, days: int) -> str:
    try:
        base = datetime.strptime(today, "%Y-%m-%d")
    except Exception:  # noqa: BLE001
        return today
    return (base + timedelta(days=int(days))).strftime("%Y-%m-%d")


def prune_old_plans(state: "DayState", today: Optional[str] = None) -> int:
    """只保留「昨天 + 今天 + 之后」的日程骨架，返回清掉的条数。

    ``state.date`` 是最后一次滚动的基准日；没有显式传入 today 时以它为准，
    这样后台很久没滚动时，页面也不会把上个月的历史日程一并列出来。
    """
    base = today or state.date or _today()
    keep_from = _shift_date(base, -1)
    before = len(state.plans)
    state.plans = {d: p for d, p in state.plans.items() if d >= keep_from}
    return before - len(state.plans)


def promise_terms(text: str, limit: int = 5) -> List[str]:
    """抽出能代表这件事的关键词：引号里的原话优先，其次去虚词后的 2-4 字片段。"""
    raw = str(text or "")
    terms: List[str] = []
    for quoted in re.findall(r"[「『\"]([^」』\"]{2,20})[」』\"]", raw):
        terms.append(_squeeze(quoted, 20))
    body = re.sub(r"[「『\"][^」』\"]*[」』\"]", " ", raw)
    chunk = ""
    for ch in body:
        if ch in _TERM_STOP or not ch.strip():
            if len(chunk) >= 2:
                terms.append(chunk)
            chunk = ""
            continue
        chunk += ch
        if len(chunk) >= 4:
            terms.append(chunk)
            chunk = ""
    if len(chunk) >= 2:
        terms.append(chunk)
    out: List[str] = []
    for t in terms:
        t = t.strip()
        if len(t) >= 2 and t not in out:
            out.append(t)
        if len(out) >= limit:
            break
    return out


def extract_promises(items: List[Dict[str, Any]], today: str) -> List[Promise]:
    """从「笔记 / 事件史」里挑出**带时间**的约定。没有时间的约定一律不收。

    ``items`` 每项可为 ``{"title","content","expire_at"}``。
    """
    out: List[Promise] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        title = _squeeze(item.get("title"), 40)
        content = _squeeze(item.get("content"), 160)
        text = f"{title}：{content}" if title and content and title not in content else (content or title)
        if not text or not any(m in text for m in PROMISE_MARKERS):
            continue
        # 到期日判定：**先看文本里的时间词**（昨天/今天/明天…），
        # 再看笔记的 expire_at —— 而且只有它已经到期（≤ 今天）才算数。
        # ⚠️ 不能把未来的 expire_at 当成到期日：那是"这条笔记什么时候过期"，
        #    不是"她答应的事什么时候该做"。按前者判，一条挂 48 小时的笔记
        #    会显示成"后天到期"，从此永远不进提醒。
        due = ""
        for word, offset in REL_DAY_WORDS:
            if word in text:
                due = _shift_date(today, offset)
                break
        if not due:
            try:
                expire_at = int(item.get("expire_at") or 0)
            except (TypeError, ValueError):
                expire_at = 0
            if expire_at > 0:
                stamp = datetime.fromtimestamp(expire_at).strftime("%Y-%m-%d")
                if stamp <= today:
                    due = stamp
        if not due:
            continue
        out.append(Promise(due=due, text=_squeeze(text, 80), terms=promise_terms(text),
                           handle=_squeeze(title, 12) or (promise_terms(text) or [""])[0]))
    return out


def due_promises(promises: List[Promise], today: str) -> List[Promise]:
    """今天到期的（含已经过期的昨天/更早，逾期更要提）。"""
    return [p for p in promises or [] if p.due and p.due <= today]


def promise_line(promise: Promise) -> str:
    return f"（你还记着：{_squeeze(promise.text, 60)}——该提就提，别提就算了）"


def promise_hit(user_text: str, promise: Promise) -> bool:
    """用户是不是在提这件事。

    两档判据，宁可漏也别瞎认（认错了会莫名加分，比漏掉更糟）：
    1. 直接命中某个关键词；
    2. 换了一种说法 —— 抓手（笔记标题）里的字**大部分**都出现在对方话里。
       实测对方很少原样重复「把书还给她」，多半说「要还的那本书」，
       所以第二档是必需的，但门槛要高（至少 2 个字、且占比 ≥60%）。
    """
    text = str(user_text or "")
    if not text or promise is None:
        return False
    for term in (promise.terms or []):
        if len(term) >= 2 and term in text:
            return True
    handle = "".join(ch for ch in str(promise.handle or "") if ch.strip() and ch not in _HANDLE_STOP)
    if len(handle) >= 2:
        hits = sum(1 for ch in set(handle) if ch in text)
        if hits >= 2 and hits >= int(0.6 * len(set(handle)) + 0.999):
            return True
    return False

# ---------------- 日程改写（临时事件） ----------------
# 临时事件（如临时饭局）触发时，需要按「触发时刻」改写当天还没发生的日程。
# 先找未发生的同类事件（早/午/晚饭）顶替，再以它为锚点让模型把触发之后的段落重排。

_MEAL_LABELS = {"breakfast": "早饭", "lunch": "午饭", "dinner": "晚饭"}
_MEAL_WORDS = {
    "breakfast": ("早饭", "早餐", "早点"),
    "lunch": ("午饭", "午餐", "中饭", "中餐"),
    "dinner": ("晚饭", "晚餐", "夜宵"),
}
_MEAL_WINDOWS = (
    ("breakfast", 5 * 60, 10 * 60 + 30),
    ("lunch", 10 * 60 + 30, 16 * 60),
    ("dinner", 16 * 60, 22 * 60 + 30),
)
_KIND_LABELS = {
    "breakfast": "早饭", "lunch": "午饭", "dinner": "晚饭",
    "meal": "用餐", "entertainment": "娱乐",
}
_ENTERTAIN_WORDS = (
    "游戏", "开黑", "联机", "打本", "下本", "刷剧", "追剧", "看剧",
    "刷视频", "看视频", "看番", "追番", "刷手机", "刷终端", "刷群",
    "水聊", "吹水", "听歌", "唱歌", "逛街", "桌游", "打牌", "画画",
    "漫画", "番剧", "发呆", "闲逛", "散步", "休息", "歇着", "放松",
    "摸鱼", "玩",
)
_WORK_WORDS = (
    "上课", "听课", "课间", "实验", "工作", "训练", "练习", "自习",
    "写作业", "作业", "会议", "复习", "预习", "值班", "排练",
)
_SLEEP_WORDS = ("睡", "午睡", "小憩", "打个盹")


def _activity_kind(text: str, start_min: Optional[int] = None) -> str:
    """活动类别：breakfast/lunch/dinner/entertainment/work/sleep/空串。"""
    meal = _meal_kind(text, start_min)
    if meal:
        return meal
    t = str(text or "")
    if any(w in t for w in _ENTERTAIN_WORDS):
        return "entertainment"
    if any(w in t for w in _WORK_WORDS):
        return "work"
    if any(w in t for w in _SLEEP_WORDS):
        return "sleep"
    return ""


def _meal_kind(text: str, start_min: Optional[int] = None) -> str:
    """判断是不是「早/午/晚饭」类事件；返回 breakfast / lunch / dinner 或空串。"""
    t = str(text or "")
    for kind, words in _MEAL_WORDS.items():
        if any(w in t for w in words):
            return kind
    if any(w in t for w in ("吃饭", "吃", "饭", "餐", "食堂", "饭局", "聚餐")):
        if start_min is not None:
            m = int(start_min)
            for kind, lo, hi in _MEAL_WINDOWS:
                if lo <= m < hi:
                    return kind
    return ""


def _parse_rewrite_segments(payload: Any) -> List["Segment"]:
    """解析临时事件改写返回的 segments（部分日，不要求 3 段）。"""
    if not isinstance(payload, dict):
        return []
    out: List[Segment] = []
    for item in (payload.get("segments") or payload.get("events") or []):
        if not isinstance(item, dict):
            continue
        window = _squeeze(item.get("window") or item.get("time"), 24)
        for ch in ("—", "–", "－", "~", "～", "至", "到"):
            window = window.replace(ch, "-")
        window = window.replace("：", ":").replace(" ", "")
        if "-" not in window:
            continue
        left, right = window.split("-", 1)
        start, end = _minute(left), _minute(right)
        doing = _squeeze(item.get("doing") or item.get("activity"), 120)
        if start is None or end is None or not doing:
            continue
        if end <= start:
            end += 24 * 60
        out.append(Segment(start, end, doing,
                           _flatten_text(item.get("feel") or item.get("feels"), 24),
                           _clip_seg_mood(item.get("mood"))))
    out.sort(key=lambda x: x.start)
    return out


# ---------------- 引擎 ----------------

class Engine:
    """把「读状态 → 生成 → 落盘 → 渲染」串起来；外部依赖全部注入。"""

    def __init__(self, *, store_read: Callable, store_write: Callable, config: Any,
                 ask_model: Optional[Callable] = None, persona_text: Optional[Callable] = None,
                 preset_traits: Optional[Callable] = None):
        self._read = store_read          # async (key) -> Any
        self._write = store_write        # async (key, value) -> None
        self._config = config
        self._ask = ask_model            # async (prompt, system, task) -> Optional[str]
        self._persona = persona_text     # async () -> str
        self._preset_traits = preset_traits   # async () -> str（人设性格/习惯小节）
        self._lock = asyncio.Lock()

    # ---- 配置 ----
    def _cfg(self, name: str, default: Any) -> Any:
        return getattr(self._config, name, default)

    @property
    def on(self) -> bool:
        return bool(self._cfg("LIFE_ENABLED", False))

    # ---- 读写 ----
    async def load(self) -> DayState:
        try:
            return DayState.from_json(await self._read(STATE_KEY))
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[life] 读生活状态失败，按空处理: {exc!r}")
            return DayState()

    async def save(self, state: DayState) -> None:
        try:
            await self._write(STATE_KEY, state.to_json())
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[life] 写生活状态失败: {exc!r}")

    async def load_history(self) -> Dict[str, List[str]]:
        try:
            raw = await self._read(HISTORY_KEY)
        except Exception:  # noqa: BLE001
            raw = None
        if not isinstance(raw, dict):
            return {"places": [], "events": [], "props": []}
        # ⚠️ 键名必须与 roll_card 写的一致（places/events）。
        #    曾经这里还留着旧的 scenes/interludes：读回来的永远是空表，
        #    冷却形同虚设 —— 实测连续 8 天抽到同一个地点。
        return {"places": [str(x) for x in (raw.get("places") or raw.get("scenes") or [])],
                "events": [str(x) for x in (raw.get("events") or raw.get("interludes") or [])],
                "props": [str(x) for x in (raw.get("props") or [])]}

    async def save_history(self, hist: Dict[str, List[str]]) -> None:
        try:
            await self._write(HISTORY_KEY, hist)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[life] 写抽签历史失败: {exc!r}")

    # ---- 人设词元包（preset + tier1 自动抽词，hash 缓存） ----

    async def _extract_words(self, src: str, prompt: str) -> Dict[str, List[str]]:
        """一次抽词调用：让模型从原文里抠 JSON 词表。"""
        if self._ask is None:
            return {}
        try:
            raw = await self._ask_model(prompt, system=_EXTRACT_SYSTEM,
                                        task=f"persona_pack:{src}", max_tokens=2000)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[life] 抽词调用失败（{src}，沿用旧缓存）: {exc!r}")
            return {}
        payload = _loose_json(raw or "")
        out: Dict[str, List[str]] = {}
        if not isinstance(payload, dict):
            return out
        for cat in ("places", "props", "verbs", "feels", "events"):
            rows = payload.get(cat)
            if isinstance(rows, list):
                out[cat] = [str(x) for x in rows if str(x or "").strip()]
        return out

    async def ensure_persona_pack(self, *, force: bool = False) -> Dict[str, Any]:
        """人设/tier1 抽词 → 缓存进 life.json 的 persona_pack（按源 md5 失效）。

        - 源没变 → 直接用缓存，零模型成本；
        - 源变了（人设被编辑 / tier1 被改）→ 只重抽该源；
        - 抽出的词过四道校验：禁词表、数字/链接/@、聊天行为词、原文证据（反幻觉）；
        - 任何失败都只降级为「沿用旧缓存」，绝不影响日程生成本身。
        """
        if not bool(self._cfg("LIFE_PERSONA_PACK_ENABLED", True)):
            return {"ok": False, "reason": "disabled"}
        data = _read_life_json()
        raw_pack = data.get("persona_pack") if isinstance(data.get("persona_pack"), dict) else {}
        meta = raw_pack.get("meta") if isinstance(raw_pack.get("meta"), dict) else {}
        words = raw_pack.get("words") if isinstance(raw_pack.get("words"), dict) else {}
        words = {k: list(v) for k, v in words.items() if isinstance(v, list)}
        forbidden = set(load_world_pack().forbidden)
        changed: List[str] = []
        dropped: List[str] = []

        def _validate(src: str, source_text: str, rows: List[str]) -> List[str]:
            kept: List[str] = []
            for w in rows:
                w = _squeeze(w, 14)
                if len(w) < 2:
                    continue
                if _AUTO_WORD_BAD.search(w) or any(b in w for b in _AUTO_WORD_BLOCK):
                    dropped.append(f"{src}:{w}（格式/聊天行为）")
                    continue
                if any(f in w for f in forbidden):
                    dropped.append(f"{src}:{w}（禁词）")
                    continue
                if not _evidence_ok(w, source_text):
                    dropped.append(f"{src}:{w}（原文无依据）")
                    continue
                if w not in kept:
                    kept.append(w)
                if len(kept) >= PERSONA_CAP:
                    break
            return kept

        def _replace_src(cat: str, src: str, rows: List[str]) -> None:
            """同源整段替换：源变了，旧词全下、新词上（跨源撞词由 _draw_pools 以 manual 优先解决）。"""
            words.setdefault(cat, [])
            words[cat] = [r for r in words[cat]
                          if not (isinstance(r, dict) and r.get("src") == src)]
            words[cat].extend({"w": w, "src": src} for w in rows)

        # ① 人设小节（性格 / 兴趣 / 习惯）
        ptext = ""
        if self._preset_traits is not None:
            try:
                ptext = (await self._preset_traits() or "")
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[life] 读人设小节失败（跳过该源）: {exc!r}")
        phash = hashlib.md5(ptext.encode("utf-8")).hexdigest() if ptext else ""
        if ptext and (force or (meta.get("preset") or {}).get("hash") != phash):
            got = await self._extract_words("preset", _PRESET_EXTRACT_PROMPT.replace("{text}", ptext))
            for cat in ("props", "verbs", "events", "feels"):
                _replace_src(cat, "preset", _validate("preset", ptext, got.get(cat) or []))
            meta["preset"] = {"hash": phash, "at": int(time.time())}
            changed.append("preset")

        # ② tier1 身份记忆
        t1 = _tier1_text()
        thash = hashlib.md5(t1.encode("utf-8")).hexdigest() if t1 else ""
        if t1 and (force or (meta.get("t1") or {}).get("hash") != thash):
            got = await self._extract_words("t1", _T1_EXTRACT_PROMPT.replace("{text}", t1))
            for cat in ("places", "props"):
                _replace_src(cat, "t1", _validate("t1", t1, got.get(cat) or []))
            meta["t1"] = {"hash": thash, "at": int(time.time())}
            changed.append("t1")

        # ③ 类内去重 + 写盘（只在源变了或强制时）
        for cat, rows in list(words.items()):
            seen = set()
            uniq = []
            for r in rows:
                w = r.get("w") if isinstance(r, dict) else None
                if not w or w in seen:
                    continue
                seen.add(w)
                uniq.append(r)
            words[cat] = uniq
        if changed or force:
            data["persona_pack"] = {"meta": meta, "words": words}
            ok = _write_life_json(data)
            logger.info(f"[life] 人设词元已更新（{','.join(changed) or '无变化'}）"
                        f" 写盘={'OK' if ok else '失败'}")
            if dropped:
                logger.info(f"[life] 自动词元被滤 {len(dropped)} 个：{'；'.join(dropped[:8])}")
        return {"ok": True, "changed": changed, "dropped": dropped[:12], "meta": meta}

    # ---- 抽签 ----
    def roll_card(self, date_key: str, hist: Dict[str, List[str]]) -> Tuple[DaySeed, Dict[str, List[str]]]:
        """抽今天的词元（保留旧名字，避免上层大改）。

        池子 = 手工词元包（人工策展，权重最高）+ 人设/tier1 自动词元
        （见 ensure_persona_pack）。冷却只压"地点"和"事件"，
        动作词允许重复（人本来就重复做同样的事）。
        """
        pools = _draw_pools()
        rng = _rng("seed", date_key)

        def _cool(window: int, size: int) -> int:
            """冷却窗口按池子大小自适应。

            池子只有 8 条却硬冷却 10 次，会一路「全在冷却」→ 退回全池 → 天天抽到同一条。
            实测就是这样把事件词抽成了 4/16 种。
            """
            return max(0, min(window, size - 2))

        place_items = pools.get("places") or []
        cooled = set((hist.get("places") or [])[-_cool(SCENE_COOLDOWN, len(place_items)):])
        place = (_wpick(rng, [x for x in place_items if x[0] not in cooled] or place_items, 1)
                 or [("", "manual")])[0][0]

        event_items = pools.get("events") or []
        cooled_e = set((hist.get("events") or [])[-_cool(INTERLUDE_COOLDOWN, len(event_items)):])
        events = [w for w, _ in _wpick(rng, [x for x in event_items if x[0] not in cooled_e]
                                       or event_items, INTERLUDE_PER_DAY)]

        prop_items = pools.get("props") or []
        cooled_p = set((hist.get("props") or [])[-_cool(4, len(prop_items)):])
        prop = (_wpick(rng, [x for x in prop_items if x[0] not in cooled_p] or prop_items, 1)
                or [("", "manual")])[0][0]

        verbs = [w for w, _ in _wpick(rng, pools.get("verbs") or [], 2)]
        feels = [w for w, _ in _wpick(rng, pools.get("feels") or [], 2)]

        seed = DaySeed(date_key, place, prop, verbs, events, feels)
        new_hist = {
            "places": (list(hist.get("places") or []) + [place])[-SCENE_COOLDOWN * 2:],
            "events": (list(hist.get("events") or []) + events)[-INTERLUDE_COOLDOWN * 3:],
            "props": (list(hist.get("props") or []) + [prop])[-8:],
        }
        return seed, new_hist

    # ---- 初始手感 ----
    def seed_vitals(self, state: DayState, date_key: str, hour: Optional[int] = None) -> Vitals:
        rng = _rng("vitals", date_key)
        base = energy_target(datetime.now().hour if hour is None else hour)
        energy = max(15, min(100, base + rng.randint(-8, 8)))
        dream_mood = (state.dream.mood if state.dream and state.dream.text else "") or ""
        if dream_mood:
            if any(w in dream_mood for w in ("轻快", "柔", "暖", "稳", "松")):
                energy = min(100, energy + rng.randint(2, 6))
            elif any(w in dream_mood for w in ("沉", "闷", "累", "慌", "低")):
                energy = max(15, energy - rng.randint(3, 9))
        mood = dream_mood or rng.choice(MOOD_WORDS_HIGH if energy >= 70 else MOOD_WORDS_LOW)
        _, _, aches = load_content_pack()
        chosen = rng.sample(list(aches), k=min(len(aches), rng.randint(0, 2))) if aches else []
        now = _now()
        return Vitals(energy, mood,
                      [{"label": a["label"], "until": now + rng.uniform(*a["hours"]) * 3600} for a in chosen],
                      now)

    # ---- 手感衰减 ----
    def tick(self, state: DayState, now: Optional[float] = None) -> bool:
        """清掉过期的身体小状况，让能量朝当前时段的基准靠。返回是否有改动。"""
        vitals = state.vitals
        if vitals is None:
            return False
        ts = _now() if now is None else float(now)
        changed = False
        alive = [a for a in vitals.aches if float(a.get("until", 0) or 0) > ts]
        if len(alive) != len(vitals.aches):
            vitals.aches = alive
            changed = True
        if ts - vitals.stamped >= ENERGY_TICK_SECONDS:
            target = energy_target(datetime.fromtimestamp(ts).hour)
            delta = target - vitals.energy
            step = 0 if abs(delta) <= 1 else (2 if delta > 0 else -2)
            vitals.stamped = ts
            if step:
                vitals.energy = max(10, min(100, vitals.energy + step))
                changed = True
        return changed

    # ---- 当前那段 ----
    def segment_at(self, state: DayState, now: Optional[datetime] = None) -> Optional[Segment]:
        if state.plan is None or not state.plan.segments:
            return None
        cur = now or datetime.now()
        minute = cur.hour * 60 + cur.minute
        for seg in state.plan.segments:
            if seg.covers(minute):
                return seg
        return None

    # ---- 模型调用 ----
    async def _ask_model(self, prompt: str, *, system: str, task: str,
                         max_tokens: Optional[int] = None) -> Optional[str]:
        if self._ask is None:
            return None
        try:
            if max_tokens:
                try:
                    return await self._ask(prompt, system=system, task=task, max_tokens=max_tokens)
                except TypeError:
                    # 注入的 ask 实现不认识 max_tokens（测试替身/旧装配）→ 退回默认预算
                    pass
            return await self._ask(prompt, system=system, task=task)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[life] 模型调用失败（{task}）: {exc!r}")
            return None

    async def _persona_text(self) -> str:
        if self._persona is None:
            return ""
        try:
            return await self._persona() or ""
        except Exception:  # noqa: BLE001
            return ""

    # ---- 生成日程（可一次排多天）----
    def _horizon(self) -> int:
        """一次排几天。1 = 逐日（默认）；3 = 三天一批。"""
        try:
            n = int(self._cfg("LIFE_PLAN_HORIZON", 1) or 1)
        except (TypeError, ValueError):
            n = 1
        return max(1, min(7, n))

    def _plan_tokens(self, days: int) -> int:
        """按天数给输出预算。

        一天 12-18 段大约 2.6k 输出 token；实测三天 12-18 段仍可在 4096 内完整
        返回，因此多日也按同样的段数要求生成，只按天增加 JSON/摘要的余量。
        """
        # ⚠️ 上限压到 4096：实测把 max_tokens 抬到 6000 时供应商直接返回
        #    "非流式响应内容为空"，比截断更糟（连抢救都没得救）。
        return max(2000, min(4096, 1200 + 1100 * max(1, days)))

    async def rebuild_plans(self, state: DayState, dates: List[str], *, reason: str = "") -> DayState:
        if not dates:
            return state
        today = _today()
        # 抽签锚在**这批的第一天**：补将来日期时用那天的种子，而不是永远用今天的。
        anchor = dates[0]
        # 人设词元包按源 hash 惰性刷新：源没变零成本，变了重抽一次
        try:
            await self.ensure_persona_pack()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[life] 人设词元刷新失败（沿用旧缓存）: {exc!r}")
        if not (state.seed and state.seed.date == anchor):
            seed, hist = self.roll_card(anchor, await self.load_history())
            await self.save_history(hist)
            state.seed = seed

        lo = max(3, min(16, int(self._cfg("LIFE_PLAN_MIN_SEGMENTS", PLAN_MIN_SEGMENTS))))
        hi = max(lo, min(PLAN_MAX_SEGMENTS, int(self._cfg("LIFE_PLAN_MAX_SEGMENTS", PLAN_MAX_SEGMENTS))))
        persona = await self._persona_text()
        system = (
            "你在替一个角色安排日子。她的设定如下，日子要贴着这个设定过。\n"
            f"【角色】\n{persona or '（设定缺失，按作息规律、生活平淡的普通人来写）'}"
        )
        raw = await self._ask_model(
            self._plan_prompt(state, lo, hi, dates), system=system,
            task=f"life_plan{':' + reason if reason else ''}:{len(dates)}d",
            max_tokens=self._plan_tokens(len(dates)),
        )
        parsed = self._parse_plans(raw or "", dates, hi)

        # 世界观校验：命中了"这个世界不存在"的词 → 点名重抽一次
        pack = load_world_pack()
        bad = {d: world_hits(self._plan_text(p), pack) for d, p in parsed.items()}
        bad = {d: w for d, w in bad.items() if w}
        if bad:
            names = "、".join(sorted({w for ws in bad.values() for w in ws}))
            logger.warning(f"[life] 日程越界（{names}），点名重抽一次：{', '.join(sorted(bad))}")
            retry = await self._ask_model(
                self._plan_prompt(state, lo, hi, dates)
                + f"\n\n上一次你写了「{names}」——这些东西在她的世界里不存在，重写，别再用。",
                system=system, task=f"life_plan:retry:{len(dates)}d",
                max_tokens=self._plan_tokens(len(dates)),
            )
            retried = self._parse_plans(retry or "", dates, hi)
            for day, plan in retried.items():
                if not world_hits(self._plan_text(plan), pack):
                    parsed[day] = plan

        for day in dates:
            plan = parsed.get(day)
            if plan is not None:
                ok, why = validate_plan(plan.segments)
                if not ok:
                    logger.info(f"[life] {day} 日程不合格（{why}），尝试修补")
                    fixed = repair_plan(plan.segments)
                    plan = DayPlan(plan.summary, fixed, source="repaired") \
                        if fixed and validate_plan(fixed)[0] else None
            if plan is None:
                logger.warning(f"[life] {day} 日程走兜底模板（模型不可用或输出不可用）")
                plan = template_plan()
            else:
                hits = world_hits(self._plan_text(plan), pack)
                if hits:
                    logger.warning(f"[life] {day} 仍有越界词（{'、'.join(hits)}），改写命中段")
                    plan = scrub_plan(plan, pack)
            state.plans[day] = plan
            state.recent = (state.recent + [{"date": day,
                                             "doings": [s.doing for s in plan.segments]}])[-7:]

        state.date = today
        prune_old_plans(state, today)
        if state.vitals is None:
            state.vitals = self.seed_vitals(state, today)
        await self.save(state)
        return state

    async def rebuild_plan(self, state: DayState, *, reason: str = "") -> DayState:
        """单日包装（保持旧调用点与测试不变）。"""
        return await self.rebuild_plans(state, [_today()], reason=reason)

    @staticmethod
    def _plan_text(plan: Optional[DayPlan]) -> str:
        if plan is None:
            return ""
        body = [plan.summary] + [f"{s.doing} {s.feel}" for s in plan.segments]
        return " ".join(body)

    def _plan_prompt(self, state: DayState, lo: int, hi: int,
                     dates: Optional[List[str]] = None) -> str:
        dates = dates or [_today()]
        multi = len(dates) > 1
        lines = [f"把接下来 {len(dates)} 天排出来。要求如下。" if multi else "把今天排出来。要求如下。", ""]
        if multi:
            lines.append("这几天是同一个人连续的日子，要像一条线：可以埋下铺垫"
                         "（今天累了、明天缓过来），但**不要每天各写各的**。")
            for day in dates:
                try:
                    short = day_label(datetime.strptime(day, "%Y-%m-%d")).rsplit(" ", 1)[0]
                except Exception:  # noqa: BLE001
                    short = day
                lines.append(f"· {day}（{short}）")
        else:
            # ⚠️ 必须用**目标日期**的标签，不能用 now()：
            #    补将来日期时会写出"今天是周日 假日"，模型于是把工作日当假日过。
            try:
                target = datetime.strptime(dates[0], "%Y-%m-%d")
            except Exception:  # noqa: BLE001
                target = None
            lines.append(f"今天：{day_label(target)}" if target else f"今天：{day_label()}")
        material = seed_block(state.seed)
        if material:
            lines.append(material)
        avoid = avoid_hint(recent_doings(state.recent))
        if avoid:
            lines.append(avoid)
        style = str(self._cfg("LIFE_PLAN_STYLE_HINT", "") or "").strip()
        if style:
            lines.append(f"风格：{style}")
        lines += [
            "",
            f"排 {lo}-{hi} 段，覆盖一整天（含睡觉），每段 window 写成 HH:MM-HH:MM，前后接上，别留大空档。",
            "**段长不要平均分**：睡觉通常是一整块，刚醒和睡前各可以有一小段。",
            "doing 写具体的小动作（「靠着桌沿把眼睛闭了一会儿」而不是「休息」）；"
            "一段是一小段连续的生活，不是一个瞬间，也不是任务名。",
            "feel 用 1-3 个短词写当时的感受或身体状态，别每段都同一个词。",
            "允许有一天什么也没发生，那种日子反而可信。",
            "**只在「今日素材」给出的世界与词元范围内写**；不要出现这个世界没有的地点、"
            "身份与作息（她不打卡、不通勤、没有同事和工位）。",
            "整天里至少有两三段是松快的，不要全写成没力气、发闷。",
            "summary 用一句话说今天的底色，口语。",
            "",
        ]
        if multi:
            lines += [
                "",
                f"每天都要排满一整天：**第一段必须从 00:00 开始，最后一段到 24:00 结束**"
                f"（夜里那段也要写，别从早上开排）；各自独立但前后呼应；"
                f"每天 {lo}-{hi} 段，段长不要平均分；doing 一句话说完，别铺陈。",
                '每段再给一个 mood（整数 -40~40）：这一段的**初始心情底子**，'
                '负=闷/烦/沉，正=轻快/有精神，0=平。'
                '**敢给幅度**：好日子/坏日子就写到 ±20~40，别全挤在 ±5 里；同一天也该有起伏。',
                '只回 JSON，不要解释：{"days": [{"date": "YYYY-MM-DD", "summary": "...", '
                '"segments": [{"window": "HH:MM-HH:MM", "doing": "...", "feel": "...", "mood": 0}]}]}',
            ]
        else:
            lines.append('每段再给一个 mood（整数 -40~40）：这一段的**初始心情底子**，'
                         '负=闷/烦/沉，正=轻快/有精神，0=平。'
                         '**敢给幅度**：好日子/坏日子就写到 ±20~40，别全挤在 ±5 里；'
                         '别每段都一样，同一天也该有起伏。')
            lines.append('只回 JSON，不要解释：'
                         '{"summary": "...", "segments": [{"window": "HH:MM-HH:MM", '
                         '"doing": "...", "feel": "...", "mood": 0}]}')
        return "\n".join(lines)

    def _parse_plans(self, raw: str, dates: List[str], hi: int) -> Dict[str, DayPlan]:
        """把模型输出拆成 {date: DayPlan}。缺的日期不补 —— 由调用方兜底。"""
        payload = _loose_json(raw)
        if not isinstance(payload, dict):
            # 整体 JSON 坏了（多半是被 max_tokens 截断）→ 抢救完整的那几天
            salvaged = extract_day_objects(raw)
            out: Dict[str, DayPlan] = {}
            for item in salvaged:
                day = _squeeze(item.get("date") or "", 10)
                if day not in dates:
                    continue
                plan = self._parse_one(item, hi)
                if plan is not None:
                    out[day] = plan
            logger.warning(
                f"[life] 日程 JSON 不完整（原始 {len(raw)} 字，结尾 {raw[-40:]!r}）→ "
                f"抢救出 {len(out)}/{len(dates)} 天：{', '.join(sorted(out)) or '无'}")
            return out
        items = payload.get("days")
        out: Dict[str, DayPlan] = {}
        if isinstance(items, list) and items:
            for item in items:
                if not isinstance(item, dict):
                    continue
                day = _squeeze(item.get("date") or "", 10)
                if day not in dates:
                    continue
                plan = self._parse_one(item, hi)
                if plan is not None:
                    out[day] = plan
            return out
        # 单日格式（模型没按多日输出）：只认第一天的
        single = self._parse_one(payload, hi)
        if single is not None and dates:
            out[dates[0]] = single
        return out

    def _parse_one(self, payload: Dict[str, Any], hi: int) -> Optional[DayPlan]:
        if not isinstance(payload, dict):
            return None
        segments: List[Segment] = []
        for item in payload.get("segments") or payload.get("events") or []:
            if not isinstance(item, dict):
                continue
            window = _squeeze(item.get("window") or item.get("time"), 24)
            for ch in ("—", "–", "－", "~", "～", "至", "到"):
                window = window.replace(ch, "-")
            window = window.replace("：", ":").replace(" ", "")
            if "-" not in window:
                continue
            left, right = window.split("-", 1)
            start, end = _minute(left), _minute(right)
            doing = _squeeze(item.get("doing") or item.get("activity"), 120)
            if start is None or end is None or not doing:
                continue
            # ⚠️ feel 与 mood 是两个字段：以前这里把 mood 当 feel 的兜底取，
            #    一旦模型给出数值 mood，feel 就会被写成 "-8" 这种鬼东西。
            segments.append(Segment(start, end if end > start else end + 24 * 60, doing,
                                    _flatten_text(item.get("feel") or item.get("feels"), 24),
                                    _clip_seg_mood(item.get("mood"))))
        if len(segments) < 3:
            logger.warning(f"[life] 日程段数不足（{len(segments)} 段），单日 JSON {len(payload)} 键")
            return None
        segments.sort(key=lambda s: s.start)
        return DayPlan(_squeeze(payload.get("summary"), 80) or "普通的一天",
                       segments[:hi], source="model")

    def _parse_plan(self, raw: str, hi: int) -> Optional[DayPlan]:
        """单日包装（旧调用点与测试用）。"""
        payload = _loose_json(raw)
        if not isinstance(payload, dict):
            return None
        return self._parse_one(payload, hi)

    # ---- 生成梦境 ----
    async def rebuild_dream(self, state: DayState) -> DayState:
        date_key = _today()
        persona = await self._persona_text()
        materials = [s.doing for s in (state.plan.segments if state.plan else []) if "睡" not in s.doing][:8]
        material_line = ("昨天做过：" + "；".join(materials)) if materials else "（没有明确素材，随心取材）"
        system = ("你在写一个角色昨夜的梦。梦要像她会做的，不要写成设定介绍。\n"
                  f"【角色】\n{persona or '（设定缺失，按生活平淡的普通人来写）'}")
        prompt = (
            "写她昨夜的一个梦，醒来还残留在脑子里的那种。\n\n"
            f"【素材】{material_line}\n\n"
            "素材在梦里会变形重组，不要照抄白天的事；第一人称，120-300 字；"
            "可以跳接、不合逻辑，但要摸得到一条情绪线；从具体的物件、光、声音、身体感受里长出来；"
            "醒前那一瞬可以突然断掉。\n"
            "mood 写醒来那一刻的情绪（1-2 个短词）；afterglow 一句话写还残留着什么。\n"
            '只回 JSON：{"text": "梦", "mood": "...", "afterglow": "..."}'
        )
        payload = _loose_json(await self._ask_model(prompt, system=system, task="life_dream"))
        if isinstance(payload, dict) and _squeeze(payload.get("text"), 20):
            state.dream = Dream(_squeeze(payload.get("text"), 500),
                                _squeeze(payload.get("mood"), 16) or "平静",
                                _squeeze(payload.get("afterglow"), 80), date_key)
        else:
            # 没记住梦是常态，不是故障：留空，渲染时自动省略这一行
            state.dream = Dream("", "平静", "", date_key)
        await self.save(state)
        return state

    # ---- 跨天滚动 ----
    async def ensure_today(self) -> DayState:
        """保证「今天」以及后几天（LIFE_PLAN_HORIZON）都有骨架。永不抛异常。

        跨天时依次滚「梦 → 日程 → 手感」；同一天内只补缺失的日期（top-up），
        不重排已有的那天 —— 否则每来一条消息都可能把今天重写一遍。
        """
        today = _today()
        horizon = self._horizon()
        need = [_shift_date(today, i) for i in range(horizon)]

        keep_from = _shift_date(today, -1)

        def _ready(st: DayState) -> bool:
            # 除了「今天有骨架、未来几天齐了」，还要求没有过期的旧骨架 ——
            # 否则快路径会一直命中，裁剪永远轮不到执行。
            return (st.date == today and st.plan is not None
                    and all(d in st.plans for d in need)
                    and all(d >= keep_from for d in st.plans))

        state = await self.load()
        if _ready(state):
            return state
        async with self._lock:
            state = await self.load()
            if _ready(state):
                return state
            day_changed = state.date != today
            if day_changed:
                await self.rebuild_dream(state)   # 素材来自昨天的骨架，必须先于覆盖
                state = await self.load()
            missing = [d for d in need if d not in state.plans]
            if missing:
                state = await self.rebuild_plans(state, missing,
                                                 reason="daily" if day_changed else "topup")
            # 只保留「昨天 + 今天 + 未来几天」：更早的骨架没有用处，还占注入预算
            prune_old_plans(state, today)
            if state.vitals is None:
                state.vitals = self.seed_vitals(state, today)
            state.date = today
            await self.save(state)
            logger.info(
                f"[life] 已滚动到 {today}（排了 {len(state.plans)} 天: "
                f"{', '.join(sorted(state.plans))}；今天来源 "
                f"{state.plan.source if state.plan else '无'}）")
            return state

    # ---- 渲染 ----
    def render(self, state: DayState, *, chat_key: str = "", cap: Optional[int] = None,
               score: int = 0, mood: int = 0, now: Optional[datetime] = None) -> str:
        """生活状态注入块。信息不全就少说几句，绝不编。

        ``score`` 决定**能知道多细**：还不熟（<20）只给"自己的事，不方便细说"，
        够熟才说具体在做什么 —— 关系变近的回报之一是"知道她更多日常细节"。
        ``mood`` 用来判要不要收着说话（见 ``hold_hint``）。
        """
        if state.plan is None:
            return ""
        cur = now or datetime.now()
        lines = ["【你今天的生活】", f"现在：{day_label(cur)}"]
        if chat_key:
            if "private" in chat_key:
                lines.append("对话场景：私聊")
            elif "group" in chat_key:
                lines.append("对话场景：群聊")

        if state.plan.source == "template":
            lines.append("今天没什么安排，过得比较淡")
        else:
            if state.plan.summary:
                lines.append(f"今天：{_squeeze(state.plan.summary, BLOCK_LINE_CAP)}")
            seg = self.segment_at(state, now=cur)
            if seg is not None and int(score) >= 20:
                feel = f"（{_squeeze(seg.feel, 16)}）" if seg.feel else ""
                lines.append(f"此刻（{seg.window}）：{_squeeze(seg.doing, BLOCK_LINE_CAP)}{feel}")
            elif seg is not None:
                lines.append(f"此刻（{seg.window}）：自己的事，不太方便细说")

        if state.vitals is not None:
            lines.append(f"状态：能量 {max(0, min(100, state.vitals.energy))}/100，"
                         f"心情{_squeeze(state.vitals.mood, 16) or '平静'}")
            aches = "、".join(_squeeze(a.get("label"), 12) for a in state.vitals.aches if a.get("label"))
            if aches:
                lines.append(f"身上：{aches}")
        if state.dream and state.dream.text and state.dream.afterglow:
            lines.append(f"昨夜那点余韵：{_squeeze(state.dream.afterglow, 50)}")
        hint = hold_hint(state, mood=mood, now=cur)
        if hint:
            lines.append(hint)

        body = "\n".join(lines)[: int(cap or self._cfg("LIFE_BLOCK_CAP", BLOCK_BODY_CAP))]
        tail = ("（这些只是你此刻的底子，不用主动交代；"
                "**别写进笔记或长期记忆**——它是会变的东西。)")
        return body + "\n" + tail

    async def rewrite_future_plan(self, date_key: str, event: Dict[str, Any], *,
                                  base_plan: Optional[DayPlan] = None,
                                  now: Optional[datetime] = None) -> Dict[str, Any]:
        """临时事件触发后，从触发时刻起覆写当天「未发生」的日程。

        决策链：
        1. 触发时刻之前（已发生）的段落原样保留；当前段在触发时刻切开；
        2. 在未发生的段落里找「同类事件」（早/午/晚饭）用临时事件顶替；
        3. 以临时事件为锚点，让模型把触发之后的其余段落重排；
        4. 返回新 DayPlan，不写全局 life_state（调用方按会话保存 override）。
        """
        now = now or datetime.now()
        today = _today(now)
        date_key = str(date_key or "").strip()
        if not date_key:
            return {"ok": False, "skipped": "缺少日期"}
        if date_key < today:
            return {"ok": False, "skipped": "日期已经过去"}
        if event.get("all_day"):
            return {"ok": False, "skipped": "全天提醒不覆写具体时段"}
        cut = (now.hour * 60 + now.minute) if date_key == today else 0
        if cut >= 24 * 60:
            return {"ok": False, "skipped": "当天已结束"}
        es = event.get("start_min")
        ee = event.get("end_min")
        if es is None:
            es = _minute(event.get("start") or "")
        if ee is None:
            ee = _minute(event.get("end") or "")
        try:
            es, ee = int(es), int(ee)
        except (TypeError, ValueError):
            return {"ok": False, "skipped": "临时事件时间无效"}
        if ee <= es:
            return {"ok": False, "skipped": "临时事件时间无效"}
        if date_key == today and ee <= cut:
            return {"ok": False, "skipped": "临时事件已经过去，无需覆写"}
        if base_plan is None:
            try:
                state = await self.load()
                base_plan = state.plans.get(date_key)
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "skipped": f"读取日程失败: {exc!r}"}
        if base_plan is None:
            return {"ok": False, "skipped": "没有这天的日程骨架"}
        segs = sorted(base_plan.segments or [], key=lambda s: s.start)
        past: List[Segment] = []
        future_orig: List[Segment] = []
        for seg in segs:
            if seg.end <= cut:
                past.append(seg)
            elif seg.start < cut:
                if cut > seg.start:
                    past.append(Segment(seg.start, cut, seg.doing, seg.feel, seg.mood))
                future_orig.append(Segment(cut, seg.end, seg.doing, seg.feel, seg.mood))
            else:
                future_orig.append(seg)
        if not future_orig:
            return {"ok": False, "skipped": "触发时间之后没有未发生的日程"}

        ev_text = " ".join(str(event.get(k) or "") for k in ("label", "doing", "place", "note"))
        explicit_kind = str(event.get("kind") or "").strip().lower()
        if explicit_kind == "entertainment":
            ev_kind = "entertainment"
        elif explicit_kind == "meal":
            ev_kind = _meal_kind(ev_text, es) or "meal"
        elif explicit_kind == "other":
            ev_kind = ""
        else:
            ev_kind = _activity_kind(ev_text, es)

        def _seg_kind(s: Segment) -> str:
            return _activity_kind(f"{s.doing} {s.feel}", s.start)

        target: Optional[Segment] = None
        overlap_all = [s for s in future_orig if s.start < ee and s.end > es]
        if ev_kind in ("breakfast", "lunch", "dinner", "meal"):
            if ev_kind == "meal":
                cands = [s for s in future_orig if _meal_kind(f"{s.doing} {s.feel}", s.start)]
            else:
                cands = [s for s in future_orig if _seg_kind(s) == ev_kind]
            if not cands:
                return {"ok": False,
                        "skipped": f"后续日程里没有同类事件（{_KIND_LABELS.get(ev_kind, '用餐')}）"}
            target = min(cands, key=lambda s: abs(s.start - es))
        elif ev_kind == "entertainment":
            ent = [s for s in overlap_all if _seg_kind(s) == "entertainment"]
            if ent:
                target = max(ent, key=lambda s: min(s.end, ee) - max(s.start, es))
            else:
                # 空闲/休闲段兜底：重叠段里非工作/睡眠/用餐的，视为可顶替的休闲
                rest = [s for s in overlap_all
                        if _seg_kind(s) not in ("work", "sleep", "entertainment",
                                                "breakfast", "lunch", "dinner", "meal")]
                if rest:
                    target = max(rest, key=lambda s: min(s.end, ee) - max(s.start, es))
            if target is None:
                if any(_seg_kind(s) in ("work", "sleep") for s in overlap_all):
                    return {"ok": False,
                            "skipped": "后续日程此时段是工作/上课/睡眠，没有可顶替的娱乐段"}
                return {"ok": False, "skipped": "后续日程里没有可顶替的娱乐段"}
        else:
            if overlap_all:
                target = max(overlap_all, key=lambda s: min(s.end, ee) - max(s.start, es))
            elif future_orig:
                target = min(future_orig, key=lambda s: abs(s.start - es))

        event_doing = _squeeze(
            str(event.get("doing") or event.get("label") or "临时安排") +
            (f"，在{event.get('place')}" if event.get("place") else ""), 120)
        event_line = f"- {_hhmm(es)}-{_hhmm(ee)}：{event_doing}"
        for k, label in (("label", "名称"), ("note", "备注")):
            v = str(event.get(k) or "").strip()
            if v:
                event_line += f"（{label}：{_squeeze(v, 40)}）"

        rem = max(1, 1440 - cut)
        span_h = max(1, rem // 60)
        lo_cfg = max(3, min(16, int(self._cfg("LIFE_PLAN_MIN_SEGMENTS", PLAN_MIN_SEGMENTS))))
        hi_cfg = max(lo_cfg, min(PLAN_MAX_SEGMENTS,
                                 int(self._cfg("LIFE_PLAN_MAX_SEGMENTS", PLAN_MAX_SEGMENTS))))
        lo = max(2, min(lo_cfg, 3 + span_h // 3))
        hi = max(lo, min(hi_cfg, 3 + span_h))

        lines: List[str] = [
            f"日程修订：{date_key}，现在是 {_hhmm(cut)}。",
            f"触发时刻：{_hhmm(cut)}；只改写此刻之后**还没发生**的日程。",
            "",
            "【原定后续日程（将被改写）】",
        ]
        lines += [f"- {s.window} {s.doing}（{s.feel}）" for s in future_orig]
        lines += [
            "",
            "【临时事件（必须原样安排，时间不能变）】",
            event_line,
            "",
        ]
        if target is not None and ev_kind in _KIND_LABELS:
            lines += [
                "【同类事件顶替】",
                f"原日程里的{_KIND_LABELS.get(ev_kind, '同类安排')}"
                f"（{target.window} {target.doing}）要用上面的临时事件顶替，原段不要再保留。",
                "",
            ]
        lines += [
            "【改写要求】",
            f"- 只输出从 {_hhmm(cut)} 到 24:00 的完整段落：首段从 {_hhmm(cut)} 开始，"
            "最后一段到 24:00 结束，前后相接，尽量不留空档。",
            f"- 段落数 {lo}-{hi}；每段 window 写成 HH:MM-HH:MM。",
            "- 以临时事件为锚点重排其余未发生的段落：提前准备、临时事件、之后收尾要自然衔接。",
            "- doing 写具体的小动作；feel 用 1-3 个短词；mood 是这一段的心情底子（-40~40）。",
            "- 允许保留原日程里合理的段落，但要把时间线重新排顺；不要出现这个世界没有的东西。",
            "- 只回 JSON，不要解释："
            '{"summary": "一句话说修订后的今天", "segments": '
            '[{"window": "HH:MM-HH:MM", "doing": "...", "feel": "...", "mood": 0}]}',
        ]
        persona = await self._persona_text()
        system = ("你在替一个角色修订当天的日程。她的设定如下，修订要贴着这个设定过。\n"
                  f"【角色】\n{persona or '（设定缺失，按作息规律、生活平淡的普通人来写）'}")
        raw = await self._ask_model("\n".join(lines), system=system,
                                    task=f"life_temp_rewrite:{date_key}",
                                    max_tokens=self._plan_tokens(1))
        if not raw:
            return {"ok": False, "skipped": "模型调用失败"}
        payload = _loose_json(raw)
        fut = _parse_rewrite_segments(payload)
        if not fut:
            return {"ok": False, "skipped": "模型输出无法解析"}
        norm_fut: List[Segment] = []
        for s in fut:
            a, b = max(int(s.start), cut), min(int(s.end), 1440)
            if b > a and s.doing:
                norm_fut.append(Segment(a, b, s.doing, s.feel, s.mood))
        norm_fut.sort(key=lambda x: x.start)
        if not norm_fut:
            return {"ok": False, "skipped": "模型输出没有有效段落"}
        # 同类事件（早/午/晚饭）必须由临时事件顶替：模型若还保留了原同类事件的旧段，剔掉。
        # 只剔与原同类段时间重叠 ≥ 一半的段，避免误删「饭局散了」这类叙述段。
        if target is not None and ev_kind in _KIND_LABELS:
            def _same_kind(seg: Segment) -> bool:
                if ev_kind == "entertainment":
                    return _activity_kind(f"{seg.doing} {seg.feel}", seg.start) == "entertainment"
                if ev_kind == "meal":
                    return bool(_meal_kind(f"{seg.doing} {seg.feel}", seg.start))
                return _meal_kind(f"{seg.doing} {seg.feel}", seg.start) == ev_kind

            kept: List[Segment] = []
            for s in norm_fut:
                ov = max(0, min(s.end, target.end) - max(s.start, target.start))
                span = max(1, int(s.end) - int(s.start))
                same_text = (s.doing == target.doing or
                             (target.doing[:20] and target.doing[:20] in s.doing))
                if _same_kind(s) and ov * 2 >= span and same_text:
                    continue
                kept.append(s)
            norm_fut = kept

        anchor_s, anchor_e = max(es, cut), min(ee, 1440)
        if anchor_e <= anchor_s:
            return {"ok": False, "skipped": "临时事件不在可改写范围内"}
        ev_feel = target.feel if target is not None else ""
        ev_mood = int(target.mood) if target is not None else 0
        trimmed: List[Segment] = []
        for s in norm_fut:
            if s.end <= anchor_s or s.start >= anchor_e:
                trimmed.append(s)
            else:
                if s.start < anchor_s:
                    trimmed.append(Segment(s.start, anchor_s, s.doing, s.feel, s.mood))
                if s.end > anchor_e:
                    trimmed.append(Segment(anchor_e, s.end, s.doing, s.feel, s.mood))
        event_seg = Segment(anchor_s, anchor_e, event_doing, ev_feel, ev_mood)
        trimmed.append(event_seg)
        trimmed.sort(key=lambda x: x.start)
        if trimmed and trimmed[0].start > cut and trimmed[0] is not event_seg:
            first = trimmed[0]
            trimmed[0] = Segment(cut, first.end, first.doing, first.feel, first.mood)
        if trimmed and trimmed[-1].end < 1440:
            last = trimmed[-1]
            trimmed.append(Segment(last.end, 1440, "睡下了，等这一天过去", "安宁", 0))

        # 去掉模型可能给出的重叠段（保留先出现的时间段），并合并完全相同的相邻段
        merged: List[Segment] = []
        for s in sorted(past + trimmed, key=lambda x: x.start):
            if merged and s.start < merged[-1].end:
                if s.end <= merged[-1].end:
                    continue
                s = Segment(merged[-1].end, s.end, s.doing, s.feel, s.mood)
            if merged and s.start == merged[-1].end and s.doing == merged[-1].doing \
                    and s.feel == merged[-1].feel and s.mood == merged[-1].mood:
                merged[-1].end = s.end
                continue
            if s.end > s.start and s.doing:
                merged.append(s)

        ok, why = validate_plan(merged)
        if not ok:
            return {"ok": False, "skipped": f"改写结果不合格: {why}"}
        summary = _squeeze(payload.get("summary") if isinstance(payload, dict) else "", 80)
        plan = DayPlan(summary or base_plan.summary, merged, source="temp_rewrite")
        return {
            "ok": True, "plan": plan, "date": date_key, "trigger_minute": cut,
            "target": (f"{target.window} {target.doing}" if target is not None else ""),
            "ev_kind": ev_kind,
        }

    # ---- 注入入口（B2：接进 persona_prompt） ----
    async def block_for(self, chat_key: str, *, now: Optional[float] = None,
                        score: int = 0, mood: int = 0,
                        plan_override: Optional[DayPlan] = None) -> str:
        """给 prompt 用的生活块。**永不抛异常、永不阻塞回复**。

        两个设计约束：
        - 跨天那一轮**不在这里等生成**（要调模型，几秒钟）：本轮先返回空，
          后台滚一次，下一轮就有了。回复延迟比"少一句生活背景"重要得多。
        - 渲染结果按频道缓存 ``BLOCK_CACHE_TTL`` 秒，免得每轮都读一遍 store。
        """
        if not self.on or not bool(self._cfg("LIFE_INJECT_ENABLED", True)):
            return ""
        ts = _now() if now is None else float(now)
        date_key = _today()
        # 缓存键要带上「说得多细」和「要不要收着」—— 同一频道不同用户档位不同，
        # 只按 chat_key 缓存会把 A 的细化版本发给还不熟的 B。
        cache_key = (chat_key, date_key, int(score) >= 20, int(mood) <= -30, self._horizon())
        if plan_override is not None:
            cache_key = cache_key + (
                f"{getattr(plan_override, 'built_at', '')}|{len(plan_override.segments or [])}",)
        # 跨天时先裁掉昨天的条目（O(1) 判断，只有换天那一刻才真的扫一遍）
        if date_key != _CACHE_DAY:
            dropped = prune_block_cache(date_key)
            if dropped:
                logger.info(f"[life] 清理过期块缓存 {dropped} 条（{_CACHE_DAY} → {date_key}）")
        cached = _BLOCK_CACHE.get(cache_key)
        if cached is not None and ts - cached[0] < BLOCK_CACHE_TTL:
            return cached[1]

        state = await self.load()
        # 顺手记下当前段 base：展示层要用，放这儿就不必多读一次 store
        try:
            _BASE_MOOD[date_key] = seed_mood(state)
        except Exception:  # noqa: BLE001
            pass
        if state.date != date_key or state.plan is None:
            # 跨天：本轮不阻塞，后台滚一次（同一进程内同一频道只滚一次）
            if cache_key not in _ROLLING:
                _ROLLING.add(cache_key)

                async def _roll() -> None:
                    try:
                        await self.ensure_today()
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(f"[life] 后台滚动失败: {exc!r}")
                    finally:
                        _ROLLING.discard(cache_key)
                        _BLOCK_CACHE.pop(cache_key, None)

                try:
                    asyncio.get_event_loop().create_task(_roll())
                except Exception:  # noqa: BLE001
                    _ROLLING.discard(cache_key)
            _BLOCK_CACHE[cache_key] = (ts, "")
            return ""

        # 手感衰减：节流到 ENERGY_TICK_SECONDS，避免每轮都写库
        global _LAST_TICK
        if state.vitals is not None and ts - _LAST_TICK >= ENERGY_TICK_SECONDS:
            _LAST_TICK = ts
            if self.tick(state, now=ts):
                await self.save(state)

        if plan_override is not None:
            try:
                state = DayState.from_json(state.to_json())
                state.plans[date_key] = plan_override
                state.date = date_key
                _BASE_MOOD[date_key] = seed_mood(state)
            except Exception:  # noqa: BLE001
                pass
        text = self.render(state, chat_key=chat_key, score=score, mood=mood)
        _BLOCK_CACHE[cache_key] = (ts, text)
        return text


# ---------------- 模块级装配 ----------------

_ENGINE: Optional[Engine] = None
#: 渲染生活块时顺手记下的「当前段 base」（date -> mood）。
#: 展示层（心情 = float + 权重×base）零成本读取，不必为此再读一次 store。
_BASE_MOOD: Dict[str, int] = {}


def base_mood_cached(date_key: Optional[str] = None) -> int:
    """取缓存里的当前段 base；没有就 0（调用方按"没有底子"处理）。"""
    try:
        return int(_BASE_MOOD.get(date_key or _today(), 0))
    except Exception:  # noqa: BLE001
        return 0


_BLOCK_CACHE: Dict[Any, Tuple[float, str]] = {}
_ROLLING: set = set()
#: 上一次清理块缓存时的日期。只在跨天时清，不是每轮都扫一遍。
_CACHE_DAY = ""


def prune_block_cache(today: str) -> int:
    """丢掉非今天的缓存条目，返回清理条数。

    缓存键里含日期（同一频道不同档位/不同天各一份），过期日期的条目**再也不会被命中**，
    只是留在字典里。长期运行的实例会按「频道数 × 天数 × 4」缓慢增长，
    所以每天第一次用到时按日期整批裁掉。
    """
    global _CACHE_DAY
    _CACHE_DAY = today
    stale = [k for k in list(_BLOCK_CACHE)
             if isinstance(k, tuple) and k and k[1] != today]
    for key in stale:
        _BLOCK_CACHE.pop(key, None)
    return len(stale)
_LAST_TICK = 0.0


def attach(engine: Optional[Engine]) -> None:
    global _ENGINE
    _ENGINE = engine


def engine() -> Optional[Engine]:
    return _ENGINE


def is_on() -> bool:
    return bool(_ENGINE is not None and _ENGINE.on)
