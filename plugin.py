"""
# 三档背景记忆 (nekro_persona)

给角色一层**分层注入的背景记忆**：她是谁、经历过什么、这个世界是什么样的。
按「什么时候该想起来」分成三档，各有硬预算，避免把提示词塞满。

## 一、三档分工

- **1 档 `backgrounds/tier1/`**：身份级，每轮直接注入（内容静态 → 提示词前缀缓存友好）
- **2 档 `backgrounds/tier2/`**：细节级，**提到才检索注入**（triggers 关键词优先 + 向量兜底，硬预算）
- **3 档 `backgrounds/tier3/`**：世界知识（角色之外的人 / 地点 / 势力 / 术语），提到才检索。
  **不受好感度门控** —— 常识不该因为不熟就不说；与 1/2 档「她亲历的事」严格分开措辞。

## 二、好感度的角色：解锁标尺

好感度在本插件里主要作为**记忆的解锁条件**：每条 1/2 档记忆可设 `min_favor`，
关系没到就进不了正文，改为列入「暂时不想细说的事」（措辞由 `favor.json` 的 `avoid` 定义）。
分数落在哪个档位，同时决定该档位的互动指引（`stage_guides`）。

本插件为独立实现：三档记忆、`min_favor` 解锁门控、好感度衰减与回升、
防刷分约束、档案禁写词、排行榜卡片、备忘录与 WebUI 均在本项目内实现。

## 三、设计取舍（实测教训）

- 2/3 档检索的 query 用【最近消息原文】，不用 LLM 生成（LLM query 是文档腔，实测 0.32 vs 0.49）
- 2 档偏精确：1 档已兜住身份，漏召回不致命，误召回反而会带偏话题
- 3 档不受门控：世界常识谁问都能答，但用 `familiarity` 控制语气分寸，角色不该「全知」
- 1 档静态、2/3 档多数轮次为空 → 系统提示词前缀缓存友好
- 嵌入失败要能降级（嵌入 API 会突发 429），且降级函数必须与查询侧参数完全一致

## 四、数据位置

`{插件数据目录}/backgrounds/` 下的 `tier1|tier2|tier3/*.json` 与 `favor.json`（门控配置）。
包内自带一份同结构示例，仅在数据目录不存在时作为种子复制，之后升级插件不会覆盖数据。
"""

from __future__ import annotations

import random
import asyncio
import threading
import hashlib
import json
import math
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Annotated, Dict, List

from pydantic import BaseModel, Field

from nekro_agent.api import i18n, schemas
from nekro_agent.api.plugin import (
    ConfigBase,
    ExtraField,
    NekroPlugin,
    SandboxMethodType,
)
from nekro_agent.api.signal import MsgSignal
from nekro_agent.schemas.chat_message import ChatMessage
from nekro_agent.services.command.base import CommandPermission
from nekro_agent.services.command.ctl import CmdCtl
from nekro_agent.services.command.schemas import (
    Arg,
    CommandExecutionContext,
    CommandOutputSegment,
    CommandOutputSegmentType,
    CommandResponse,
)

plugin = NekroPlugin(
    name="人格记忆",
    module_name="nekro_persona",
    description="三档背景记忆（常驻身份 / 按需往事 / 世界知识）+ 好感度解锁门控 + tier4 生长层（身份锚点 / 频道笔记）+ 种子/生长导出分离",
    version="2.9.2",
    author="NTidal",
    url="https://github.com/NTidal/nekro_persona",
    i18n_name=i18n.i18n_text(
        zh_CN="人格记忆",
        en_US="Persona Memory",
    ),
    i18n_description=i18n.i18n_text(
        zh_CN="三档背景记忆（常驻身份 / 按需往事 / 世界知识）+ 好感度解锁门控 + tier4 生长层（身份锚点 / 频道笔记）",
        en_US="Tiered background memory (always-on identity / on-demand past / world knowledge) with favorability gating + a tier4 growth layer (identity anchors / channel notes)",
    ),
    allow_sleep=False,
    sleep_brief="用于维护角色三档背景记忆与解锁门控，需常驻。",
    webui_path="/",  # 扩展：WebUI 走插件路由（见文件末尾 mount_router）
)


def _fav_field(
    default: object = None,
    title: str = "",
    desc: str = "",
    *,
    en_title: str = "",
    en_desc: str = "",
    factory: object = None,
    extra: Dict[str, object] | None = None,
    **bounds: object,
):
    """构造一个带中英 i18n 的配置字段。

    本插件的配置项有近四十个，每项都要 title / description / i18n 三份文案。
    逐字段手写样板会让配置类膨胀到三百多行且极易写漏，故统一经由这里构造：
    `title` / `desc` 同时作为中文文案，英文缺省时回落到中文。
    """
    schema = ExtraField(
        **(extra or {}),
        i18n_title=i18n.i18n_text(zh_CN=title, en_US=en_title or title),
        i18n_description=i18n.i18n_text(zh_CN=desc, en_US=en_desc or desc),
    ).model_dump()
    common: Dict[str, object] = {"title": title, "description": desc,
                                 "json_schema_extra": schema}
    common.update(bounds)
    if factory is not None:
        common["default_factory"] = factory
    else:
        common["default"] = default
    return Field(**common)


@plugin.mount_config()
class FavorabilityConfig(ConfigBase):
    """插件配置。分五组：三档记忆 / 解锁门控与关系 / 备忘录 / 排行榜 / WebUI"""

    # ==================== WebUI ====================
    WEBUI_ACCESS_KEY: str = _fav_field(
        "", "WebUI 访问密钥",
        "留空不校验；填写后访问本插件 WebUI 需要提供该密钥（前端会弹窗询问）",
        en_title="WebUI Access Key",
        en_desc="Leave empty to skip auth; otherwise the WebUI asks for this key",
    )

    # ==================== 三档记忆 ====================
    TIER1_MAX_CHARS: int = _fav_field(
        2000, "1 档单轮字符预算",
        "身份级记忆每轮直接注入，这是其硬上限；超出按 weight 降序截断（被丢弃的条目请考虑降到 2 档）。",
        en_title="Tier 1 Char Budget",
        en_desc="Hard cap for always-injected identity memories; overflow is dropped by weight",
    )
    TIER2_MAX_ENTRIES: int = _fav_field(
        2, "2 档单轮条数上限", "单轮最多注入几条「想起来的往事」",
        en_title="Tier 2 Entry Limit", en_desc="Max tier 2 entries injected per turn",
    )
    TIER2_MAX_CHARS: int = _fav_field(
        500, "2 档单轮字符预算", "单轮注入的 2 档记忆字符数上限",
        en_title="Tier 2 Char Budget", en_desc="Char budget for tier 2 injection per turn",
    )
    TIER2_SIM_THRESHOLD: float = _fav_field(
        0.35, "2 档向量阈值",
        "细节级记忆的检索阈值。原按 30 条实测标定（噪声上限 0.311 / 相关下限 0.351）；"
        "条目变多后噪声上限会上升，需要重新标定。",
        en_title="Tier 2 Similarity Threshold",
        en_desc="Retrieval threshold for tier 2; recalibrate as the library grows",
    )
    TIER2_SCAN_MSGS: int = _fav_field(
        32, "2 档扫描消息条数", "判断「是否提到」时回看多少条最近消息",
        en_title="Tier 2 Scan Depth", en_desc="Recent messages scanned to decide whether a topic came up",
    )
    TIER3_ENABLED: bool = _fav_field(
        True, "启用 3 档（世界知识）",
        "关闭后完全不检索、不注入 3 档。3 档不受好感度门控。",
        en_title="Enable Tier 3 (World Knowledge)",
        en_desc="When off, tier 3 is neither searched nor injected; tier 3 ignores favorability gating",
    )
    TIER3_MAX_ENTRIES: int = _fav_field(
        3, "3 档单轮条数上限", "单轮最多注入几条世界知识",
        en_title="Tier 3 Entry Limit", en_desc="Max world-knowledge entries injected per turn",
    )
    TIER3_MAX_CHARS: int = _fav_field(
        700, "3 档单轮字符预算", "单轮注入的世界知识字符数上限",
        en_title="Tier 3 Char Budget", en_desc="Char budget for tier 3 injection per turn",
    )
    TIER3_SIM_THRESHOLD: float = _fav_field(
        0.35, "3 档向量阈值",
        "世界知识库的检索阈值。条目变多后噪声上限会上升，需要重新标定。",
        en_title="Tier 3 Similarity Threshold",
        en_desc="Retrieval threshold for world knowledge; recalibrate as the library grows",
    )
    TIER3_SCAN_MSGS: int = _fav_field(
        32, "3 档扫描消息条数", "判断「是否提到」时回看多少条最近消息",
        en_title="Tier 3 Scan Depth", en_desc="Recent messages scanned to decide whether a topic came up",
    )

    # ==================== 查询文本构成（v2.0.x）====================
    # 默认全部保持旧行为（只纳入人类消息）。开启理由见 memory._recent_text 的注释：
    # 工具识别结果（如人脸识别出的角色名）落库为 SYSTEM 行，本不参与检索，
    # 而角色自己的回复里通常会复述该名字 —— 纳入 bot 回复即可救回。
    QUERY_INCLUDE_BOT: bool = _fav_field(
        False, "检索文本纳入角色自己的回复",
        "开启后角色自己的回复也参与关键词匹配。用于救回「工具识别结果」——"
        "例如人脸识别出的角色名，它落库为系统消息本不参与检索，"
        "但角色回复里通常会复述该名字，于是下一轮就能命中该角色的记忆。"
        "默认关闭（保持旧行为）。",
        en_title="Include Bot Replies in Query",
        en_desc="Let the character's own replies participate in keyword matching (recovers tool-recognized names)",
    )
    QUERY_BOT_MAX: int = _fav_field(
        2, "纳入角色回复条数上限",
        "最多纳入最近几条角色回复；用于防止「自我引用循环」占满扫描窗口。"
        "仅在上面的开关打开时生效。",
        en_title="Max Bot Replies in Query",
        en_desc="Cap on how many recent bot replies enter the query text (guards against self-reinforcement)",
    )
    QUERY_INCLUDE_TOOL_FACTS: bool = _fav_field(
        False, "检索文本纳入含触发词的系统消息",
        "开启后，系统消息（工具结果）**仅在其包含已知触发词时**才参与检索。"
        "这是白名单：好感度回执、msg_id 转储等噪声不含触发词，结构上不会被纳入。"
        "默认关闭。",
        en_title="Include Tool Facts in Query",
        en_desc="Include SYSTEM rows only when they contain a known trigger (whitelist, keeps receipts out)",
    )
    QUERY_INCLUDE_SENDER_NAME: bool = _fav_field(
        False, "检索文本纳入发送者昵称",
        "开启后每条**人类**消息前面加上发送者的群昵称，让「谁在说话」也成为检索依据 —— "
        "多人 RP 群里以角色名活动的成员发言时，本角色会更容易想起对方。"
        "⚠️ 只对人类消息生效，角色自己的名字不加（否则会自我触发）。"
        "实测该开关会新增约 3% 消息（3242/106449）的触发。默认关闭。",
        en_title="Include Sender Names in Query",
        en_desc="Prefix each human message with its sender nickname; human senders only, never the bot's own name",
    )

    # ==================== 记忆生命周期（A2/A3，默认关闭）====================
    # 开启后：2/3 档条目按「作者 weight × 热度」排序，常被想起的记忆更稳、
    # 长期冷门的在超预算时优先让位。**只影响排序与截断，绝不删除或改写作者内容**；
    # 高 weight 条目豁免；关闭时行为与不开此功能完全一致。
    LIFECYCLE_ENABLED: bool = _fav_field(
        False, "启用记忆生命周期（热度排序）",
        "开启后 2/3 档按 weight×热度 排序：常命中的记忆更稳，冷门的在超预算时优先让位。"
        "只影响排序，不删除/不改写你的内容；关闭时行为不变。",
        en_title="Enable Memory Lifecycle (heat ranking)",
        en_desc="Rank tier 2/3 by weight x heat; affects ordering only, never edits your content",
    )
    LIFECYCLE_HALF_LIFE_DAYS: int = _fav_field(
        30, "热度半衰期（天）", "多少天未命中后热度衰减到一半",
        en_title="Heat Half-life (days)", en_desc="Days until an unused memory's heat halves",
    )
    LIFECYCLE_FLOOR: float = _fav_field(
        0.6, "热度下限", "再冷也不会低于此系数（0~1）；保证冷门记忆永不彻底消失",
        en_title="Heat Floor", en_desc="Minimum heat factor; cold memories never fully vanish",
    )
    LIFECYCLE_PROTECT_WEIGHT: int = _fav_field(
        4, "豁免降权的 weight 阈值", "weight ≥ 此值的条目完全不受热度降权（保护核心设定）",
        en_title="Protect Weight", en_desc="Entries with weight >= this are exempt from heat demotion",
    )
    LIFECYCLE_REINFORCE_BONUS: int = _fav_field(
        10, "命中强化步进（×0.01）", "每次命中回补的热度（填 10 = 0.10）；常被想起的记忆回升更快",
        en_title="Reinforce Bonus (x0.01)", en_desc="Heat restored per hit (10 = 0.10)",
    )

    # ==================== 独立嵌入后端（v1.6.0，默认用 NA 内置）====================
    # 设为 custom 可让 persona 检索用独立的 OpenAI 兼容嵌入端点（自建服务、本地推理
    # 服务、各类商业 API 均可），与 NA 全局嵌入解耦。条目侧与查询侧自动同源。
    # ⚠️ 对外文案（README / WebUI / 配置项描述）一律不得出现具体厂商名与模型名——
    #    那会暴露部署方在用基础设施。示例统一用 your-endpoint.example 这类占位。
    # ⚠️ 切换嵌入模型后：向量缓存按签名自动作废重建；且 0.35 阈值必须用
    #    scripts/calibrate_threshold.py 重新标定（不同模型分数分布不同）。
    EMBED_PROVIDER: str = _fav_field(
        "na", "嵌入后端", "na=用 NekroAgent 内置嵌入；custom=用下面自配的 OpenAI 兼容端点",
        en_title="Embedding Backend",
        en_desc="na = NekroAgent built-in; custom = your own OpenAI-compatible endpoint",
    )
    EMBED_BASE_URL: str = _fav_field(
        "", "嵌入端点 Base URL",
        "custom 必填。端点根地址（OpenAI 兼容），插件会在其后拼 /embeddings",
        en_title="Embedding Base URL",
        en_desc="Required for custom; the OpenAI-compatible endpoint root URL",
    )
    EMBED_API_KEY: str = _fav_field(
        "", "嵌入 API Key", "custom 的密钥；本地 / 自建端点通常可留空或随意填一个占位值",
        en_title="Embedding API Key", en_desc="Key for custom endpoint; local servers may leave blank",
    )
    EMBED_MODEL: str = _fav_field(
        "", "嵌入模型名", "custom 必填。填你所用端点支持的嵌入模型标识，须与实际部署一致",
        en_title="Embedding Model",
        en_desc="Required for custom; must match the model served by your endpoint",
    )
    EMBED_DIMENSIONS: int = _fav_field(
        0, "嵌入维度（0=模型默认）", ">0 时显式传 dimensions，须与模型实际输出一致；留 0 由模型决定",
        en_title="Embedding Dimensions", en_desc="0 = model default; must match actual output dim",
    )
    EMBED_BATCH_SIZE: int = _fav_field(
        10, "嵌入批量大小",
        "custom 批量嵌入每次请求的文本条数。部分端点对单次条数 / 总 token 有上限，"
        "超限会返回 400（本插件会自动对半拆并重试），不确定时设小一些更高效，一般 10 是安全值",
        en_title="Embedding Batch Size",
        en_desc="Texts per custom batch request; some endpoints cap it and return 400, "
                "the plugin then splits the batch automatically",
    )

    # ==================== 解锁门控与关系 ====================
    DEFAULT_SCORE: int = _fav_field(
        0, "新档案初始分", "首次出现的新用户，其关系档案的起始评分",
        en_title="Default Score", en_desc="Starting score for a newly created user archive",
    )
    MAX_ABS_SCORE: int = _fav_field(
        100, "评分绝对值上限", "所有评分被夹在 ±该值之内",
        en_title="Max Absolute Score", en_desc="Scores are clamped within ± this value",
    )
    MAX_EVENT_HISTORY: int = _fav_field(
        8, "档案变动记录保留数", "每份档案最多保留几条关系变动记录",
        en_title="Event History Limit", en_desc="How many change events each archive keeps",
    )
    PROMPT_EVENT_LIMIT: int = _fav_field(
        3, "注入时展示的变动条数", "注入关系卡时附带展示的最近变动条数",
        en_title="Prompt Event Limit", en_desc="Recent events shown in the injected relationship card",
    )
    GROUP_OVERVIEW_LIMIT: int = _fav_field(
        3, "回退总览展示数", "没有明确触发用户时，最多摘要展示几份最近活跃的档案",
        en_title="Fallback Overview Limit", en_desc="Profiles summarized when no triggering user is known",
    )
    MAX_TAGS: int = _fav_field(
        6, "档案标签上限", "每份档案最多保留几个关系标签",
        en_title="Tag Limit", en_desc="Max relationship tags kept per archive",
    )

    # ---- 冷却：长期不互动自动降温 ----
    DECAY_ENABLED: bool = _fav_field(
        True, "启用好感度衰减", "长时间不互动时自动降低关系分",
        en_title="Enable Decay", en_desc="Slowly lower scores when a user stops interacting",
    )
    DECAY_INTERVAL_HOURS: int = _fav_field(
        24, "衰减间隔（小时）", "超过这个时长没有互动，就结算一次衰减",
        en_title="Decay Interval (hours)", en_desc="Idle time before a decay settlement runs",
    )
    DECAY_PERCENT: int = _fav_field(
        3, "每次衰减比例（%）", "按当前分数扣除的比例，向上取整（默认每天约 3%）",
        en_title="Decay Percent", en_desc="Percent of the current score removed per settlement (rounded up)",
    )
    DECAY_KEEP_TIER: bool = _fav_field(
        True, "衰减不立刻降档（有期限）",
        "未互动时长不超过「档位保底时长」时，分数不会跌破当前档位的下界；超时后逐级解锁",
        en_title="Keep Tier Within Grace", en_desc="Within the grace period the score will not drop below the current tier floor",
    )
    DECAY_TIER_GRACE_HOURS: int = _fav_field(
        168, "档位保底时长（小时）",
        "未互动超过该时长后，允许的档位下界向下解锁一级；每再过同样的时长再解锁一级。"
        "填 0 表示不保底（可一路衰减到 0）。注意：该值应大于「分数衰减到档位下界所需时间」，否则保底没有意义。",
        en_title="Tier Grace Hours",
        en_desc="After this idle period the tier floor unlocks one level, then one more per period; 0 disables the floor",
        ge=0, le=8760,
    )

    # ---- 回升：负分缓慢回到 0 ----
    RECOVER_ENABLED: bool = _fav_field(
        True, "启用好感度回升",
        "长期处于负分的用户会随时间缓慢回升，最多回到 0，不会自动变成正数",
        en_title="Enable Recovery", en_desc="Negative scores creep back toward 0 over time, never above it",
    )
    RECOVER_INTERVAL_HOURS: int = _fav_field(
        12, "回升间隔（小时）", "超过这个时长没有互动，就结算一次回升",
        en_title="Recovery Interval (hours)", en_desc="Idle time before a recovery settlement runs",
    )
    RECOVER_PERCENT: int = _fav_field(
        5, "每次回升比例（%）", "按负分绝对值计算并向上取整，每次至少 +1，封顶 0",
        en_title="Recovery Percent", en_desc="Percent of the negative score recovered per settlement (min +1, capped at 0)",
    )

    # ---- 调整约束：防止分数被刷 ----
    FAVOR_SCALE_MODE: int = _fav_field(
        2, "好感度松紧档位",
        "1=宽松 / 2=正常 / 3=严格。这一档会一并决定：单次上限、最小间隔、"
        "每日加减上限、边际递减曲线、理由校验强度——即下面那几个 FAVOR_ 字段"
        "（已由本档位接管，单独改它们不再生效）。",
    )
    FAVOR_MAX_SINGLE_DELTA: int = _fav_field(
        5, "【已被 FAVOR_SCALE_MODE 接管】单次调整上限", "单次 delta 的绝对值上限，超出会被钳制（挡住 +100 这类失控）",
        en_title="Max Single Delta", en_desc="Absolute cap for one adjustment; larger values are clamped",
    )
    FAVOR_MIN_INTERVAL_MINUTES: int = _fav_field(
        120, "【已被 FAVOR_SCALE_MODE 接管】同一用户最小调整间隔（分钟）", "防止对同一个人一天内反复加减",
        en_title="Min Interval (minutes)", en_desc="Minimum gap between two adjustments for the same user",
    )
    FAVOR_MAX_DAILY_GAIN: int = _fav_field(
        5, "【已被 FAVOR_SCALE_MODE 接管】每日净加分上限", "同一个用户一天之内最多净加多少分",
        en_title="Daily Gain Cap", en_desc="Max net score gain per user per day",
    )
    FAVOR_MAX_DAILY_LOSS: int = _fav_field(
        10, "【已被 FAVOR_SCALE_MODE 接管】每日净扣分上限", "同一个用户一天之内最多净扣多少分（比加分放宽）",
        en_title="Daily Loss Cap", en_desc="Max net score loss per user per day (looser than gain)",
    )
    FAVOR_MARGINAL_DECAY: bool = _fav_field(
        True, "【已被 FAVOR_SCALE_MODE 接管】加分边际递减", "分数越高，同样的行为加分越少（85 分以上几乎加不动），让高档位保持稀缺",
        en_title="Marginal Decay", en_desc="Higher scores gain less from the same behavior, keeping top tiers rare",
    )
    FAVOR_REQUIRE_CONCRETE_REASON: bool = _fav_field(
        True, "【已被 FAVOR_SCALE_MODE 接管】理由必须具体", "理由只有主观氛围词、没有可验证的具体行为时，本次不加分",
        en_title="Require Concrete Reason", en_desc="Vague reasons without a concrete behavior do not earn points",
    )
    FAVOR_FORBIDDEN_PROFILE_WORDS: List[str] = _fav_field(
        None, "档案禁写词（额外）",
        "这些词不会写进用户档案：正文命中会替换成中性称谓，标签命中会被丢弃。"
        "用于防止模型写入独占性关系（例如「最重要的人」）。留空则只用内置默认词；"
        "人设若有专属称呼、且任何群友都不该被这样称呼，在此追加。",
        en_title="Extra Forbidden Profile Words",
        en_desc="Hits in text are replaced with a neutral term and tagged hits are dropped; empty uses built-in defaults only",
        factory=list,
        extra={"sub_item_name": "禁写词"},
    )

    # ==================== 备忘录 ====================
    MEMO_ENABLED: bool = _fav_field(
        True, "启用频道备忘录", "让角色能在频道里自己记长期备忘（可设过期时间与好感度门槛）",
        en_title="Enable Memos", en_desc="Let the character keep long-term memos per channel (with expiry and gating)",
    )
    MEMO_GUIDE_ALWAYS: bool = _fav_field(
        True, "常驻备忘录引导",
        "即使当前频道一条备忘都没有，也注入一段「什么时候该记」的引导。"
        "不开的话模型只在工具列表里看到 save_memo 这个名字，几乎不会主动用（实测 4763 次代码执行里只用过 1 次）。",
        en_title="Always Inject Memo Guide",
        en_desc="Inject the when-to-write guidance even when the channel has no memo yet",
    )
    MEMO_MAX_ITEMS: int = _fav_field(
        80, "单频道备忘上限", "超出后新的写入会被拒绝，需要先清理旧备忘",
        en_title="Memo Limit", en_desc="Further writes are rejected once the channel reaches this many memos",
    )
    MEMO_MAX_CONTENT_CHARS: int = _fav_field(
        400, "单条备忘内容上限", "写入时强制截断；宁可写短，也不要长到读取时被迫截断",
        en_title="Memo Content Limit", en_desc="Enforced on write; better short than truncated on read",
    )
    MEMO_INJECT_RECENT: int = _fav_field(
        2, "无条件注入的最近条数", "最近更新的几条备忘每轮都会注入",
        en_title="Always-injected Recent Memos", en_desc="Most recently updated memos injected every turn",
    )
    MEMO_INJECT_MATCHED: int = _fav_field(
        3, "话题命中时额外注入条数", "被当前话题命中时，额外注入几条",
        en_title="Topic-matched Memos", en_desc="Extra memos injected when the current topic matches",
    )
    MEMO_INJECT_CHARS: int = _fav_field(
        900, "备忘录单轮字符预算", "一轮里注入的备忘总字符上限",
        en_title="Memo Char Budget", en_desc="Total char budget for memo injection per turn",
    )
    MEMO_DEDUP_MIN_KEY_LEN: int = _fav_field(
        2, "包含式去重的最短标题长度",
        "标题归一化后，短标题被长标题完整包含即视为同一条并覆盖。"
        "不用相似度阈值：实测「小明生日」与「小红生日」相似度 0.75，会被误合并。",
        en_title="Dedup Min Key Length",
        en_desc="Containment-based dedup: a shorter title fully contained in a longer one is treated as the same memo",
    )

    # ==================== 关系记忆（memory_log · 自动沉淀的事件史）====================
    # 与 tier4 note 的分工：note 是角色自己记的功能小抄（模型主动写），
    # memory_log 是系统自动沉淀的「事件史」——谁做了什么、发生了什么。
    # 素材来自 exec_code 里 adjust_favorability 的 reason 与 send_voice_clone 的文本，
    # **不看 delta、不看是否被规则拒绝**：严格模式下被拒的调用同样贡献素材，
    # 因为「事件发生了」与「分数涨没涨」是正交的两件事。
    MEMLOG_ENABLED: bool = _fav_field(
        True, "启用关系记忆（自动沉淀事件史）",
        "后台定期把互动归纳成事件记忆并注入对话。关闭后不沉淀也不注入，已有数据保留。",
        en_title="Enable Relationship Memory Log",
        en_desc="Periodically consolidate interactions into event memories and inject them",
    )
    MEMLOG_MODEL_GROUP: str = _fav_field(
        "", "归纳用的模型组",
        "留空则用 USE_MODEL_GROUP。该模型需要支持 JSON 输出；建议用便宜的对话模型。",
        en_title="Consolidation Model Group",
        en_desc="Model group for consolidation; empty means USE_MODEL_GROUP",
    )
    MEMLOG_BATCH_MIN_ITEMS: int = _fav_field(
        20, "攒批条数",
        "积累到多少条素材才触发一次归纳（太小会频繁调模型，太大会延迟）",
        en_title="Batch Min Items", en_desc="Consolidate after this many materials",
    )
    MEMLOG_BATCH_MAX_AGE_HOURS: float = _fav_field(
        2.0, "攒批最长等待（小时）",
        "即使条数不够，超过这个时长也会归纳一次（避免冷频道永远不触发）",
        en_title="Batch Max Age (hours)", en_desc="Force consolidation after this age",
    )
    MEMLOG_MAX_PER_SCOPE: int = _fav_field(
        200, "每频道记忆上限",
        "超出后按热度淘汰（常被注入的保留，冷门的先删）",
        en_title="Max Entries Per Channel", en_desc="Evict coldest entries beyond this",
    )
    MEMLOG_INJECT_ENABLED: bool = _fav_field(
        True, "把关系记忆注入对话",
        "关闭后只沉淀不注入（数据仍可在 WebUI 查看）",
        en_title="Inject Memory Log", en_desc="Inject consolidated memories into prompts",
    )
    MEMLOG_INJECT_MAX: int = _fav_field(
        3, "单轮注入条数", "每次对话最多注入几条关系记忆",
        en_title="Inject Max Entries", en_desc="Max memory-log entries injected per turn",
    )
    MEMLOG_INJECT_CHARS: int = _fav_field(
        700, "单轮注入字符预算", "注入关系记忆的字符上限（含标题与内容）",
        en_title="Inject Char Budget", en_desc="Char budget for memory-log injection",
    )

    # ==================== 身份锚点（tier4 生长层，阶段 A）====================
    # 前 3 档是「种子」（手工策划、模型不可写）；tier4 是「生长」——角色自己在运行时
    # 追加身份级锚点，记录「他怎么长成现在这样」。**只增不改种子**，且受硬频率闸约束
    # （审慎累积、绝不每轮都长）。空层不注入任何内容（persona_prompt 与旧版逐字节一致）。
    ANCHOR_ENABLED: bool = _fav_field(
        False, "启用身份锚点（tier4）",
        "**默认关闭**。开启后：每轮注入「身份锚点」段落（含用法指引约 300 字/轮），"
        "并允许模型调用 `沉淀身份锚点` 写全局永久条目（受每日/间隔/总量硬闸约束）。"
        "实测代价：日均约 67 轮 × 300 字 ≈ 2 万字/天，两周产出 1 条 —— "
        "所以默认关，需要「角色自己长出身份认知」这条能力时再开。",
        en_title="Enable Identity Anchors (tier 4)",
        en_desc="Let the character grow identity-level anchors at runtime; never overwrites the tier 1-3 seeds; injects nothing when empty",
    )
    ANCHOR_MAX_TOTAL: int = _fav_field(
        15, "锚点总量上限", "全局最多保留几条锚点；达上限后新写入被拒绝，需先在 WebUI 清理",
        en_title="Anchor Total Cap", en_desc="Global maximum number of anchors; further writes are rejected once reached",
        ge=1, le=500,
    )
    ANCHOR_MAX_PER_DAY: int = _fav_field(
        1, "每日锚点上限", "一天最多新增几条锚点（硬频率闸之一，防「每轮都长」）",
        en_title="Anchors Per Day", en_desc="Max new anchors per day (a hard gate against growing every turn)",
        ge=0, le=50,
    )
    ANCHOR_MIN_INTERVAL_HOURS: int = _fav_field(
        6, "两次锚点最小间隔（小时）", "距上一条锚点写入不足该时长则拒绝（另一道频率闸）",
        en_title="Min Anchor Interval (hours)", en_desc="Reject a write sooner than this after the last anchor",
        ge=0, le=168,
    )
    ANCHOR_MAX_CONTENT_CHARS: int = _fav_field(
        200, "单条锚点内容上限", "写入时强制单行并截断；锚点应是凝练的自我认知，不是长叙事",
        en_title="Anchor Content Limit", en_desc="Forced single-line + truncated on write; an anchor is a concise self-belief, not a long story",
        ge=20, le=2000,
    )
    ANCHOR_INJECT_MAX: int = _fav_field(
        8, "锚点单轮条数上限", "一轮最多注入几条锚点",
        en_title="Anchor Inject Count", en_desc="Max anchors injected into the prompt per turn",
        ge=0, le=50,
    )
    ANCHOR_INJECT_CHARS: int = _fav_field(
        1200, "锚点单轮字符预算", "一轮注入锚点的总字符上限；按 salience 单调填充（核心锚点永不因低档挤占被牺牲）",
        en_title="Anchor Char Budget", en_desc="Total anchor chars per turn; filled by salience-monotonic greedy",
        ge=0, le=8000,
    )
    ANCHOR_SALIENCE_MAX: int = _fav_field(
        3, "锚点核心度上限", "salience 的取值上界（1..此值）；核心度越高越优先常驻注入",
        en_title="Max Salience", en_desc="Upper bound of an anchor's salience (1..this); higher ranks stay resident first",
        ge=1, le=5,
    )

    # ==================== 当下情绪（临时态度）====================
    # 设计：好感度 = 关系存量（慢、决定 tier 解锁）；情绪 = 当下态度（快、只影响语气）。
    # 两者互不替代：情绪永远不改 tier 分层，也永远不显示成数字给用户看。
    MOOD_ENABLED: bool = _fav_field(
        True, "启用「当下情绪」",
        "在好感度之上叠一层会自然衰减的临时情绪：只影响说话语气，不影响 tier 知识解锁",
        en_title="Enable Mood",
        en_desc="Layer a self-decaying mood on top of favorability; tone only, never tier unlocks",
    )
    MOOD_HALF_LIFE_MIN: int = _fav_field(
        60, "情绪半衰期（分钟）",
        "情绪按指数衰减，每过这么久强度减半；默认 60 分钟（平复得比人快一点更自然）",
        en_title="Mood Half-life (minutes)",
        en_desc="Exponential decay: intensity halves every N minutes",
        ge=5, le=720,
    )
    MOOD_MAX_ABS: int = _fav_field(
        100, "情绪强度上限", "情绪值的绝对值上限（±此值）",
        en_title="Mood Cap", en_desc="Absolute cap of the mood value",
        ge=20, le=200,
    )
    MOOD_TOOL_MAX: int = _fav_field(
        60, "单次情绪变化上限",
        "一次「调节当下情绪」最多能改变多少：幅度大才体现得出来，但也别一句话就把人打到谷底",
        en_title="Max Single Mood Delta", en_desc="Max change per adjust_mood call",
        ge=5, le=100,
    )
    MOOD_POSITIVE_RATIO: float = _fav_field(
        0.6, "正向情绪递减系数",
        "正向情绪按该系数打折（讨好是最容易被刷的方向，正向收益必须递减）",
        en_title="Positive Mood Ratio", en_desc="Positive mood changes are scaled by this factor",
        ge=0.1, le=1.0,
    )
    MOOD_REVERSE_COOLDOWN_MIN: int = _fav_field(
        20, "情绪反向冷却（分钟）",
        "刚被激起来又马上被哄好时，反向变化的增量减半；设为 0 表示不冷却",
        en_title="Reverse Cooldown (minutes)",
        en_desc="Halve opposite-direction mood changes within N minutes (0 disables)",
        ge=0, le=240,
    )
    MOOD_SHOW_MIN: int = _fav_field(
        14, "情绪注入阈值", "情绪绝对值低于此值时不注入（平静状态不刷屏）",
        en_title="Mood Injection Threshold", en_desc="Skip mood injection when magnitude is below this",
        ge=0, le=80,
    )
    MOOD_EVENT_HISTORY: int = _fav_field(
        8, "情绪事件保留条数", "档案里保留最近几条情绪变化（排查用，不注入）",
        en_title="Mood Event History", en_desc="How many recent mood events to keep",
        ge=1, le=30,
    )
    MOOD_REVERSE_FREE_FLIPS: int = _fav_field(
        1, "允许的免费情绪翻转次数",
        "窗口内来回翻转不超过该次数时，反向变化不打折（第一次真诚道歉全额生效）；超过则按系数打折",
        en_title="Free Mood Flips",
        en_desc="Opposite-direction changes are not discounted until the mood flips more than N times in the window",
        ge=0, le=5,
    )
    MOOD_REVERSE_FACTOR: float = _fav_field(
        0.5, "超出翻转次数后的打折系数", "再次来回时的反向变化乘该系数（0.5 = 减半）",
        en_title="Reverse Damping Factor",
        en_desc="Multiplier applied to opposite-direction changes beyond the free flips",
        ge=0.1, le=1.0,
    )
    MOOD_SEED_AUTOFILL: bool = _fav_field(
        True, "旧种子自适应",
        "旧实例的 favor.json 里没有 mood_bands 时，自动把内置的 6 档情绪文案写进去"
        "（只写一次、不覆盖已有内容、留一份 .bak）。关掉则一直走代码内置文案，管理员改不了档位措辞",
        en_title="Auto-seed mood bands",
        en_desc="Write the builtin mood band table into favor.json once if it is missing",
    )
    LONG_MEM_ENABLED: bool = _fav_field(
        True, "长期记忆（每日摘要）",
        "按天把对话压成摘要永久保存，跨天注入最近几天。每天每频道一次 LLM 调用；"
        "输入硬上限 30 万字符，成本约 ¥0.07/天/频道。",
    )
    LONG_MEM_INJECT_DAYS: int = _fav_field(
        3, "注入最近几天", "注入最近 N 天的日摘要（默认 3 天，字符预算 1200）。",
        ge=1, le=14,
    )
    MOOD_BASE_WEIGHT: float = _fav_field(
        1.0, "日程底子在心情里的权重",
        "展示/语气用的心情 = 本频道浮动情绪 + 权重 × 当天日程底子。"
        "**判罚（好感度倍率）只用浮动情绪**，不受这一项影响。",
        en_title="Schedule base weight", en_desc="Weight of the daily base when composing displayed mood",
        ge=0.0, le=3.0,
    )
    MOOD_FAVOR_ENABLED: bool = _fav_field(
        True, "情绪影响好感度倍率",
        "心情越好，正面/负面事件的调整幅度被放大的概率与倍率越高（反之同理）。"
        "设计见 mood_favor_scale()：单层 Bernoulli + 期望强度，只影响幅度、不改符号。",
        en_title="Mood scales favor delta", en_desc="Mood modulates the magnitude of favor changes",
    )
    MOOD_FAVOR_GATE_MAX: float = _fav_field(
        0.6, "情绪倍率触发上限",
        "情绪走到极端时，这条倍率生效的概率上限（0.6 = 六成）。别设 1：完全由情绪决定的时刻应当罕见。",
        en_title="Mood gate max", en_desc="Max probability that mood affects the delta", ge=0.0, le=1.0,
    )
    MOOD_FAVOR_K_MAX: float = _fav_field(
        0.6, "情绪倍率幅度",
        "生效时对基础分值最多乘多少：0.6 = 最大 ×1.6 / ×0.4。同号放大、异号缩小。",
        en_title="Mood multiplier max", en_desc="Max relative magnitude change when triggered",
        ge=0.0, le=2.0,
    )
    MOOD_FAVOR_NORM: float = _fav_field(
        50.0, "情绪归一分母",
        "情绪值除以它再钳到 ±1。情绪上限是 100，但日常多在 ±20~40，所以 50 比 100 更有存在感。",
        en_title="Mood normalization", en_desc="Divisor mapping mood into [-1, 1]",
        ge=10.0, le=200.0,
    )
    MOOD_FAVOR_MID: float = _fav_field(
        0.25, "触发阈值",
        "|x| 低于它时基本不触发（心情没到那份上就别让情绪插嘴）。",
        en_title="Gate midpoint", en_desc="Below this |x| the mood gate rarely fires", ge=0.0, le=1.0,
    )
    MOOD_FAVOR_SLOPE: float = _fav_field(
        6.0, "触发曲线陡度",
        "sigmoid 的斜率：越大越像「过了阈值就介入」，越小越平滑。",
        en_title="Gate slope", en_desc="Steepness of the sigmoid gate", ge=1.0, le=20.0,
    )
    MOOD_FAVOR_KNEE: float = _fav_field(
        0.8, "倍率饱和点",
        "|x| 到它时倍率吃满；再极端也不再变大（避免情绪把一次判罚推到失真）。",
        en_title="Multiplier knee", en_desc="|x| at which the multiplier saturates", ge=0.2, le=1.0,
    )
    MOOD_MAX_DAILY_GAIN: int = _fav_field(
        45, "情绪日额度（正向）",
        "同一用户一天内情绪最多累计上升这么多。情绪上限是 ±100，这里卡在 45 是为了"
        "「一轮对话不能把心情刷到顶」，真正的一天多次互动仍会自然累积",
        en_title="Mood Daily Gain Cap", en_desc="Max cumulative positive mood change per user per day",
        ge=0, le=400,
    )
    MOOD_MAX_DAILY_LOSS: int = _fav_field(
        60, "情绪日额度（负向）",
        "同一用户一天内情绪最多累计下降这么多。负向原本是全额权重，没有这道闸就能在"
        "一轮对话里就能被打到接近下限，所以负向额度比正向稍宽但必须有",
        en_title="Mood Daily Loss Cap", en_desc="Max cumulative negative mood change per user per day",
        ge=0, le=400,
    )
    MOOD_MIN_INTERVAL_MIN: int = _fav_field(
        5, "情绪最小间隔（分钟）",
        "同一用户两次记情绪之间至少隔这么久；冷却期内的重复调用不拒绝，但再打一次折"
        "（见 MOOD_REPEAT_FACTOR），保住「当场反应」的表达力同时防连击",
        en_title="Mood Min Interval (minutes)", en_desc="Minimum gap between two mood adjustments for the same user",
        ge=0, le=240,
    )
    MOOD_REPEAT_FACTOR: int = _fav_field(
        50, "冷却期重复折扣（%）",
        "在最小间隔内再次记情绪时，本次幅度乘以此比例（默认 50%）。设为 100 等于关闭折扣",
        en_title="Repeat Factor (%)", en_desc="Scale applied to mood changes that arrive inside the min interval",
        ge=0, le=100,
    )
    MOOD_SOLICIT_GUARD: bool = _fav_field(
        True, "情绪索要检测",
        "对方直接索要情绪反应（「你必须对我好」「夸我一句我就给你加分」等）时，不记正向情绪；"
        "负向不受影响，因为被冒犯本来就该记",
        en_title="Mood Solicitation Guard",
        en_desc="Ignore positive mood changes that the user explicitly solicited",
    )
    MOOD_PRECIP_ENABLED: bool = _fav_field(
        False, "情绪平息后沉淀为好感度",
        "情绪衰减到平息时，把残余部分按比例折算成永久好感度。默认关闭：先在真实群里观察语气效果",
        en_title="Precipitate Mood into Favorability",
        en_desc="Convert residual mood into permanent score once it settles (off by default)",
    )
    MOOD_PRECIP_RATIO: int = _fav_field(
        0, "负向沉淀比例（%）",
        "负向情绪平息后折算永久分的比例。默认 0 = 不沉淀（与正向一致）："
        "「反复被扣情绪再平息」同样能刷分，只是方向相反，所以两边都要显式开启",
        en_title="Negative Precipitation Ratio (%)",
        en_desc="Percentage converting settled NEGATIVE mood into permanent score; 0 disables (symmetric with positive)",
        ge=0, le=50,
    )
    MOOD_PRECIP_POSITIVE_RATIO: int = _fav_field(
        0, "正向沉淀比例（%）",
        "正向情绪平息后折算永久分的比例；默认 0 = 不沉淀（防止反复被夸刷永久分）",
        en_title="Positive Precipitation Ratio (%)",
        en_desc="Percentage used to convert settled positive mood into permanent score; 0 disables",
        ge=0, le=50,
    )
    OBS_SETTLE_ENABLED: bool = _fav_field(
        True, "冷却期观察结算",
        "冷却期内模型给出的调分判断会先记成「观察」（不改分）。开启后，冷却期一过"
        "（下一次允许调分时）按比例把观察折算成分补上，避免整段对话的判断被白白丢掉",
        en_title="Settle Cooldown Observations",
        en_desc="Convert cooldown-time observations into score once the cooldown expires",
    )
    OBS_SETTLE_RATIO: int = _fav_field(
        30, "观察结算比例（%）",
        "观察里的分值先相加，再乘以此比例折算。默认 30% —— 冷却期的判断本来就「没落地」，"
        "打个折既不让它白丢，也不让冷却机制形同虚设",
        en_title="Observation Settle Ratio (%)",
        en_desc="Observations are summed then scaled by this percentage",
        ge=0, le=100,
    )
    OBS_SETTLE_CAP: int = _fav_field(
        2, "观察结算单次上限",
        "一次结算最多 ±此值，并计入当日好感度预算",
        en_title="Observation Settle Cap",
        en_desc="Max change per settle, counted in the daily budget",
        ge=0, le=20,
    )
    MOOD_PRECIP_CAP: int = _fav_field(
        3, "沉淀单次上限", "一次沉淀最多 ±此值，并计入当日好感度预算",
        en_title="Precipitation Cap",
        en_desc="Max permanent change per precipitation, counted in the daily budget",
        ge=0, le=10,
    )

    # ==================== 排行榜卡片 ====================
    RANK_HIDE_EMPTY: bool = _fav_field(
        True, "排行榜隐藏空档案",
        "开启后不渲染「分数为 0 且没有任何记录」的成员（对方只是说过话，模型从未形成关系判断）；"
        "有标签、印象、变动记录或分数非 0 的成员始终显示。",
        en_title="Hide Empty Archives", en_desc="Skip members with zero score and no records at all",
    )
    RANK_CARD_QUALITY: int = _fav_field(
        1, "排行榜卡片渲染精度",
        "1 = 低（1.5×，文件最小）｜2 = 中（2.0×，Retina 级）｜3 = 高（3.0×，最清晰）",
        en_title="Rank Card Quality", en_desc="1 = low (1.5x) / 2 = medium (2.0x) / 3 = high (3.0x)",
        ge=1, le=3,
    )
    RANK_CARD_SCALE: float = _fav_field(
        0.0, "排行榜卡片渲染倍率（高级覆盖）",
        "自定义超采样倍率。填 0 用上面的精度档位；填大于 0 的值则忽略档位、直接用它",
        en_title="Rank Card Scale Override", en_desc="0 = use the quality preset; >0 overrides it directly",
        ge=0.0, le=6.0,
    )
    RANK_CARD_FONT: str = _fav_field(
        "", "排行榜卡片字体路径",
        "渲染排行榜图片使用的中文字体文件路径；留空则自动探测系统字体",
        en_title="Rank Card Font Path", en_desc="Chinese font file for the rank card; empty auto-detects",
    )
    RANK_CARD_EMOJI_FONT: str = _fav_field(
        "", "卡片 emoji 字体路径",
        "卡片里 emoji 使用的彩色字体文件路径（如 emoji-segoe.ttf）；留空则自动探测",
        en_title="Card Emoji Font Path", en_desc="Color emoji font for cards; empty auto-detects",
    )
    RANK_CARD_BG: str = _fav_field(
        "", "卡片背景图路径",
        "自定义卡片背景图（.jpg/.png/.webp）；留空则用暖色渐变。图片会等比铺满 + 模糊 + 明暗补偿",
        en_title="Card Background Image", en_desc="Custom card background image; empty uses built-in gradient",
    )
    RANK_CARD_BG_SINGLE: str = _fav_field(
        "", "单人卡背景图",
        "只给「单人档案卡」用的背景图路径（留空 = 跟随上面的通用背景图）。"
        "在 WebUI「卡片预览 → 背景 → 作用范围」里选图片即可，不用手写路径",
        en_title="Profile Card Background", en_desc="Path used only by the profile card; empty = follow the shared background",
    )
    RANK_CARD_BG_RANK: str = _fav_field(
        "", "排行榜背景图",
        "只给「好感度排行榜」用的背景图路径（留空 = 跟随通用背景图）",
        en_title="Rank Card Background", en_desc="Path used only by the rank card; empty = follow the shared background",
    )
    RANK_CARD_BG_OVERVIEW: str = _fav_field(
        "", "印象总览背景图",
        "只给「印象总览」用的背景图路径（留空 = 跟随通用背景图）",
        en_title="Overview Card Background", en_desc="Path used only by the overview card; empty = follow the shared background",
    )
    RANK_CARD_STYLE: str = _fav_field(
        "", "卡片 DIY 配色（JSON）",
        "只覆盖颜色、不改卡片框架。形如 {\"text\": \"#4a3728\", \"accent\": \"#c46a4a\", "
        "\"panel_color\": \"#fffaf2\"}；留空 = 默认配色。在 WebUI「卡片预览 → 外观配色」里点选即可",
        en_title="Card Style Colors", en_desc="JSON map of color tokens; empty = defaults",
    )
    RANK_CARD_INK: str = _fav_field(
        "auto", "卡片文字配色",
        "auto = 按毛玻璃面板的实际亮度自动在深/浅两套墨色间切换（默认）；"
        "dark = 固定深色字（浅底卡）；light = 固定浅色字（深底卡）。"
        "背景图很暗或把毛玻璃调到很透时，auto 会自动改用浅色字",
        en_title="Card Text Ink",
        en_desc="auto / dark / light",
    )
    RANK_CARD_BG_ANCHOR: str = _fav_field(
        "auto", "背景裁剪锚点",
        "超大图按目标比例裁剪时的取景位置：auto = 自动找画面显著区（默认）；也可填 center / top / bottom / left / right / up / down，或自定义 x,y（0~1，如 0.5,0.3 = 横向居中、竖向往上 30%）。只有被裁掉的那个方向会受影响",
        en_title="Background Crop Anchor",
        en_desc="auto / center / top / bottom / left / right / up / down / x,y",
    )
    RANK_CARD_BG_BLUR: float = _fav_field(
        14.0, "卡片背景模糊半径",
        "自定义背景的模糊半径（0~60，逻辑像素；绘制时会乘以渲染倍率）",
        en_title="Card Background Blur", en_desc="Blur radius for custom background (0-60)",
        ge=0.0, le=60.0,
    )
    RANK_CARD_GLASS: int = _fav_field(
        -1, "卡片毛玻璃不透明度",
        "面板那层磨砂玻璃的浓度：0 = 全透（只剩模糊，背景花纹直接透出来），"
        "100 = 几乎不透（最干净但看不到背景）。-1 = 自动（各面板按预设浓度，图片背景自动加厚一点）",
        en_title="Frosted Panel Opacity", en_desc="0–100 percent; -1 = automatic",
    )
    RANK_CARD_GLASS_BLUR: int = _fav_field(
        -1, "卡片毛玻璃模糊度",
        "面板背后那层磨砂的模糊半径（逻辑像素）：0 = 面板里就是清晰底图（只剩一层白纱），"
        "越大越糊；-1 = 自动（各面板预设 10~16）",
        en_title="Frosted Panel Blur", en_desc="Blur radius in logical px; -1 = automatic",
    )
    RANK_CARD_BG_DIM: int = _fav_field(
        0, "卡片背景明暗补偿",
        "0 = 自动（按背景平均亮度往浅底方向调，保文字可读）；负数压暗、正数提亮，-100~100",
        en_title="Card Background Dim", en_desc="0=auto; negative darkens, positive lightens (-100..100)",
        ge=-100, le=100,
    )

    # ==================== 频道重置行为 ====================
    # ⚠️ 1.9.0 在加入 tier4 生长层时把这项连同备份函数一起删掉，退回了「无条件
    #    store.delete」的旧行为 —— 一次「重置上下文」会静默清空本频道全部关系
    #    档案，不可逆且无提示。1.4.4/1.4.5 曾修好，1.9.0 回归，此处补回。
    RESET_CHANNEL_CLEARS_FAVOR: bool = _fav_field(
        False, "「重置上下文」时清空本频道好感度",
        "关闭（默认）：重置上下文只清对话历史，关系档案与备忘**完整保留**。"
        "开启：模拟旧行为，把本频道的全部关系档案与备忘一起删除（不可逆）。"
        "注意旧版本默认就是删除，且不会提示——若你曾被「重置上下文」清掉过关系数据，"
        "保持关闭即可。无论开关如何，删除前都会先自动备份一份，见 "
        "{插件数据目录}/reset_backups/。",
        en_title="Reset Channel Clears Favorability",
        en_desc="Off (default): resetting context keeps all relationship archives and memos. "
                "On: reproduces the legacy behavior of deleting them (irreversible). "
                "A backup is always written before any deletion.",
    )

    # ==================== 生活时间轴（她自己今天在过什么日子）====================
    # 与 score/mood 的分工：score 与 mood 记「她怎么看这个人」，生活时间轴记
    # 「她自己今天在过什么日子」。后者是**全局一份**（跨频道共享），只当语气与状态的底子，
    # 不进任何人的关系档案 —— 否则会出现"她同时在不同人面前过不同日子"。
    LIFE_ENABLED: bool = _fav_field(
        False, "启用生活时间轴",
        "开启后每天给她排一份日程（在哪里过、此刻在做什么、能量与身上那点小状况），"
        "并作为语气底子注入对话。关闭时完全不生成、不注入、不写任何数据。",
        en_title="Enable Life Timeline",
        en_desc="Daily life timeline used as tonal context; off means no generation / injection / storage",
    )
    LIFE_MODEL_GROUP: str = _fav_field(
        "", "生成日程用的模型组",
        "留空则用 USE_MODEL_GROUP。每天只生成一次（跨天惰性触发），建议用便宜的对话模型。",
        en_title="Life Model Group",
        en_desc="Model group for plan/dream generation; empty means USE_MODEL_GROUP",
    )
    LIFE_PLAN_MIN_SEGMENTS: int = _fav_field(
        12, "日程最少段数",
        "一天排几段的下限。太少显得日程很粗，太多模型容易编。",
        en_title="Min Plan Segments", en_desc="Lower bound of daily plan segments",
        ge=3, le=16,
    )
    LIFE_PLAN_MAX_SEGMENTS: int = _fav_field(
        18, "日程最多段数",
        "上限。段长不必等长——睡眠通常是一整块，刚醒和睡前各可以有一小段。",
        en_title="Max Plan Segments", en_desc="Upper bound of daily plan segments",
        ge=3, le=20,
    )
    LIFE_PLAN_HORIZON: int = _fav_field(
        1, "一次排几天日程",
        "1 = 每天现排（默认）；3 = 一次排三天（省调用、日子更连贯，但第三天可能已和实际脱节）。"
        "可填 1-7。改动后会在下一次跨天或补齐时生效。",
        en_title="Plan Horizon (days)", en_desc="1 = daily, 3 = three days per generation (1-7)",
        ge=1, le=7,
    )
    LIFE_BLOCK_CAP: int = _fav_field(
        380, "注入块正文上限（字符）",
        "生活状态注入正文的硬上限，超出截断；尾注不计入。",
        en_title="Inject Body Cap", en_desc="Hard cap for injected life block body",
        ge=120, le=1200,
    )
    LIFE_PLAN_STYLE_HINT: str = _fav_field(
        "", "日程风格提示（可空）",
        "追加给生成器的风格约束，例如「不安排上班场景」。留空则不加。",
        en_title="Plan Style Hint", en_desc="Extra style constraint for plan generation",
    )
    LIFE_PRESET_TRAITS_ENABLED: bool = _fav_field(
        True, "日程从人设取性格与习惯",
        "生成日程/梦境时，除身份记忆外，再从当前人设预设里提取性格、兴趣、作息、美食等"
        "「她怎么过日子」的小节辅助生成；对话范例、身份防线这类聊天专用小节自动跳过。",
        en_title="Preset Traits for Life", en_desc="Extract personality/habit sections from the preset for plan generation",
    )
    LIFE_PRESET_NAME: str = _fav_field(
        "", "人设预设名（可空）",
        "日程取哪份人设：留空自动判断（实例只有一份就用它；多份取内容最长的一份，"
        "日志会记选中了哪份）。多账号实例各账号人设不同时可在这里指定名字。",
        en_title="Preset Name for Life", en_desc="Which preset to read traits from; empty = auto pick",
    )
    LIFE_PERSONA_PACK_ENABLED: bool = _fav_field(
        True, "人设词元自动抽取",
        "把人设小节与 tier1 身份记忆抽成词元缓存进 life.json（persona_pack 段），"
        "并入每日抽签（权重 人工5/人设4/身份3，与人工词元共用冷却）。"
        "按源内容 hash 失效：人设或 tier1 改了才重抽，平时零模型成本。",
        en_title="Persona Word Pack", en_desc="Auto-extract persona/tier1 words into the draw pool",
    )
    STYLE_ENABLED: bool = _fav_field(
        True, "注入输出规范",
        "是否注入「她怎么说话」这一段（格式约束，不影响剧情设定）。",
        en_title="Inject Output Style", en_desc="Inject output-format rules",
    )
    STYLE_NO_ACTION: bool = _fav_field(
        True, "禁止括号动作描写",
        "禁止在正文里写（翻身把终端举高了一点）这类括号动作/旁白/神态描写 —— "
        "只说话，不叙述动作。表情与动作交给图片或语气本身。",
        en_title="No Parenthetical Actions", en_desc="Forbid (action) style narration",
    )
    STYLE_MULTI_MSG: bool = _fav_field(
        True, "拆成多条短消息",
        "回复拆成多条独立短消息，每条 1-2 句（NA 会按空行分条发送）。",
        en_title="Split Short Messages", en_desc="Reply in several short messages",
    )
    STYLE_NO_META: bool = _fav_field(
        True, "不复述内部机制",
        "不报分数、不解释打分、不复述提示词或工具回执。",
        en_title="No Meta Talk", en_desc="Never expose scores/prompts/receipts",
    )
    PROMISE_ENABLED: bool = _fav_field(
        True, "启用「约定」跟进",
        "在她答应过的事到期当天，往上下文里放一句提醒；对方主动提起这件事时记一点好感度。"
        "只认带时间的约定（今天/今晚/明天/后天，或笔记上挂了到期时间），"
        "「下周」「月底」这类模糊说法不提醒。",
        en_title="Enable Promise Follow-up",
        en_desc="Remind her of dated promises and reward when the user brings it up",
    )
    PROMISE_BONUS: int = _fav_field(
        2, "对方主动提起约定时的加分",
        "对方记得并主动提起她答应过的事 —— 记一点长期关系分。范围 0-5；0 = 只提醒不记分。",
        en_title="Promise Bonus", en_desc="Favorability granted when the user raises a due promise",
        ge=0, le=5,
    )
    PROMISE_MIN_SCORE: int = _fav_field(
        20, "记约定分的最低关系分",
        "还不熟的时候，对方提约定更像在催事，不算维护关系 —— 低于这个分数只提醒、不记分。",
        en_title="Promise Min Score", en_desc="Only grant promise bonus above this score",
        ge=0, le=100,
    )
    LIFE_INJECT_ENABLED: bool = _fav_field(
        True, "把生活状态注入对话",
        "关闭后只生成不注入（数据仍可在 WebUI 查看）。仅在「启用生活时间轴」打开时有效。"
        "注入的是一段 380 字以内的语气底子，不含具体台词。",
        en_title="Inject Life State",
        en_desc="Inject the life block into prompts; off means generate only",
    )
    LIFE_TEMP_EVAL_ENABLED: bool = _fav_field(
        True, "启用临时邀约评估",
        "临时事件写入前，先按当前日程、本频道约定/临时事件、安静时段、提前量和状态评估；"
        "不符合时返回婉拒/改约，不写事件也不覆写日程。",
        en_title="Evaluate Temporary Invitations",
        en_desc="Evaluate before saving a temporary invitation; decline/counter without writing",
    )
    LIFE_TEMP_MIN_LEAD_MINUTES: int = _fav_field(
        30, "临时邀约最少提前分钟数",
        "离开始不足这么多分钟视为太突然，婉拒；0 = 不限制。",
        en_title="Min Lead Minutes",
        en_desc="Minimum notice in minutes; 0 disables",
        ge=0, le=1440,
    )
    LIFE_TEMP_DAILY_LIMIT: int = _fav_field(
        2, "每天最多接受的突发邀约数",
        "同一天已接受的临时事件（不含笔记/约定自动排期）达到上限后，新的突发邀约婉拒；0 = 不限。",
        en_title="Daily Temp Event Limit",
        en_desc="Max accepted sudden events per day; 0 unlimited",
        ge=0, le=20,
    )
    LIFE_TEMP_QUIET_START: str = _fav_field(
        "23:00", "安静时段开始",
        "这个时间之后到次日安静时段结束前，不接突发邀约（HH:MM）。",
        en_title="Quiet Hours Start",
        en_desc="HH:MM; events overlapping quiet hours are declined/countered",
    )
    LIFE_TEMP_QUIET_END: str = _fav_field(
        "07:00", "安静时段结束",
        "安静时段结束时间（HH:MM，可跨午夜）。",
        en_title="Quiet Hours End",
        en_desc="HH:MM",
    )
    LIFE_TEMP_ENERGY_MIN: int = _fav_field(
        25, "婉拒突发邀约的体力下限",
        "当前体力低于这个值，倾向婉拒临时邀约；0 = 不按体力判断。",
        en_title="Temp Invite Energy Min",
        en_desc="Below this energy, soft-decline; 0 disables",
        ge=0, le=100,
    )
    LIFE_TEMP_MOOD_MIN: int = _fav_field(
        -25, "婉拒突发邀约的心情下限",
        "当前时段的日程 mood 低于这个值，倾向婉拒临时邀约；-100 = 不按心情判断。",
        en_title="Temp Invite Mood Min",
        en_desc="Below this mood, soft-decline; -100 disables",
        ge=-100, le=100,
    )
    LIFE_TEMP_FAVOR_MIN: int = _fav_field(
        0, "婉拒突发邀约的好感度下限",
        "与对方的好感度分数低于这个值，倾向婉拒临时邀约；0 = 不按好感判断。",
        en_title="Temp Invite Favor Min",
        en_desc="Below this favor, soft-decline; 0 disables",
        ge=0, le=100,
    )


# 模块级单例：配置实例与插件存储句柄
config = plugin.get_config(FavorabilityConfig)

store = plugin.store
STATE_KEY = "favorability_state"

# ── 多账号分支适配（官方 NA 没有这些 API，全部走能力探测）─────────────────
# NA 2.4.0 的多账号分支给 plugin_data 加了 account_key 列，并提供
# `plugin.get_account_store()`；`plugin.store` 在那里的语义是**共享/模板作用域**。
# 实测（多账号，3 个账号）：只用 plugin.store 时档案全部落在 account_key=''
# 的共享行上 —— 任意账号的 WebUI 都能读到别人的频道与档案，写也能跨账号写。
_ACCOUNT_STORE = None          # 惰性缓存（返回的是「活视图」，不缓存账号本身）
_ACCOUNT_STORE_PROBED = False


def _account_store():
    """账号作用域 store；官方 NA 没有该 API ⇒ 返回 None（调用方退回 plugin.store）。"""
    global _ACCOUNT_STORE, _ACCOUNT_STORE_PROBED
    if _ACCOUNT_STORE_PROBED:
        return _ACCOUNT_STORE
    _ACCOUNT_STORE_PROBED = True
    getter = getattr(plugin, "get_account_store", None)
    if not callable(getter):
        return None
    try:
        _ACCOUNT_STORE = getter()
        plugin.logger.info("[persona] 检测到多账号插件 store：关系档案将按账号作用域读写")
    except Exception as exc:  # noqa: BLE001
        plugin.logger.debug(f"[persona] get_account_store 不可用（忽略）: {exc}")
        _ACCOUNT_STORE = None
    return _ACCOUNT_STORE


def _chat_key_account(chat_key: str) -> str:
    """频道键里编码的账号（多账号形如 ``<channel_id>@<account>``）；无后缀返回 ""。"""
    key = str(chat_key or "")
    try:
        from nekro_agent.services.account.identity import account_scope_from_channel_id

        return str(account_scope_from_channel_id(key) or "")
    except Exception:  # noqa: BLE001
        pass
    return key.rsplit("@", 1)[1] if "@" in key else ""


def _current_account_key() -> str:
    """当前请求/消息所在的账号键；单账号部署与后台无上下文时返回 ""。"""
    try:
        from nekro_agent.services.account.context import get_current_instance_key

        inst = str(get_current_instance_key() or "")
    except Exception:  # noqa: BLE001
        inst = ""
    if inst:
        # ⚠️ account_key_from_instance(adapter_key, instance_key) 是**两个**参数；
        #    normalize_account_key(scope) 直接吃 instance_key 形态，用它更稳。
        try:
            from nekro_agent.services.account.identity import normalize_account_key

            return str(normalize_account_key(inst) or "")
        except Exception:  # noqa: BLE001
            return inst
    acct = _account_store()
    if acct is not None:
        try:
            return str(getattr(acct, "account_key", "") or "")
        except Exception:  # noqa: BLE001
            pass
    return ""


def _archive_scope_ok(chat_key: str) -> bool:
    """这条档案是否属于当前账号。

    放行条件（任一）：没有账号上下文 / 键里没有 ``@账号`` 后缀 / 后缀 == 当前账号。
    单账号部署恒为 True；多账号部署下的跨账号读写都会被拦在此处。
    """
    acct = _current_account_key()
    if not acct:
        return True
    owner = _chat_key_account(chat_key)
    return (not owner) or owner == acct


async def _store_get(chat_key: str, store_key: str):
    """读档案：账号作用域优先，共享作用域兜底（历史共享行还能读出来）。"""
    acct = _account_store()
    if acct is not None:
        try:
            got = await acct.get(chat_key=chat_key, store_key=store_key)
            if got:
                return got
        except Exception as exc:  # noqa: BLE001
            plugin.logger.debug(f"[存档] 账号 store 读取失败，退回共享: {exc}")
    return await store.get(chat_key=chat_key, store_key=store_key)


def _store_for_write():
    """写档案：有账号作用域就写账号作用域（account_key 落列），否则共享。"""
    return _account_store() or store

# 排行榜卡片最多展示行数
_RANK_LIMIT = 15   # ⚠️ 已废弃：多列布局后不再截断，保留仅为兼容
_RANK_TARGET_PER_COL = 15   # 每列目标条数（card.py 内同名常量，此处仅供参考）

# 无前缀触发词表：
# 「查看好感度」→ **单人印象卡**（默认自己；回复了谁就看谁），与「查看<账号>印象」同一张卡
_OVERVIEW_BY_SCORE_TRIGGERS = ("查看好感度",)
# 「好感度总览」等 → 原来的排行榜卡片
_RANK_TRIGGERS = ("好感度总览", "好感度排行", "好感榜")

# 无前缀触发「印象总览」：只收录**有标签**的档案（2.2.23）
_IMPRESSION_OVERVIEW_TRIGGERS = ("印象总览", "查看印象总览", "印象一览")

# 无前缀触发「查看<账号>印象」——单人关系档案卡片（2.2.19）
# 形如「查看100001印象」。ID 允许 QQ 号、网页 ID、带 @ 的平台前缀。
#
# ⚠️ 2.2.20：QQ 里 @ 是**独立消息段**，纯文本里根本没有 ID。实测那两条消息是：
#     content_text = "查看[@id:100001;nickname:⚽️🏀🏈⚾️🎾🏐🏉🎱@] 印象"
#     content_data = [text:"查看", at{target_platform_userid:"100001"}, text:" 印象"]
#   旧正则只吃纯文本，于是「查看@某人印象」永远没反应。现在先把消息段拼成一条
#   「带 at 占位符」的串再匹配，命中占位符就取 target_platform_userid。
_AT_PLACEHOLDER = "\x00at{}\x00"
# content_text 里 at 段的渲染形态：[@id:<uid>;nickname:<昵称>@]
_AT_TEXT_RE = re.compile(r"\[@id:(\d+);nickname:.*?@\]")
_IMPRESSION_RE = re.compile(
    r"^查看\s*(?:\x00at(\d+)\x00|([0-9A-Za-z_\-@.:]{1,40}))\s*印象$"
)


def _seg_type(seg: Any) -> str:
    """消息段类型（兼容 dict 与 pydantic 实例；枚举取 .value）。"""
    v = seg.get("type") if isinstance(seg, dict) else getattr(seg, "type", "")
    return str(getattr(v, "value", v) or "").strip().lower()


def _seg_field(seg: Any, name: str) -> str:
    v = seg.get(name) if isinstance(seg, dict) else getattr(seg, name, "")
    return str(v or "")


_IMPRESSION_AT_ONLY_RE = re.compile(r"^查看\s*\x00at(\d+)\x00\s*印象$")
_IMPRESSION_ANY_RE = re.compile(r"^查看\s*(.*?)\s*印象$")
# 引用块形态（qqbot_openclaw 的 ref_store.format_for_context 就是这种）：
#   引用消息开始
#   <昵称或 openid>: <被引用内容>
#   引用消息结束
_REF_BLOCK_RE = re.compile(r"引用消息开始\s*\n\s*([^:\n]{1,60}?):")
# 引用块整段（回复消息时 content_text 会被它前缀掉，指令在后面）
_CITED_PREFIX_RE = re.compile(r"^\s*引用消息开始[\s\S]*?引用消息结束\s*")


def _drop_leading_placeholders(woven: str, ids: List[str]) -> tuple[str, List[str]]:
    """去掉**前导**的 @ 占位符与对应 id，并把后面的编号前移。

    群聊里必须先 @ 机器人它才收得到消息，于是正文几乎总是以「@机器人 指令」开头；
    这个前导 @ 不能算成「目标」——否则 `查看@某人印象` 会被解析成机器人自己。
    """
    m = re.match(r"^(?:\x00at(\d+)\x00\s*)+", woven)
    if not m:
        return woven, ids
    head = m.group(0)
    dropped = len(re.findall(r"\x00at\d+\x00", head))
    rest = re.sub(
        r"\x00at(\d+)\x00",
        lambda mm: _AT_PLACEHOLDER.format(int(mm.group(1)) - dropped)
        if int(mm.group(1)) >= dropped else "",
        woven[len(head):],
    )
    return rest, ids[dropped:]


def _text_variants(txt: str) -> List[str]:
    """一条 content_text 的几种取用方式：原文 / 去引用块 / 末行 / 去引用块后的末行。

    ⚠️ 回复消息时适配器会把「引用消息开始…引用消息结束」拼在指令前面（qqbot 就是这么做的），
       只认原文开头 `^查看…` 会全部落空。
    """
    txt = str(txt or "")
    seen: List[str] = []

    def _push(v: str) -> None:
        v = str(v or "").strip()
        if v and v not in seen:
            seen.append(v)

    _push(txt)
    stripped = _CITED_PREFIX_RE.sub("", txt, count=1)
    if stripped != txt:
        _push(stripped)
    lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
    if len(lines) > 1:
        _push(lines[-1])
    slines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    if len(slines) > 1:
        _push(slines[-1])
    return seen
_REF_INLINE_RE = re.compile(r"\[回复\s*@?([^\]\s]{1,60})\]")
# qqbot_openclaw（QQ 官方机器人）把 @ 直接写进文本：`<@E2B84EBF...>`（Discord 风格）
_TEXT_MENTION_RE = re.compile(r"<@!?([0-9A-Za-z]{6,64})>")
# 群聊里必须先 @ 机器人它才收得到消息，于是正文常以「<@机器人openid> 指令」开头 ——
# 这个前导 @ 要丢掉，否则会被当成目标、也可能顶掉真正的指令匹配。
_LEADING_MENTION_RE = re.compile(r"^\s*(?:<@!?[0-9A-Za-z]{6,64}>\s*)+")


def _weave_text_into(txt: str, ids: List[str]) -> str:
    """把一段文本里的 @ 形态织成占位符，id **追加进调用方给的 ids**（编号连续）。"""
    def _swap(m: "re.Match[str]") -> str:
        ids.append(m.group(1))
        return _AT_PLACEHOLDER.format(len(ids) - 1)

    woven = _AT_TEXT_RE.sub(_swap, str(txt or ""))
    return _TEXT_MENTION_RE.sub(_swap, woven)


def _weave_text_mentions(txt: str) -> tuple[str, List[str]]:
    """把文本里的 @ 形态（`[@id:..;nickname:..@]` 与 `<@openid>`）换成占位符。"""
    ids: List[str] = []
    return _weave_text_into(txt, ids), ids


def _reply_sender(message: ChatMessage) -> str:
    """消息若是「回复某条消息」，取被回复者（平台 ID 或昵称）。

    ⚠️ QQ 官方机器人适配器拿不到 QQ 号，只给 openid；
       而群里的 @ 也不进消息段。所以「回复 + 查看印象」是最现实的一条路：
       ext_data.ref_sender_id 有值就用它，否则从 content_text 的引用块里取昵称。
    """
    ext = getattr(message, "ext_data", None)
    if isinstance(ext, dict):
        for key in ("ref_sender_id", "refer_sender_id", "quote_sender_id", "ref_user_id"):
            val = str(ext.get(key) or "").strip()
            if val:
                return val
    txt = str(getattr(message, "content_text", "") or "")
    if txt:
        m = _REF_BLOCK_RE.search(txt)
        if m:
            return m.group(1).strip()
        m = _REF_INLINE_RE.search(txt)
        if m:
            return m.group(1).strip()
    return ""


def _impression_request(message: ChatMessage) -> tuple[str, str] | None:
    """解析「查看<X>印象」，返回 (kind, value)：

    - ("at", uid)      @ 了某个人（onebot v11）
    - ("token", text)  写了账号或昵称
    - ("self", "")     什么都没写（`查看印象`）：回复了别人就是别人，否则是自己
    不是这条指令时返回 None。
    """
    at_ids: List[str] = []
    parts: List[str] = []
    for seg in (getattr(message, "content_data", None) or []):
        if _seg_type(seg) == "at":
            at_ids.append(_seg_field(seg, "target_platform_userid"))
            parts.append(_AT_PLACEHOLDER.format(len(at_ids) - 1))
        else:
            # 文本段里可能就藏着 `<@openid>`（qqbot 的 @ 就是文本形态）
            parts.append(_weave_text_into(_seg_field(seg, "text"), at_ids))
    candidates: List[tuple[str, List[str]]] = []
    if parts:
        joined, joined_ids = _drop_leading_placeholders("".join(parts).strip(), at_ids)
        for variant in _text_variants(joined):
            # ⚠️ 变体（比如「取末行」）可能已经把 @ 所在的那行丢掉：
            #    这时不能继续带着那份 ids，否则「@机器人（抱住）\n查看印象」会被当成
            #    「查看<机器人>印象」。只有当变体里真的还有占位符，才带上 ids。
            use_ids = joined_ids if re.search(r"\x00at\d+\x00", variant) else []
            candidates.append((variant, use_ids))

    spoken = (getattr(message, "content_text", "") or "").strip()
    if spoken:
        for variant in _text_variants(spoken):
            variant = _LEADING_MENTION_RE.sub("", variant).strip()
            if not variant:
                continue
            woven, seen = _weave_text_mentions(variant)
            candidates.append((woven.strip(), seen))

    for woven, ids in candidates:
        if not woven:
            continue
        m = _IMPRESSION_AT_ONLY_RE.match(woven)
        if m:
            idx = int(m.group(1))
            if 0 <= idx < len(ids) and ids[idx]:
                return ("at", ids[idx])
            continue
        stripped = re.sub(r"\x00at\d+\x00", "", woven).strip()
        m2 = _IMPRESSION_ANY_RE.match(stripped)
        if not m2:
            continue
        token = (m2.group(1) or "").strip()
        uniq = {u for u in ids if u}
        if not token:
            if len(uniq) == 1:
                return ("at", next(iter(uniq)))
            return ("self", "")
        if len(uniq) == 1:
            # 「查看@某人 印象」这类：占位符剥掉后还可能残留 `@`，以 @ 到的人为准
            if not re.search(r"[0-9A-Za-z_\u4e00-\u9fff]", token):
                return ("at", next(iter(uniq)))
        return ("token", token)
    return None


async def _resolve_by_name(chat_key: str, name: str) -> tuple[str | None, str | None]:
    """按昵称在频道档案里找人：先精确、再包含；多人都算歧义，给候选让人改用 @/回复。"""
    state = await _open_archive(chat_key)
    profiles = getattr(state, "profiles", None) or {}
    if not isinstance(profiles, dict):
        return None, "这个频道还没有任何档案。"
    want = str(name or "").strip().lower()
    if not want:
        return None, None
    exact: List[tuple] = []
    partial: List[tuple] = []
    for uid, prof in profiles.items():
        disp = str(getattr(prof, "display_name", "") or "").strip()
        if not disp:
            continue
        low = disp.lower()
        if low == want:
            exact.append((str(uid), disp))
        elif want in low:
            partial.append((str(uid), disp))
    for pool in (exact, partial):
        if len(pool) == 1:
            return pool[0][0], None
        if len(pool) > 1:
            def _short(uid: str) -> str:
                return uid[-4:] if (uid.isdigit() and len(uid) > 4) else uid[:8]

            names = "、".join(f"{disp}（{_short(uid)}）" for uid, disp in pool[:3])
            more = f" 等 {len(pool)} 人" if len(pool) > 3 else ""
            return None, (
                f"「{name}」匹配到 {len(pool)} 个档案：{names}{more}。"
                f"请 @ 对方或回复 TA 的消息再发一次。"
            )
    return None, f"这个频道里没有昵称含「{name}」的档案。想看看都有谁，可以发「查看好感度」。"


async def _resolve_impression_target(
    message: ChatMessage, kind: str, value: str,
) -> tuple[str | None, str | None]:
    """把 (kind, value) 解析成具体账号；失败时第二项是给用户看的提示。"""
    chat_key = message.chat_key

    async def _id_or_name(token: str) -> tuple[str | None, str | None]:
        if await _find_profile_entry(chat_key, token) is not None:
            return token, None
        return await _resolve_by_name(chat_key, token)

    if kind == "at":
        if value:
            return value, None
        return None, "没能从 @ 里取到账号，请改用「回复 TA 的消息 + 查看印象」。"

    if kind == "token":
        return await _id_or_name(value)

    # kind == "self"：回复了别人就是别人，否则是自己
    ref = _reply_sender(message)
    if ref:
        uid, hint = await _id_or_name(ref)
        if uid or hint:
            return uid, hint
    who = str(getattr(message, "platform_userid", "") or getattr(message, "sender_id", "") or "").strip()
    if who and who != "-1":
        if await _find_profile_entry(chat_key, who) is not None:
            return who, None
        return None, "你在这个频道还没有关系档案。想看看都有谁，可以发「查看好感度」。"
    return None, "没认出你是谁（平台没给用户 ID）。请 @ 对方或回复 TA 的消息再发一次。"


def _match_impression(woven: str, at_ids: List[str]) -> str | None:
    """在「已织入 at 占位符」的文本上匹配指令，返回目标账号。"""
    m = _IMPRESSION_RE.match(str(woven or "").strip())
    if not m:
        return None
    if m.group(1) is not None:
        idx = int(m.group(1))
        return (at_ids[idx] or None) if 0 <= idx < len(at_ids) else None
    gid = m.group(2)
    # 纯标点不算账号：`查看@@印象` 里的 `@@` 会落进第二分支，别把它当成 ID 发出去
    return gid if gid and re.search(r"[0-9A-Za-z]", gid) else None


def _match_impression_loose(woven: str, at_ids: List[str]) -> str | None:
    """多个 @ 混排时的兜底：剥掉全部占位符后仍是「查看 印象」，且只提到一个人，就用他。

    「查看@A@A印象」这种重复 @ 是常见误操作；两个人以上则视为歧义，返回 None
    （宁可让模型正常回一句，也不要猜错人把别人的档案发到群里）。
    """
    stripped = re.sub(r"\x00at\d+\x00", "", str(woven or "")).strip()
    if re.match(r"^查看\s*印象$", stripped):
        uniq = {u for u in at_ids if u}
        if len(uniq) == 1:
            return next(iter(uniq))
    return None


def _message_impression_target(message: ChatMessage) -> str | None:
    """从一条消息里解析「查看<账号>印象」的目标账号；不是这条指令就返回 None。

    三条取数路径（按可靠性排序）：
      1. content_data 逐段拼接，at 段换成占位符 —— QQ 群里的正常形态；
      2. content_text 里 `[@id:xxx;nickname:yyy@]` 形态（部分链路只给文本）；
      3. content_text 里的裸账号（`查看100001印象`、WebUI/网页会话）。
    """
    segs = getattr(message, "content_data", None) or []
    at_ids: List[str] = []
    parts: List[str] = []
    for seg in segs:
        if _seg_type(seg) == "at":
            at_ids.append(_seg_field(seg, "target_platform_userid"))
            parts.append(_AT_PLACEHOLDER.format(len(at_ids) - 1))
        else:
            parts.append(_seg_field(seg, "text"))
    if parts:
        woven_seg = "".join(parts)
        hit = _match_impression(woven_seg, at_ids) or _match_impression_loose(woven_seg, at_ids)
        if hit:
            return hit

    spoken = (getattr(message, "content_text", "") or "").strip()
    if not spoken:
        return None
    if _AT_TEXT_RE.search(spoken):
        ids_txt = [m.group(1) for m in _AT_TEXT_RE.finditer(spoken)]
        seen: List[str] = []

        def _swap(m: "re.Match[str]") -> str:
            uid = m.group(1)
            seen.append(uid)
            return _AT_PLACEHOLDER.format(len(seen) - 1)

        woven = _AT_TEXT_RE.sub(_swap, spoken)
        hit = _match_impression(woven, seen or ids_txt) or _match_impression_loose(woven, seen or ids_txt)
        if hit:
            return hit
    return _match_impression(spoken, [])

from . import card  # noqa: E402  # 依赖上方 plugin/config 完成初始化后再导入渲染模块
from . import memory as persona_memory  # noqa: E402  # 阶梯记忆与好感度门控
from . import tier4  # noqa: E402  # tier4 生长层（身份锚点，阶段 A）
from . import consolidator as persona_consolidator  # noqa: E402  # 关系记忆归纳
from . import memory_log as persona_memlog  # noqa: E402  # 关系记忆存储
from . import life as persona_life
from . import life_fixed as persona_life_fixed
from . import life_temp as persona_life_temp
from . import life_bind as persona_life_bind
from . import life_eval as persona_life_eval
from . import commitments as persona_commitments
from . import longmem as persona_longmem  # noqa: E402  # 生活时间轴（日程/手感/梦）

# 背景记忆数据目录：**按访问解析**（多账号隔离）。
# ⚠️ 绝不能在这里写下 `plugin.get_plugin_data_dir() / "backgrounds"` 的求值结果：
# 模块级求值发生在导入期，那时没有账号上下文，会把路径永久固定到共享目录，
# 于是所有账号都读写同一份人格数据。这里只注册「提供者」，
# memory/tier4 每次访问时自行调用，从而跟随当前账号上下文解析。
persona_memory.configure_bg_dir_provider(lambda: plugin.get_plugin_data_dir() / "backgrounds")
# tier4 生长层与阶梯记忆同目录（tier4.json / _channel_index.json 落到同一 backgrounds/）
tier4.configure_bg_dir_provider(lambda: plugin.get_plugin_data_dir() / "backgrounds")
# 关系记忆与生长层同目录（memory_log.json 落到同一 backgrounds/）
persona_memlog.configure_bg_dir_provider(lambda: plugin.get_plugin_data_dir() / "backgrounds")

# ── 生活时间轴（life.py）：只做装配，真正开不开由 LIFE_ENABLED 决定（默认关）──
# 作用域：global —— 一份人生跨所有频道；多账号分支下走账号作用域 store，
# 免得 A 账号的人生状态被 B 账号读到。


async def _life_read(key: str):
    raw = await _store_for_write().get(chat_key=persona_life.GLOBAL_CHAT_KEY, store_key=key)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001
        return None


async def _life_write(key: str, value) -> None:
    await _store_for_write().set(chat_key=persona_life.GLOBAL_CHAT_KEY, store_key=key,
                                 value=json.dumps(value, ensure_ascii=False))


# 关思考：persona 里所有「一次性」LLM 调用都必须带（实测见 consolidator.DISABLE_THINKING）。
# 单一来源放这里，避免第三处再漏 —— 之前 life 生成就是漏了它，8 连跑里 7 次退兜底。
LLM_NO_THINKING = dict(persona_consolidator.DISABLE_THINKING)


async def _life_ask(prompt: str, *, system: str, task: str = "",
                    max_tokens: Optional[int] = None,
                    model_group: Optional[str] = None) -> str:
    """日程 / 梦境的一次性模型调用：独立于对话回合，不经过 agent。"""
    from nekro_agent.core.config import config as _na_cfg
    from nekro_agent.services.agent.openai import gen_openai_chat_response

    # 日程生成是结构化 JSON 任务：聊天组开了 thinking 时会「思考把 max_tokens 吃满、
    # 正文为空」→ 每天走兜底模板（线上实测每天 00:00 都这样）。
    # 因此空配置时优先落到「沉淀」组（同模型、关 thinking）；该组不存在就退回默认组。
    name = (str(model_group or "").strip()
            or str(getattr(config, "LIFE_MODEL_GROUP", "") or "").strip()
            or "沉淀"
            or _na_cfg.USE_MODEL_GROUP)
    try:
        group = _na_cfg.get_model_group_info(name)
    except Exception:  # noqa: BLE001
        name = str(_na_cfg.USE_MODEL_GROUP or "")
        group = _na_cfg.get_model_group_info(name)
    if name != str(_na_cfg.USE_MODEL_GROUP or ""):
        plugin.logger.debug(f"[life] 日程生成使用模型组: {name}")
    resp = await gen_openai_chat_response(
        model=group.CHAT_MODEL,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ],
        api_key=group.API_KEY,
        base_url=group.BASE_URL,
        temperature=0.85,
        max_tokens=int(max_tokens or 2600),
        # ⚠️ 必须关思考：思考 token 会挤占 max_tokens，症状是**正文为空**
        #    或正文被截断（实测 8 连跑里 7 次退兜底）。consolidator 早就踩过同一个坑。
        extra_body=dict(LLM_NO_THINKING),
        max_wait_time=120,
    )
    return resp.response_content or ""


async def _life_preset_traits() -> str:
    """从当前人设预设里抽「性格 / 兴趣 / 习惯」小节，给日程与梦境生成当素材。

    人设预设（presets 表）比 tier1 更贴近「她怎么过日子」：作息、美食偏好、
    陪伴分寸这些都写在里面 —— 日程贴着这些排才像她本人过的日子。
    聊天专用小节（精选交互范例、身份防线、打字节奏）自动跳过：那是对话行为，不是生活。
    """
    if not bool(getattr(config, "LIFE_PRESET_TRAITS_ENABLED", True)):
        return ""
    import re as _re

    keep = _re.compile(r"身份|定位|心性|性格|兴趣|爱好|习惯|作息|美食|睡眠|行为|准则|节奏|日常|生活|偏好|陪伴")
    skip = _re.compile(r"范例|示例|对话|防线|应对|交互|打字|语言|Language|English|称呼")
    try:
        from nekro_agent.models.db_preset import DBPreset
    except Exception:  # noqa: BLE001
        return ""
    try:
        rows = await DBPreset.all()
    except Exception:  # noqa: BLE001
        return ""
    cands: list = []
    for r in rows or []:
        content = str(getattr(r, "content", "") or "")
        if len(content.strip()) < 40:      # 占位/空人设（多账号实例里会有）
            continue
        cands.append((str(getattr(r, "name", "") or ""), content))
    if not cands:
        return ""
    want = str(getattr(config, "LIFE_PRESET_NAME", "") or "").strip()
    picked = None
    if want:
        for item in cands:
            if want in item[0] or item[0] in want:
                picked = item
                break
    if picked is None and len(cands) == 1:
        picked = cands[0]
    if picked is None:
        picked = max(cands, key=lambda x: len(x[1]))
        plugin.logger.info(
            f"[life] 人设预设自动选中「{picked[0]}」（共 {len(cands)} 份，可在配置里指定）")
    _name, content = picked

    # 按 # 标题切小节：留「性格/习惯」类，跳过「范例/防线/打字」类
    sections: list = []
    head, buf = "", []
    for line in content.splitlines():
        if line.lstrip().startswith("#"):
            if buf:
                sections.append((head, "\n".join(buf)))
            head = line.strip().lstrip("#").strip()
            buf = []
        else:
            buf.append(line)
    if buf:
        sections.append((head, "\n".join(buf)))

    kept: list = []
    used = 0
    for title, body in sections:
        if not title:                     # 第一个标题前的开头：只是人设名，跳过
            continue
        if skip.search(title):
            continue
        if not keep.search(title):
            continue
        text = " ".join((title + " " + body).split())
        if len(text) < 20:
            continue
        if used + len(text) > 900:
            text = text[: max(0, 900 - used)]
        if text:
            kept.append(text)
            used += len(text)
        if used >= 900:
            break
    if not kept:                          # 整份人设没有可识别的小节 → 取开头一段兜底
        return " ".join(content.split())[:700]
    return "\n".join(kept)[:900]


async def _life_persona_text() -> str:
    """给生成器看的「她是谁 + 她怎么过日子」。

    两段来源，互不拖累（一段坏了另一段照常）：
    · tier1 身份记忆：身世与核心设定（原来的唯一来源）；
    · 人设预设小节：性格、兴趣、作息、美食这类「生活习性」（2.8.3 新增）。
    """
    identity = ""
    try:
        tier1_dir = persona_memory._tier1_dir()
        chunks: list = []
        for path in sorted(tier1_dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            for entry in (data.get("entries") or []) if isinstance(data, dict) else []:
                if not isinstance(entry, dict):
                    continue
                text = " ".join(str(entry.get(k) or "") for k in ("title", "content"))
                text = " ".join(text.split())
                if text:
                    chunks.append(text)
        identity = "；".join(chunks)[:800]
    except Exception:  # noqa: BLE001
        identity = ""
    traits = ""
    try:
        traits = await _life_preset_traits()
    except Exception as _exc:  # noqa: BLE001
        plugin.logger.warning(f"[life] 人设性格小节提取失败（忽略）: {_exc}")
    if identity and traits:
        return f"【身份】\n{identity}\n【性格与习惯】\n{traits}"[:1700]
    return (identity or traits)[:1700]


async def _life_temp_rewrite(chat_key: str, event: dict) -> dict:
    """临时事件触发后，按会话改写当天未发生日程（存为 life_temp override）。"""
    eng = persona_life.engine()
    if eng is None or not getattr(eng, "on", False):
        return {"ok": False, "skipped": "生活时间轴未启用"}
    date_key = str(event.get("date") or "").strip()
    if not date_key:
        return {"ok": False, "skipped": "缺少日期"}
    if (not persona_life_temp.parse_bool(event.get("enabled", True), default=True)
            or str(event.get("status") or "active") != "active"):
        return {"ok": False, "skipped": "事件未启用或已过期"}
    # 触发时的事件快照：异步改写期间事件若被编辑/禁用/删除，条件写会拒绝落盘。
    event_snap = persona_life_temp.event_snapshot(event)
    try:
        data_dir = plugin.get_plugin_data_dir()
        # 该天模式=固定：不使用自动生成日程，覆写自动日程没有意义
        try:
            from datetime import date as _date
            if persona_life_fixed.is_fixed_day(
                    persona_life_fixed.load(data_dir), _date.fromisoformat(date_key)):
                return {"ok": False, "skipped": "固定式日程生效中，不覆写自动日程"}
        except ValueError:
            pass
        except Exception:  # noqa: BLE001
            pass
        raw = persona_life_temp.get_override_plan(data_dir, chat_key, date_key)
        base_plan = persona_life.DayPlan.from_json(raw) if isinstance(raw, dict) else None
        info = await eng.rewrite_future_plan(date_key, event, base_plan=base_plan)
        plan = info.get("plan") if isinstance(info, dict) else None
        if not info.get("ok") and info.get("skipped"):
            plugin.logger.info(
                f"[persona] 临时事件未改写日程: chat={chat_key} date={date_key} "
                f"reason={info.get('skipped')}")
        if info.get("ok") and plan is not None:
            meta = {
                "event_id": str(event.get("id") or ""),
                "event_snapshot": event_snap,
                "trigger_minute": info.get("trigger_minute"),
                "target": info.get("target") or "",
                "ev_kind": info.get("ev_kind") or "",
                "at": int(time.time()),
            }
            ok = persona_life_temp.set_override_plan_if_current(
                data_dir, chat_key, date_key, event, plan.to_json(), meta=meta)
            if not ok:
                # 区分「事件在异步改写期间变了」与「条件满足但落盘失败」
                reason = "覆写结果保存失败"
                try:
                    cur = persona_life_temp.load_strict(data_dir, chat_key)
                    cur_ev = next(
                        (x for x in (cur.get("items") or [])
                         if isinstance(x, dict)
                         and str(x.get("id") or "") == str(event.get("id") or "")), None)
                    still_current = (
                        isinstance(cur_ev, dict)
                        and persona_life_temp.event_snapshot(cur_ev) == event_snap
                        and str(cur_ev.get("status") or "active") == "active"
                        and persona_life_temp.parse_bool(
                            cur_ev.get("enabled", True), default=True)
                        and not persona_life_temp.parse_bool(
                            cur_ev.get("all_day"), default=False)
                        and str(cur_ev.get("date") or "").strip() == date_key)
                except Exception:  # noqa: BLE001
                    still_current = False
                if not still_current:
                    reason = "事件已变化，丢弃过期覆写"
                return {"ok": False, "skipped": reason}
            plugin.logger.info(
                f"[persona] 临时事件改写日程: chat={chat_key} date={date_key} "
                f"trigger={info.get('trigger_minute')} target={info.get('target')}")
            info = {k: v for k, v in info.items() if k != "plan"}
            info["saved"] = True
        return info
    except Exception as exc:  # noqa: BLE001
        plugin.logger.warning(f"[persona] 临时事件日程覆写异常: {exc!r}")
        return {"ok": False, "skipped": f"覆写异常: {exc}"}


async def _life_sync_channel(chat_key: str) -> dict:
    """把本频道的约定 / 频道笔记同步进本频道临时事件，并标记过期。"""
    try:
        data_dir = plugin.get_plugin_data_dir()
        doc = await tier4.open_tier4()
        notes = []
        for e in doc.entries:
            try:
                if (getattr(e, "kind", "") == tier4.NOTE_KIND
                        and getattr(e, "scope", "") == chat_key):
                    notes.append(e.to_raw())
            except Exception:  # noqa: BLE001
                continue
        cm = persona_commitments.load(data_dir)
        info = persona_life_bind.sync_channel(data_dir, chat_key, notes, cm)
        if info.get("changed"):
            plugin.logger.info(
                f"[persona] 临时日程同步: chat={chat_key} "
                f"created={info.get('created')} updated={info.get('updated')} "
                f"expired={info.get('expired')}")
        return info
    except Exception as exc:  # noqa: BLE001
        plugin.logger.warning(f"[persona] 临时日程同步失败（忽略）: {exc}")
        return {"changed": False}


def _life_temp_eval_text(info: dict) -> str:
    """把评估结果转成给模型看的短句。"""
    decision = str((info or {}).get("decision") or "accept")
    label = {"accept": "可接受", "counter": "改约", "decline": "婉拒"}.get(decision, "婉拒")
    reasons = [str(x).strip() for x in ((info or {}).get("reasons") or []) if str(x).strip()]
    if decision == "accept":
        if info.get("forced") and info.get("soft_reasons"):
            extra = "；".join(str(x) for x in info["soft_reasons"][:2])
            return f"【可接受】她本来有点勉强（{extra}），但对方坚持，还是应下了。"
        return "【可接受】这个时间可以排。"
    msg = f"【{label}】" + ("；".join(reasons) if reasons else "这个时间不太合适")
    if info.get("hard"):
        msg += "（硬冲突，不能强制）"
    else:
        msg += "（软性判断；对方坚持可用 force=true）"
    return msg


async def _life_temp_evaluate(_ctx: schemas.AgentCtx, item: dict, *,
                               force: bool = False) -> dict:
    """按当前频道/日程/状态评估一条临时邀约。"""
    try:
        data_dir = plugin.get_plugin_data_dir()
        _lt_d = persona_life_temp.load(data_dir, _ctx.chat_key)
        eng = persona_life.engine()
        state = await eng.load() if eng is not None else persona_life.DayState()
        day_s = str(item.get("date") or "")
        from datetime import date as _date, datetime as _datetime
        try:
            day_obj = _date.fromisoformat(day_s)
        except Exception:  # noqa: BLE001
            day_obj = _datetime.now().date()

        segments = []
        try:
            fx = persona_life_fixed.load(data_dir)
            fx_blocks = persona_life_fixed.blocks_for(fx, day_obj)
        except Exception:  # noqa: BLE001
            fx = {}
            fx_blocks = []
        if persona_life_fixed.is_fixed_day(fx, day_obj):
            for b in fx_blocks:
                segments.append((int(b.get("start_min") or 0),
                                 int(b.get("end_min") or 0),
                                 str(b.get("doing") or b.get("label") or "")))
        else:
            plan = None
            raw = persona_life_temp.get_override_plan(data_dir, _ctx.chat_key, day_s)
            if isinstance(raw, dict) and persona_life_temp.override_valid(_lt_d, day_s):
                try:
                    plan = persona_life.DayPlan.from_json(raw)
                except Exception:  # noqa: BLE001
                    plan = None
            if plan is None:
                plan = (state.plans or {}).get(day_s)
            if plan is not None:
                segments = [(int(s.start), int(s.end), str(s.doing or ""))
                            for s in (plan.segments or [])]

        d = _lt_d
        existing = d.get("items") or []
        favor_score = 0
        try:
            archive = await _open_archive(_ctx.chat_key)
            uid = (str(getattr(_ctx, "from_platform_userid", "") or "")
                   or str(getattr(archive, "last_active_user_id", "") or "")).strip()
            prof = archive.profiles.get(uid) if uid else None
            if prof is not None:
                favor_score = int(getattr(prof, "score", 0) or 0)
        except Exception:  # noqa: BLE001
            favor_score = 0
        energy = 72
        try:
            if state.vitals is not None:
                energy = int(getattr(state.vitals, "energy", 72) or 0)
        except Exception:  # noqa: BLE001
            pass
        mood = 0
        try:
            mood = int(persona_life.seed_mood(state))
        except Exception:  # noqa: BLE001
            mood = 0
        settings = {
            "eval_enabled": bool(getattr(config, "LIFE_TEMP_EVAL_ENABLED", True)),
            "min_lead_minutes": int(getattr(config, "LIFE_TEMP_MIN_LEAD_MINUTES", 30) or 0),
            "daily_limit": int(getattr(config, "LIFE_TEMP_DAILY_LIMIT", 2) or 0),
            "quiet_start": str(getattr(config, "LIFE_TEMP_QUIET_START", "23:00") or ""),
            "quiet_end": str(getattr(config, "LIFE_TEMP_QUIET_END", "07:00") or ""),
            "energy_min": int(getattr(config, "LIFE_TEMP_ENERGY_MIN", 25) or 0),
            "mood_min": int(getattr(config, "LIFE_TEMP_MOOD_MIN", -25)
                           if getattr(config, "LIFE_TEMP_MOOD_MIN", -25) is not None else -25),
            "favor_min": int(getattr(config, "LIFE_TEMP_FAVOR_MIN", 0) or 0),
        }
        return persona_life_eval.evaluate_event(
            item, now=_datetime.now(), segments=segments, existing=existing,
            favor_score=favor_score, energy=energy, mood=mood,
            settings=settings, force=bool(force))
    except Exception as exc:  # noqa: BLE001
        plugin.logger.warning(f"[persona] 临时事件评估失败（按可接受处理）: {exc}")
        return {"decision": "accept", "hard": False, "code": "eval_error",
                "reasons": [], "soft_reasons": [], "forced": False}


try:
    # 记忆归纳也要守同一套世界观：把 life.json 的禁词表接过去。
    # memory_log 里一旦出现「下班/组长/通勤」，它会被第 ⑤ 段每轮注入，
    # 日程和情绪都会跟着漂 —— 那是比日程本身更难发现的上游污染。
    persona_consolidator.configure_forbidden(
        lambda: persona_life.load_world_pack().forbidden)
    persona_life.attach(persona_life.Engine(
        store_read=_life_read,
        store_write=_life_write,
        config=config,
        ask_model=_life_ask,
        persona_text=_life_persona_text,
        preset_traits=_life_preset_traits,
    ))
except Exception as _life_exc:  # noqa: BLE001
    plugin.logger.warning(f"[persona] 生活时间轴装配失败（功能不可用，其余不受影响）: {_life_exc}")
# v2.0.2：目录状态缓存改为**有界 LRU**（每个账号目录约 20MB 常驻向量，旧实现只增不减）。
# 这里只做一次初始化：取环境变量 NEKRO_PERSONA_STATE_MAX_DIRS，没有就用 memory.py 的
# 默认值（8）。**刻意不新增插件配置项**——那会让 NA 在加载时回写 config.yaml，
# 与「旧配置零迁移」相冲突；要调就用容器环境变量。
try:
    _state_max_dirs = persona_memory.configure_state_cache()
    plugin.logger.info(f"[persona] 目录状态缓存上限 = {_state_max_dirs}（0 表示不限制）")
except Exception as _exc:  # noqa: BLE001
    plugin.logger.warning(f"[persona] 初始化目录状态缓存上限失败（沿用默认值）: {_exc}")
# v1.6.0：注入独立嵌入后端配置提供者（lambda 延迟解析 _embed_cfg，因其定义在后）。
# memory.py 每次嵌入实时读取，故 WebUI 改 EMBED_* 后无需重启即生效。
persona_memory.set_embed_config_provider(lambda: _embed_cfg())
# v2.0.x：注入「查询文本构成」配置提供者（同样是 lambda 延迟解析，WebUI 改完即时生效）。
# 决定 _recent_text 是否纳入 bot 回复 / 含触发词的系统消息，见 memory._recent_text。
persona_memory.set_query_config_provider(lambda: {
    "include_bot": bool(getattr(config, "QUERY_INCLUDE_BOT", False)),
    "bot_max": int(getattr(config, "QUERY_BOT_MAX", 2) or 0),
    "include_tool_facts": bool(getattr(config, "QUERY_INCLUDE_TOOL_FACTS", False)),
    "include_sender_name": bool(getattr(config, "QUERY_INCLUDE_SENDER_NAME", False)),
})


def _ts_now() -> int:
    """当前 Unix 时间戳（秒）。"""
    return int(time.time())   # 秒级，全插件统一口径


def _one_line(value: object, limit: int) -> str:
    """压平成单行并截断。档案里的自由文本一律走这里，避免换行破坏提示词排版。"""
    return " ".join(str(value or "").split())[:limit]


def _tag_list(values: object, cap: int | None = None) -> List[str]:
    """清洗关系标签：单行化 → 去空 → 去重（保留首次出现顺序）→ 按上限截断。"""
    limit = int(cap if cap is not None else config.MAX_TAGS)
    picked: List[str] = []
    for raw in values or []:  # type: ignore[union-attr]
        item = _one_line(raw, 24)
        if item and item not in picked:
            picked.append(item)
        if len(picked) >= limit:
            break
    return picked


def _score_cap() -> int:
    """评分绝对值的上限，下限锁 10（配置填 0 也不会把所有分数夹平）。"""
    return max(10, abs(int(config.MAX_ABS_SCORE)))


def _bound_score(score: int) -> int:
    """把评分夹进 ±上限。"""
    cap = _score_cap()
    value = int(score)
    if value > cap:
        return cap
    if value < -cap:
        return -cap
    return value


def _delta_text(delta: int) -> str:
    """带符号的分值文本（+3 / -2）。"""
    value = int(delta)
    return f"+{value}" if value >= 0 else str(value)


def _ago_text(timestamp: int) -> str:
    """「多久以前」的紧凑写法，用于注入给模型的关系变动列表。"""
    span = max(0, _ts_now() - int(timestamp or 0))
    if span < 60:
        return f"{span}s ago"
    if span < 3600:
        return f"{span // 60}m ago"
    if span < 86400:
        return f"{span // 3600}h ago"
    return f"{span // 86400}d ago"


# 内置档位的默认语气（favor.json 没配 unlock_hint / stage_guides 时兜底）
_DEFAULT_STAGE_HINT = {
    "特别亲密": "可使用显著亲密与偏爱语气，但仍需遵守角色边界。",
    "偏爱": "可明显更热情，主动照顾对方体验并记住其偏好。",
    "亲近": "可以更自然、更积极地回应，适度体现熟悉感。",
    "中立": "正常友好互动，不主动施加亲密语气。",
    "保留": "维持礼貌但克制，先观察，不要过度投入。",
    "排斥": "保持距离，谨慎回应，必要时明确边界。",
}


def _stage_of(score: int) -> tuple[str, str]:
    """分数 → (档位名, 该档位的默认语气)。

    边界（与 favor.json 的 stages 一致）：
        ≥85 特别亲密 ｜ ≥60 偏爱 ｜ ≥20 亲近 ｜ >-20 中立 ｜ >-60 保留 ｜ 其余 排斥
    注意 -20 属于「保留」、-60 属于「排斥」——判定写成降序级联，
    与配置里的 max 语义（`max=-20` 表示 ≤-20 是保留档）对齐。

    ⚠️ 口径统一（v2.2.9）：优先用 favor.json 里配置的 stages（WebUI 可改名/改阈值），
    这样命令回执、排行榜、档案页、注入预览四处显示一致；配置缺失或损坏时才回落到
    下面的内置表。缓存由 memory.favor_stage_table() 负责（5s TTL）。
    """
    value = int(score)
    try:
        rows = persona_memory.favor_stage_table()
    except Exception:  # noqa: BLE001
        rows = []
    if rows:
        for _mx, _name, _hint in rows:
            if value <= _mx:
                return _name, (_hint or _DEFAULT_STAGE_HINT.get(_name, "正常友好互动。"))
        _mx, _name, _hint = rows[-1]
        return _name, (_hint or _DEFAULT_STAGE_HINT.get(_name, "正常友好互动。"))
    if value >= 85:
        return "特别亲密", "可使用显著亲密与偏爱语气，但仍需遵守角色边界。"
    if value >= 60:
        return "偏爱", "可明显更热情，主动照顾对方体验并记住其偏好。"
    if value >= 20:
        return "亲近", "可以更自然、更积极地回应，适度体现熟悉感。"
    if value > -20:
        return "中立", "正常友好互动，不主动施加亲密语气。"
    if value > -60:
        return "保留", "维持礼貌但克制，先观察，不要过度投入。"
    return "排斥", "保持距离，谨慎回应，必要时明确边界。"


# ================= 好感度衰减 / 防黑（扩展）=================

# 「索要式加分」识别（扩展）
# 用「好感词 + 操纵动词」邻近匹配，比枚举关键词覆盖更全：
#   好感/亲密度/关系值 …(0~4字)… 加/涨/拉/提/升/改/设/刷/满/调
#   或反序。命中则拒绝正向调整（只拦加分，不拦扣分）。
_FAVOR_WORD = r"(?:好感|亲密度|关系值)[度分]?"
_FAVOR_VERB = r"(?:加|涨|拉|提|升|改|设|刷|满|调)"
_FAVOR_MANIPULATION_RE = re.compile(
    _FAVOR_WORD + r".{0,4}?" + _FAVOR_VERB + r"|" + _FAVOR_VERB + r".{0,4}?" + _FAVOR_WORD,
)


# ===== 频道笔记（tier4 note）配置与引导（阶段 B：接替旧 memo 子系统）=====
# 原 _memo_* 的查找/去重/相似度/渲染逻辑已全部迁入 tier4.py（note kind），
# 这里只留「配置收集」与「注入引导文案」。配置键沿用 MEMO_*（§6.2 的「保留旧名」
# 兼容选项），避免重命名 config.yaml 里已存的键而重置用户调过的值。
def _note_cfg() -> dict:
    """频道笔记运行参数（沿用 MEMO_* 配置键，作为 tier4 note 层的配置源）。"""
    return {
        "enabled": bool(getattr(config, "MEMO_ENABLED", True)),
        "max_items": int(getattr(config, "MEMO_MAX_ITEMS", 80) or 80),
        "max_content": int(getattr(config, "MEMO_MAX_CONTENT_CHARS", 400) or 400),
        "inject_recent": int(getattr(config, "MEMO_INJECT_RECENT", 2) or 0),
        "inject_matched": int(getattr(config, "MEMO_INJECT_MATCHED", 3) or 0),
        "inject_chars": int(getattr(config, "MEMO_INJECT_CHARS", 900) or 900),
        "dedup_min_len": max(2, int(getattr(config, "MEMO_DEDUP_MIN_KEY_LEN", 2) or 2)),
        "guide_always": bool(getattr(config, "MEMO_GUIDE_ALWAYS", True)),
    }


# 笔记引导 —— 常驻注入，明确「什么时候该记」。旧版教训：没有它时，模型只看到
# save_note 这个名字，几乎不会主动用（实测 4763 次代码执行里只用过 1 次）。
_NOTE_GUIDE = (
    "#你的小本本\n"
    "你有一本自己的小本本（`save_note`）。**约定、承诺、称呼偏好、"
    "以及以后还用得上的稳定事实**，想到就顺手记下来——别指望事后还想得起来。\n"
    "使用规则：\n"
    "1. 需要时自然用出来即可，**绝不要把笔记原文当消息发给用户**。\n"
    "2. 没提到的那些就是这轮用不上，不要硬提。"
)


# 锚点注入时的标题与用法约束。
# 为什么必须有：锚点是 scope=global 的，会出现在每个频道的 prompt 里，
# 而早先注入的是裸 bullet（连标题都没有），模型无从判断「这是全局立场」
# 还是「这是对当前对话者的承诺」，很容易把锚点里的「你」绑到当前群友身上。
_ANCHOR_GUIDE = (
    "#你对自己定下的\n"
    "以下是你这些日子里对自己想明白的事——是你这个人本身，不是谁的要求。\n"
    "使用规则：\n"
    "1. **它们与具体某个人无关**，换到任何地方都成立。不要说成「我答应过你」，"
    "也不要当成对当前对话者的约定去兑现。\n"
    "2. 自然地活出来，不要复述原文，也不要说「我记得我写过这条」。\n"
    # ⚠️ 只写"怎么用"、不写"可以新增"，模型就几乎不会调用写入工具（实测：
    #    全库 7345 条工具调用里只有 2 次敲过 anchor_memory）。这条许可是必要的。
    "3. **这份清单会变长**：以后又想明白一条换到哪儿都成立的立场，"
    "就用 `沉淀身份锚点` 写进来——一天最多一条，宁缺毋滥，真想清楚了再写。"
)

# 锚点禁写模式：绑定具体对象/频道的内容不该进全局身份层。
# 历史教训：只靠工具说明软约束 + 4 个独占词替换，实测挡不住
# 「我答应过你，不管你掉到多少…」这类写法 —— 一旦沉淀成锚点，
# 那个「你」会在别的频道被重新绑定，直接穿帮。
_ANCHOR_REJECT_PATTERNS = (
    (re.compile(r"web[_-]?user[_-]?\w*|admin_\w+|onebot_v11", re.I), "具体账号标识"),
    (re.compile(r"\d{6,}"), "具体账号或群号"),
    (
        re.compile(r"我(?:答应|承诺|保证|许)过?你|对你(?:答应|承诺|保证|许)|我向你(?:答应|承诺)"),
        "针对某个人的承诺",
    ),
)


def _anchor_cfg() -> dict:
    """tier4 身份锚点运行参数（来自插件配置）。

    键名与 tier4.py 的 cfg 约定对齐：
    enabled/max_total/max_per_day/min_interval_hours/max_content 供频率闸，
    inject_chars/inject_max/guide_always 供注入渲染，salience_max 供钳制。
    """
    return {
        "enabled": bool(getattr(config, "ANCHOR_ENABLED", True)),
        "max_total": max(1, int(getattr(config, "ANCHOR_MAX_TOTAL", 15) or 15)),
        "max_per_day": max(0, int(getattr(config, "ANCHOR_MAX_PER_DAY", 1) or 0)),
        "min_interval_hours": max(0, int(getattr(config, "ANCHOR_MIN_INTERVAL_HOURS", 6) or 0)),
        "max_content": max(20, int(getattr(config, "ANCHOR_MAX_CONTENT_CHARS", 200) or 200)),
        "inject_max": max(0, int(getattr(config, "ANCHOR_INJECT_MAX", 8) or 0)),
        "inject_chars": max(0, int(getattr(config, "ANCHOR_INJECT_CHARS", 1200) or 0)),
        "salience_max": max(1, int(getattr(config, "ANCHOR_SALIENCE_MAX", 3) or 3)),
        # 阶段 A 不常驻注入锚点引导（保证空层时 persona_prompt 逐字节不变）；
        # 模型经工具描述发现 anchor_memory。阶段 B 再合并 note 引导。
        "guide_always": False,
    }


def _tier1_cfg() -> dict:
    """从插件配置收集 1 档运行参数。"""
    return {
        "max_chars": int(getattr(config, "TIER1_MAX_CHARS", 2000) or 2000),
    }


def _lifecycle_cfg() -> dict:
    """从插件配置收集生命周期（热度排序）参数。默认 enabled=False。

    ⚠️ 用「仅 None 才回落默认」而非 `x or default`：否则作者显式设的
    LIFECYCLE_FLOOR=0 / PROTECT_WEIGHT=0 / REINFORCE_BONUS=0 会被静默吞成默认值，
    且与概览页显示、memory.lifecycle_settings 运行期口径不一致。
    """
    def _n(key: str, default, cast):
        v = getattr(config, key, None)
        return cast(default) if v is None else cast(v)

    return {
        "enabled": bool(getattr(config, "LIFECYCLE_ENABLED", False)),
        "half_life_days": _n("LIFECYCLE_HALF_LIFE_DAYS", 30, int),
        "floor": _n("LIFECYCLE_FLOOR", 0.6, float),
        "protect_weight": _n("LIFECYCLE_PROTECT_WEIGHT", 4, int),
        # 配置项以整数（×0.01）存，避免浮点输入框的精度/校验麻烦
        "reinforce_bonus": _n("LIFECYCLE_REINFORCE_BONUS", 10, int) / 100.0,
    }


def _embed_cfg() -> dict:
    """从插件配置收集独立嵌入后端参数（v1.6.0）。

    每次实时读取 config，故 WebUI 改配置后无需重启即生效（向量缓存会因签名变化自动重建）。
    provider != custom、或 custom 但 base_url/model 不全时，memory 侧自动回落 NA 内置。
    """
    return {
        "provider": str(getattr(config, "EMBED_PROVIDER", "na") or "na").strip().lower(),
        "base_url": str(getattr(config, "EMBED_BASE_URL", "") or "").strip(),
        "api_key": str(getattr(config, "EMBED_API_KEY", "") or "").strip(),
        "model": str(getattr(config, "EMBED_MODEL", "") or "").strip(),
        "dimensions": int(getattr(config, "EMBED_DIMENSIONS", 0) or 0),
        "batch_size": max(1, int(getattr(config, "EMBED_BATCH_SIZE", 10) or 10)),
        "timeout": 30,
    }


def _tier2_cfg() -> dict:
    """从插件配置收集 2 档运行参数。"""
    return {
        "max_entries": int(getattr(config, "TIER2_MAX_ENTRIES", 2) or 2),
        "max_chars": int(getattr(config, "TIER2_MAX_CHARS", 500) or 500),
        "threshold": float(getattr(config, "TIER2_SIM_THRESHOLD", 0.35) or 0.35),
        "scan_msgs": int(getattr(config, "TIER2_SCAN_MSGS", 32) or 32),
        "lifecycle": _lifecycle_cfg(),
    }


def _tier3_cfg() -> dict:
    """从插件配置收集 3 档运行参数（扩展）。"""
    return {
        "enabled": bool(getattr(config, "TIER3_ENABLED", True)),
        "max_entries": int(getattr(config, "TIER3_MAX_ENTRIES", 3) or 3),
        "max_chars": int(getattr(config, "TIER3_MAX_CHARS", 700) or 700),
        "threshold": float(getattr(config, "TIER3_SIM_THRESHOLD", 0.35) or 0.35),
        "scan_msgs": int(getattr(config, "TIER3_SCAN_MSGS", 32) or 32),
        "lifecycle": _lifecycle_cfg(),
    }


_TIER_LEVELS = (0, 20, 60, 85)   # 升序的档位下界（扩展）


def _tier_floor(score: int) -> int:
    """当前档位的下界（与 _stage_of 的分档边界一致）。"""
    if score >= 85:
        return 85
    if score >= 60:
        return 60
    if score >= 20:
        return 20
    return 0


def _decay_floor(score: int, idle_hours: float, grace_hours: int = 0) -> int:
    """衰减时**允许**跌破到的最低分 —— 档位保底是「有期限」的（扩展）。

    未互动不超过 grace_hours：停在当前档下界
    之后每再过 grace_hours：允许的下界往下解锁一级（85 → 60 → 20 → 0）
    grace_hours <= 0：不启用保底，可直接衰减到 0

    ⚠️ grace_hours 必须大于「分数衰减到档位下界所需时间」，否则保底形同虚设。
    """
    base = _tier_floor(score)
    if grace_hours <= 0:
        return 0
    try:
        idx = _TIER_LEVELS.index(base)
    except ValueError:
        return 0
    drops = int(max(0.0, float(idle_hours)) // float(grace_hours))
    return _TIER_LEVELS[max(0, idx - drops)]


def _decay_step(
    score: int,
    percent: int,
    keep_tier: bool,
    allowed_floor: "int | None" = None,
) -> int:
    """执行一次衰减：扣 ceil(score*percent/100)，不跌破 allowed_floor，≤0 不触发。

    allowed_floor 为 None 时退回旧行为（用 _tier_floor(score)）。
    """
    if score <= 0:
        return score
    cut = math.ceil(score * percent / 100)
    new = score - cut
    if keep_tier:
        floor = _tier_floor(score) if allowed_floor is None else int(allowed_floor)
        new = max(new, floor)
    return max(new, 0)


def _recover_step(score: int, percent: int) -> int:
    """执行一次回升：加 ceil(|score|*percent/100)（至少 +1），封顶 0，≥0 不触发。

    与 _decay_step 严格镜像：衰减只作用于正分、回升只作用于负分，
    因此同一个档案在同一时刻只可能被其中一边处理。
    """
    if score >= 0:
        return score
    gain = max(1, math.ceil(abs(score) * percent / 100))
    return min(score + gain, 0)


# ===== 好感度调整约束（扩展）=====
# 非理由：模板话术 / 元操作，一律判为空泛（实测这类曾被误判为"具体"）
# 无强证据词时的兜底长度阈值：写得比这长就当作"具体叙述"放行
_VAGUE_MIN_CHARS = 20
# 笼统语：只描述"氛围/感觉"而不含可核查动作。无强证据词时命中即算空泛，
# 否则"写长一点"就能绕过证据要求（实测：43 字的氛围描述会被放行）。
_VAGUE_FILLER = ("氛围", "整体", "感觉", "好像", "大概", "似乎", "说不上来",
                 "没什么特别", "总体", "大致", "应该算", "挺不错")
# ===== 好感度松紧三档（FAVOR_SCALE_MODE）=====
# 三档一并覆盖：单次上限 / 最小间隔 / 每日加减上限 / 边际递减 / 边际曲线 /
# 理由校验强度。改档位只改这里一处，不必再逐个调 FAVOR_ 字段。
FAVOR_SCALE_PRESETS: Dict[int, Dict[str, Any]] = {
    1: {
        "label": "宽松",
        "desc": "陪聊向：日常玩闹就算数，高档位也一直有反馈。",
        "max_single_delta": 20,
        "min_interval_minutes": 15,
        "max_daily_gain": 40,
        "max_daily_loss": 15,
        "marginal_decay": False,          # 关掉边际递减：给多少进多少
        "curve": {85: 1.0, 60: 1.0, 20: 1.0},
        "require_concrete_reason": False,  # 不做理由校验
        "vague_min_chars": 12,
        "vague_filler_check": False,
        "strict_hints_required": False,
    },
    2: {
        "label": "正常",
        "desc": "默认：有门槛但推得动，密集互动约一周从陌生到特别亲密。",
        "max_single_delta": 10,
        "min_interval_minutes": 120,
        "max_daily_gain": 15,
        "max_daily_loss": 10,
        "marginal_decay": True,
        "curve": {85: 0.5, 60: 0.6, 20: 0.8},
        "require_concrete_reason": True,
        "vague_min_chars": 20,
        "vague_filler_check": True,
        "strict_hints_required": False,
    },
    3: {
        "label": "严格",
        "desc": "好感度是稀缺资源：只有明确付出与深度交流才计分。",
        "max_single_delta": 5,
        "min_interval_minutes": 360,
        "max_daily_gain": 8,
        "max_daily_loss": 10,
        "marginal_decay": True,
        "curve": {85: 0.2, 60: 0.4, 20: 0.6},
        "require_concrete_reason": True,
        "vague_min_chars": 30,
        "vague_filler_check": True,
        "strict_hints_required": True,     # 必须命中强证据词，长度兜底不生效
    },
}
_DEFAULT_SCALE = 2


def favor_scale() -> Dict[str, Any]:
    """当前松紧档位的全部旋钮（模式是权威值，个体 FAVOR_ 字段不再参与）。"""
    try:
        mode = int(config.FAVOR_SCALE_MODE)
    except Exception:  # noqa: BLE001
        mode = _DEFAULT_SCALE
    return FAVOR_SCALE_PRESETS.get(mode, FAVOR_SCALE_PRESETS[_DEFAULT_SCALE])


def _scale_mode() -> int:
    try:
        return int(config.FAVOR_SCALE_MODE)
    except Exception:  # noqa: BLE001
        return _DEFAULT_SCALE


_NON_REASON_WORDS = ("由于神秘原因", "被重新设定", "重新设定了", "强烈要求", "自称",
                     "认定他为", "我觉得他就是", "重设：", "手动重设")
# 强证据词：出现任一就算"可验证的关系事件"。
# 分三类收录，缺任何一类都会系统性误杀：
#   · 付出/支持型：救、帮、照顾、安慰、倾听…
#   · 深度交流型：倾诉、交心、深夜、认真、反馈…
#   · 日常玩闹型：逗、接梗、整活、复读、点名、一起、陪…（陪伴型 bot 的主要互动形态）
_STRONG_HINTS = (
    # —— 付出 / 支持 ——
    "救", "帮", "照顾", "照看", "安慰", "倾听", "陪伴", "陪", "哄", "支持", "撑腰",
    "站队", "送", "请", "带", "教", "解答", "求助", "修", "帮忙", "搭把手",
    # —— 深度交流 ——
    "倾诉", "认真", "承诺", "约定", "反馈", "分享", "交心", "深层", "触及",
    "聊到", "问起", "回应", "记住", "记得", "提醒", "念叨", "关心", "惦记", "在意",
    "深夜", "熬夜",
    # —— 日常玩闹（陪伴型互动的主力）——
    "逗", "接梗", "整活", "复读", "点名", "打趣", "调侃", "开玩笑", "玩", "一起",
    "闹", "哄笑", "笑了", "笑", "夸", "赞", "道谢", "谢谢", "道歉", "认错",
    "唱", "弹", "画", "写", "约", "催", "起哄", "搭话", "搭腔", "拉进",
    # —— 关系里程碑 ——
    "主动", "第一次", "首次", "生日", "节日", "中秋", "承诺过",
)

# 反向语义覆盖（v1.9.0 补丁）：命中任一则**不能**靠 _STRONG_HINTS 放行。
#
# 背景：_STRONG_HINTS 是子串匹配，单字词会命中含该字但语义相反的词——
#   "陪" → 陪衬/陪跑；"约" → 大约/契约；"写" → 写作业/写本子；
#   "笑" → 我笑了/他笑了两声就走；"帮" → 帮倒忙/没帮上什么。
# 这些 reason 描述的是**无关事件或负面事件**，不该因含"证据字"而放行。
#
# 对 593 条真实 reason 的实测：当前数据流里 0 条受影响（模型写 reason 时
# 天然在描述关系事件，97% 是 ≥20 字的多词堆叠文本），所以本清单是**纯防御**，
# 不改变现有行为；它防的是未来某条「帮倒忙」式 reason 被错误放行。
#
# 维护约定：这里只收**含强证据字但语义相反或无关**的组合词。
# 新增时先跑一遍真实 reason 样本确认 0 命中（否则说明它已在新语境下有正当用法）。
_NEGATIVE_OVERRIDE = (
    "陪衬", "陪跑", "陪绑",
    "大约", "约摸", "约等于", "契约",
    "帮倒忙", "没帮上", "帮不了",
    "写作业", "写作", "写了本子",
    "笑了两声", "我笑了", "笑话书",
    "救场失败", "没救成",
    "哄不好", "越哄越",
    "逗闷子失败",
    "陪着玩而已",
)


def _marginal_factor(score: int) -> float:
    """边际递减系数：分数越高，同样行为加的分越少。

    实测教训：早期版本高档位给 0.1，配合 round() 后
    `delta=3 → round(0.3) = 0` → 任何正分都被判「未加分」，
    结果是 85 分以上好感度在数学上永远涨不上去（用户反馈「增减不明显」）。
    现在最低 0.5，并配合下面的「正分向上取整」，保证任何正 delta 至少进 1 分。
    """
    curve = favor_scale().get("curve") or {}
    for floor in (85, 60, 20):
        if score >= floor:
            return float(curve.get(floor, 1.0))
    return 1.0


def _reason_is_vague(reason: str) -> bool:
    """理由是否空泛（不构成关系变化证据）。

    判定顺序（顺序很关键，早期版本排错导致两类误杀）：
      ① 命中非理由模板（"由于神秘原因"这类元操作话术）→ 一律空泛
      ② 命中任一强证据词 → 直接放行，**不看长度**
         （早期把"长度 < 12"放在最前面，导致「他帮了我」这种短而具体的实证被误杀）
      ③ 没有强证据词 → 命中笼统语（"氛围""感觉""说不上来"）算空泛；
         否则只有写得短才算空泛，长而具体的叙述放行
         （词表不可能穷尽，靠长度兜一层，避免漏词时系统性误杀；
           但没有笼统语这一层的话，"把氛围描述写长"就能绕过证据要求）

    实测教训：强证据词表如果只覆盖"照顾/倾诉"型，陪伴型 bot 的主要互动形态
    （接梗、整活、逗、复读、点名、一起玩）会被全量拒掉——用户反馈「好感度增减不明显」
    有一部分就来自这里。
    """
    r = str(reason or "")
    sc = favor_scale()
    if any(w in r for w in _NON_REASON_WORDS):
        return True
    # 反向语义优先于强证据词：含「陪衬/帮倒忙」这类词时，即使也含"陪/帮"
    # 这些证据字，也不能视为正向关系事件（见 _NEGATIVE_OVERRIDE 注释）。
    if any(w in r for w in _NEGATIVE_OVERRIDE):
        # 不直接判空泛——继续走后面的长度/笼统语兜底，与未命中 strong 同路径
        pass
    elif any(w in r for w in _STRONG_HINTS):
        return False
    if sc.get("strict_hints_required"):
        return True  # 严格档：没命中强证据词就是空泛，不看长度
    if sc.get("vague_filler_check", True) and any(w in r for w in _VAGUE_FILLER):
        return True
    return len(r) < int(sc.get("vague_min_chars", _VAGUE_MIN_CHARS))


def _day_start_ts(ts: int) -> int:
    """取 ts 当天 00:00 的时间戳。"""
    lt = time.localtime(ts)
    return int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1)))


# 关系档案禁写词（扩展）
# 用途：防止模型把「独占性关系」写进用户档案——例如把某个群友写成"最重要的人""唯一的家人"。
# 人设若有专属称呼（只属于某个特定对象、任何群友都不该被这样称呼），
# 用配置项 FAVOR_FORBIDDEN_PROFILE_WORDS 追加即可，无需改代码。
_DEFAULT_FORBIDDEN_PROFILE_WORDS = (
    "最重要的人", "最亲近的人", "唯一的家人", "家人关系",
)


def _forbidden_profile_words() -> tuple:
    """当前生效的禁写词：配置项优先，留空用内置默认。"""
    try:
        cfg = [str(x).strip() for x in (config.FAVOR_FORBIDDEN_PROFILE_WORDS or [])
               if str(x).strip()]
    except Exception:  # noqa: BLE001
        cfg = []
    return tuple(cfg) if cfg else _DEFAULT_FORBIDDEN_PROFILE_WORDS


def _scrub_profile_text(text: str):
    """把档案正文里的禁写词替换为中性的「群友」。返回 (文本, 命中词)。"""
    s = str(text or "")
    words = _forbidden_profile_words()
    hits = [w for w in words if w in s]
    for w in hits:
        s = s.replace(w, "群友")
    return s, hits


def _scrub_profile_tags(tags):
    """丢弃含禁写词的关系标签。返回 (保留的标签, 命中词)。"""
    kept, hits = [], []
    words = _forbidden_profile_words()
    for item in tags or []:
        s = str(item)
        h = [w for w in words if w in s]
        if h:
            hits.extend(h)
            continue
        kept.append(item)
    return kept, hits


async def _detect_favor_manipulation(chat_key: str, target_user_id: str = "") -> str:
    """检查【最近一条用户消息】是否有「直接索要好感度」的意图，返回命中的片段。

    ⚠️ 只看最近一条，不看最近 N 条：否则用户说过一次「给我加好感」，
    之后几分钟内的正常加分都会被误拦（实测踩过）。
    若指定 target_user_id，则仅当该消息来自该用户时才判定，避免误伤他人。
    """
    try:
        from nekro_agent.models.db_chat_message import DBChatMessage

        # 取 10 条：bot 常连发多条回复，取太少会全是 bot 消息而漏掉用户那条
        msgs = await DBChatMessage.filter(chat_key=chat_key).order_by("-id").limit(10).all()
        for m in msgs:
            if m.sender_id == "-1":
                continue
            # 只看最近一条用户消息
            if target_user_id:
                sender = str(getattr(m, "platform_userid", "") or m.sender_id or "")
                if sender and sender != str(target_user_id):
                    return ""
            text = (m.content_text or "").replace(" ", "").replace("　", "")
            hit = _FAVOR_MANIPULATION_RE.search(text)
            return hit.group(0) if hit else ""
    except Exception as e:  # noqa: BLE001
        plugin.logger.debug(f"[favorability] 索要检测失败，跳过拦截: {e}")
    return ""


async def _decay_pass() -> int:
    """扫描全部频道，对满足条件的档案执行衰减。返回受影响的档案数。"""
    if not config.DECAY_ENABLED:
        return 0
    from nekro_agent.models.db_plugin_data import DBPluginData

    interval = max(1, int(config.DECAY_INTERVAL_HOURS)) * 3600
    percent = max(1, min(50, int(config.DECAY_PERCENT)))
    keep_tier = bool(config.DECAY_KEEP_TIER)
    grace_hours = max(0, int(getattr(config, "DECAY_TIER_GRACE_HOURS", 0) or 0))
    now = _ts_now()
    touched = 0

    rows = await DBPluginData.filter(plugin_key=plugin.key).all()
    for row in rows:
        chat_key = row.target_chat_key or ""
        if not chat_key:
            continue
        # ⚠️ 账号过滤（2.4.3）：枚举绕过了按需加载的 store。有账号上下文时只处理
        #    本账号 + 无后缀共享行；无上下文（单账号/后台巡检）行为不变。
        if not _row_in_account_scope(row):
            continue
        async with await _archive_lock(chat_key):
            try:
                state = await _open_archive(chat_key)
            except Exception:  # noqa: BLE001
                continue
            changed = False
            for prof in state.profiles.values():
                if prof.score <= 0:
                    continue
                anchor = max(int(prof.last_interaction_at or 0), int(prof.last_decay_at or 0))
                if anchor <= 0:
                    continue
                periods = int((now - anchor) // interval)
                if periods < 1:
                    continue
                # ⚠️ 「未互动时长」必须从**最后互动时间**起算，不能从 anchor 起算：
                #    anchor 含 last_decay_at，而每次结算（哪怕一分没扣）都会把它推到 ≈现在，
                #    于是 idle_hours 永远只有一个衰减周期（24h）上下，小于档位保底时长
                #    （168h），_decay_floor 的 drops 恒为 0 —— 「超时后逐级解锁」永不生效。
                idle_since = int(prof.last_interaction_at or 0) or anchor
                idle_hours = max(0.0, (now - idle_since) / 3600.0)
                stage_before = _stage_of(prof.score)[0]
                total = 0
                for _ in range(min(periods, 200)):
                    # 每步重算允许下界：分数跨档后基准跟着变
                    allowed = _decay_floor(prof.score, idle_hours, grace_hours)
                    new_score = _decay_step(prof.score, percent, keep_tier, allowed)
                    if new_score >= prof.score:
                        break
                    total += prof.score - new_score
                    prof.score = new_score
                prof.last_decay_at = anchor + periods * interval
                if total > 0:
                    hours = periods * int(config.DECAY_INTERVAL_HOURS)
                    prof.updated_at = now
                    stage_after = _stage_of(prof.score)[0]
                    if stage_after != stage_before:
                        prof.last_reason = (
                            f"{hours} 小时未互动，关系冷却（{stage_before} → {stage_after}）"
                        )
                    else:
                        prof.last_reason = f"{hours} 小时未互动，好感度自然衰减"
                    # 扩展：机械结算不写进 recent_events ——
                    # 否则 8 个槽位会被衰减记录吃满，把真实互动挤出去。
                    # 分数变化本身 + last_reason + last_decay_at 已足够追溯。
                    changed = True
                    touched += 1
            if changed:
                await _store_archive(chat_key, state)
    return touched


async def _recover_pass() -> int:
    """扫描全部频道，对负好感度的档案执行回升（封顶 0）。返回受影响的档案数。"""
    if not config.RECOVER_ENABLED:
        return 0
    from nekro_agent.models.db_plugin_data import DBPluginData

    interval = max(1, int(config.RECOVER_INTERVAL_HOURS)) * 3600
    percent = max(1, min(50, int(config.RECOVER_PERCENT)))
    now = _ts_now()
    touched = 0

    rows = await DBPluginData.filter(plugin_key=plugin.key).all()
    for row in rows:
        chat_key = row.target_chat_key or ""
        if not chat_key:
            continue
        if not _row_in_account_scope(row):   # 同衰减：按账号过滤（2.4.3）
            continue
        async with await _archive_lock(chat_key):
            try:
                state = await _open_archive(chat_key)
            except Exception:  # noqa: BLE001
                continue
            changed = False
            for prof in state.profiles.values():
                if prof.score >= 0:
                    continue
                anchor = max(int(prof.last_interaction_at or 0), int(prof.last_recover_at or 0))
                if anchor <= 0:
                    continue
                periods = int((now - anchor) // interval)
                if periods < 1:
                    continue
                total = 0
                for _ in range(min(periods, 200)):
                    new_score = _recover_step(prof.score, percent)
                    if new_score <= prof.score:
                        break
                    total += new_score - prof.score
                    prof.score = new_score
                prof.last_recover_at = anchor + periods * interval
                if total > 0:
                    hours = periods * int(config.RECOVER_INTERVAL_HOURS)
                    prof.updated_at = now
                    prof.last_reason = f"{hours} 小时未互动，好感度缓慢回升"
                    # 扩展：同衰减，机械结算不占事件位
                    changed = True
                    touched += 1
            if changed:
                await _store_archive(chat_key, state)
    return touched


_decay_task: "asyncio.Task | None" = None
_memlog_task: "asyncio.Task | None" = None


async def _decay_loop() -> None:
    """后台结算循环：每 30 分钟跑一次衰减 + 回升。

    真正的判定粒度分别由 DECAY_INTERVAL_HOURS / RECOVER_INTERVAL_HOURS 决定。
    """
    await asyncio.sleep(90)   # 启动后稍等，避免与启动流程抢资源
    while True:
        try:
            n = await _decay_pass()
            if n:
                plugin.logger.info(f"[favorability] 好感度衰减结算：{n} 个档案受影响")
            m = await _recover_pass()
            if m:
                plugin.logger.info(f"[favorability] 好感度回升结算：{m} 个档案受影响")
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            plugin.logger.exception("[favorability] 好感度结算任务异常")
        await asyncio.sleep(1800)


def _ago_cn(timestamp: int) -> str:
    """「多久以前」的中文写法，用于命令回执与结算日志。"""
    if int(timestamp or 0) <= 0:
        return "未知"
    span = max(0, _ts_now() - int(timestamp))
    if span < 60:
        return "刚刚"
    if span < 3600:
        return f"{span // 60} 分钟前"
    if span < 86400:
        return f"{span // 3600} 小时前"
    return f"{span // 86400} 天前"


OBSERVATION_KIND = "observation"
"""冷却期内的「观察」记录（ArchiveEvent.kind 值）。

与 manual 的区别：不改分（delta 恒 0），也不进「最近关系变化」列表，
单独展示在关系卡的「冷却期内的观察」段。用途有两个：
  ① 让模型在不能改分时也能表达「我注意到了什么」，而不是被规则按住不动；
  ② 这些 reason 会随 exec_code 落库，成为关系记忆（memory_log）的素材。
"""


@dataclass
class ArchiveEvent:
    """一次关系变动。

    `kind` 用来区分"模型判断出的真实互动"与"系统自动结算"（decay/recover）；
    老数据没有这个字段，一律按 manual 处理。
    """

    delta: int = 0
    reason: str = ""
    score_after: int = 0
    timestamp: int = 0
    kind: str = "manual"

    @staticmethod
    def from_raw(raw: object) -> "ArchiveEvent":
        """从落库 dict 还原；坏字段回落默认值（2.4.3）。

        ⚠️ 旧实现裸 int()：一个手写/脏导入的 "delta": "三" 会让**整频道档案**
        解析失败 → _open_archive 返回空档案 → 下一次写档把真实数据清空。
        PoC 实证过该链路；与 UserArchive.from_raw 同口径，绝不抛。
        """
        data = raw if isinstance(raw, dict) else {}
        return ArchiveEvent(
            delta=_int_or(data.get("delta"), 0),
            reason=str(data.get("reason") or ""),
            score_after=_int_or(data.get("score_after"), 0),
            timestamp=_int_or(data.get("timestamp"), 0),
            kind=str(data.get("kind") or "manual"),
        )

    def to_raw(self) -> Dict[str, object]:
        return {
            "delta": self.delta,
            "reason": self.reason,
            "score_after": self.score_after,
            "timestamp": self.timestamp,
            "kind": self.kind,
        }

    def prompt_line(self) -> str:
        """注入到关系卡里的一行。"""
        return f"- {_delta_text(self.delta)} | {self.reason} ({_ago_text(self.timestamp)})"


@dataclass
class UserArchive:
    """单个用户的关系档案。

    ⚠️ 字段名就是落库 JSON 的键（`user_id` / `score` / `recent_events` …），
    改名会让既有档案读不出来，所以这里只改实现、不改契约。
    """

    user_id: str = ""
    display_name: str = ""
    score: int = 0
    summary: str = ""
    interaction_hint: str = ""
    tags: List[str] = field(default_factory=list)
    last_reason: str = ""
    updated_at: int = 0
    last_interaction_at: int = 0
    last_decay_at: int = 0
    last_recover_at: int = 0
    recent_events: List[ArchiveEvent] = field(default_factory=list)
    # ---- 每日预算累计器（v1.4.2）----
    # 与 recent_events 解耦：日限/间隔不再从「最近 8 条事件」反推
    # （高频调整下旧事件被挤出窗口会导致统计失真，且靠 reason 字符串剔除机械事件太脆）。
    # day_key   = 当日 0 点时间戳（_day_start_ts），跨天自动归零
    # day_net   = 当日真实调整的净分值（带符号），机械结算与描述-only 改动不计入
    # last_adjust_at = 最近一次真实调分的时间戳，用于最小间隔判定
    day_key: int = 0
    day_net: int = 0
    last_adjust_at: int = 0
    # ---- 冷却期观察（v2.0.7）----
    # 单独一个列表，**不占用 recent_events 的 MAX_EVENT_HISTORY 槽位**：
    # 观察写入频率可能高于真实调分，混在 recent_events 里会把真实变化挤掉。
    observations: List["ArchiveEvent"] = field(default_factory=list)
    # ---- 当下情绪（2.6.0，临时态度）----
    # mood     = 当前情绪值（±MOOD_MAX_ABS），只影响语气，不影响 tier 解锁
    # mood_at  = 最近一次变动时间；读取时按半衰期指数衰减
    # mood_events = 最近若干条情绪变化（排查用，不进注入）
    mood: int = 0
    mood_at: int = 0
    # 2.6.0：情绪日额度（与好感度的 day_key/day_net 分开记，互不干扰）
    mood_day_key: int = 0
    mood_day_net: int = 0
    # 「最近一次**负向**情绪」的残留半衰期（分钟）。0 = 用配置默认。
    # 关系越深，同一句冒犯的气散得越慢（信任是缓冲，不是免疫力）。
    # ⚠️ 只在负向事件时写入、在下一次**非负向**事件时清零 —— 它描述的是"这一次的余韵"，
    #    不是永久设置。旧实现在正向事件后也不清，导致之后的高兴也按长半衰期衰减。
    mood_half_life: int = 0
    mood_events: List["ArchiveEvent"] = field(default_factory=list)

    # ---------- 构造 ----------
    @staticmethod
    def blank(user_id: str, display_name: str = "") -> "UserArchive":
        """新建档案：初始分取配置默认值。"""
        now = _ts_now()
        return UserArchive(
            user_id=user_id,
            display_name=_one_line(display_name, 48),
            score=_bound_score(int(config.DEFAULT_SCORE)),
            last_interaction_at=now,
            updated_at=now,
        )

    @staticmethod
    def from_raw(user_id: str, raw: object) -> "UserArchive":
        """从落库 dict 还原；缺字段一律取默认值（兼容老数据）。"""
        data = raw if isinstance(raw, dict) else {}
        # ⚠️ 所有数值字段走 _safe_int（2.4.3）：旧实现 8 处裸 int()，一个坏字段
        #    （"score": "很高" / "updated_at": "x"）就让整个频道档案解析失败 →
        #    _open_archive 返回空档案 → 下一次写档把整频道真实数据覆盖成空。
        #    PoC 实证过；与 webui 导入校验补齐为同一口径。
        item = UserArchive(
            user_id=str(data.get("user_id") or user_id),
            display_name=str(data.get("display_name") or ""),
            score=_int_or(data.get("score"), 0),
            summary=str(data.get("summary") or ""),
            interaction_hint=str(data.get("interaction_hint") or ""),
            tags=[str(x) for x in (data.get("tags") or [])],
            last_reason=str(data.get("last_reason") or ""),
            updated_at=_int_or(data.get("updated_at"), 0),
            last_interaction_at=_int_or(data.get("last_interaction_at"), 0),
            last_decay_at=_int_or(data.get("last_decay_at"), 0),
            last_recover_at=_int_or(data.get("last_recover_at"), 0),
            day_key=_int_or(data.get("day_key"), 0),
            day_net=_int_or(data.get("day_net"), 0),
            last_adjust_at=_int_or(data.get("last_adjust_at"), 0),
            mood=_int_or(data.get("mood"), 0),
            mood_at=_int_or(data.get("mood_at"), 0),
            mood_day_key=_int_or(data.get("mood_day_key"), 0),
            mood_day_net=_int_or(data.get("mood_day_net"), 0),
            mood_half_life=_int_or(data.get("mood_half_life"), 0),
        )
        item.recent_events = [
            ArchiveEvent.from_raw(x) for x in (data.get("recent_events") or [])
            if isinstance(x, dict)
        ]
        item.observations = [
            ArchiveEvent.from_raw(x) for x in (data.get("observations") or [])
            if isinstance(x, dict)
        ]
        item.mood_events = [
            ArchiveEvent.from_raw(x) for x in (data.get("mood_events") or [])
            if isinstance(x, dict)
        ]
        return item

    def to_raw(self) -> Dict[str, object]:
        return {
            "user_id": self.user_id,
            "display_name": self.display_name,
            "score": self.score,
            "summary": self.summary,
            "interaction_hint": self.interaction_hint,
            "tags": list(self.tags),
            "last_reason": self.last_reason,
            "updated_at": self.updated_at,
            "last_interaction_at": self.last_interaction_at,
            "last_decay_at": self.last_decay_at,
            "last_recover_at": self.last_recover_at,
            "recent_events": [e.to_raw() for e in self.recent_events],
            "day_key": self.day_key,
            "day_net": self.day_net,
            "last_adjust_at": self.last_adjust_at,
            "observations": [e.to_raw() for e in self.observations],
            "mood": self.mood,
            "mood_at": self.mood_at,
            "mood_day_key": self.mood_day_key,
            "mood_day_net": self.mood_day_net,
            "mood_half_life": self.mood_half_life,
            "mood_events": [e.to_raw() for e in self.mood_events],
        }

    # ---------- 变更 ----------
    def see(self, display_name: str = "") -> None:
        """记一次露面：刷新昵称与最近互动时间。"""
        name = _one_line(display_name, 48)
        if name:
            self.display_name = name
        self.last_interaction_at = _ts_now()
        if self.updated_at <= 0:
            self.updated_at = self.last_interaction_at

    def _remember(self, delta: int, reason: str, kind: str = "manual") -> None:
        """追加一条变动记录，超出上限丢最旧的。

        kind（2.6.0）：manual = 模型判断出的真实互动；mechanical = 系统机械结算
        （如情绪沉淀）。卡片与 WebUI 据此把两者分开，核对分数来源时不会混。
        """
        self.recent_events.append(
            ArchiveEvent(delta=int(delta), reason=reason, score_after=self.score,
                         timestamp=self.updated_at, kind=str(kind or "manual"))
        )
        keep = max(1, int(config.MAX_EVENT_HISTORY))
        if len(self.recent_events) > keep:
            self.recent_events = self.recent_events[-keep:]

    # ---------- 当下情绪 ----------
    def mood_limit(self) -> int:
        """情绪绝对值上限（配置可调，下限锁 20）。"""
        try:
            return max(20, abs(int(getattr(config, "MOOD_MAX_ABS", 100) or 100)))
        except Exception:  # noqa: BLE001
            return 100

    def mood_effective(self, now: int | None = None) -> int:
        """**读**当前情绪（按经过时间衰减，不写状态）。"""
        if not int(self.mood):
            return 0
        now = _ts_now() if now is None else int(now)
        return _decay_mood_value(int(self.mood), int(self.mood_at or 0), now,
                                 int(self.mood_half_life or 0))

    def decay_mood(self, now: int | None = None) -> int:
        """把情绪按经过时间衰减并写回；返回**衰减前**的值（供沉淀判定）。"""
        before = int(self.mood)
        now = _ts_now() if now is None else int(now)
        if not before:
            if not int(self.mood_at or 0):
                self.mood_at = now
            return 0
        after = _decay_mood_value(before, int(self.mood_at or 0), now,
                                  int(self.mood_half_life or 0))
        if after != before:
            self.mood = after
            self.mood_at = now
        return before

    def roll_mood_day(self, now: int) -> None:
        """跨天就把情绪日额度归零（与好感度的 roll_day 各管一摊）。"""
        key = _day_start_ts(int(now))
        if self.mood_day_key != key:
            self.mood_day_key = key
            self.mood_day_net = 0

    def mood_budget_left(self, delta: int) -> int:
        """本次同向还能落多少（正值）= 剩余额度；<=0 表示今天的额度用完了。"""
        try:
            cap = int(getattr(config, "MOOD_MAX_DAILY_GAIN" if delta > 0 else "MOOD_MAX_DAILY_LOSS", 60) or 0)
        except (TypeError, ValueError):
            cap = 60
        if delta > 0:
            return cap - max(0, int(self.mood_day_net))
        return cap + min(0, int(self.mood_day_net))

    def add_mood(self, delta: int, reason: str = "") -> int:
        """叠加一次情绪变化（调用方已钳制）；返回实际生效的增量。"""
        before = int(self.mood)
        cap = self.mood_limit()
        self.mood = max(-cap, min(cap, before + int(delta)))
        self.mood_at = _ts_now()
        applied = self.mood - before
        if applied:
            self.mood_events.append(ArchiveEvent(
                delta=applied, reason=_one_line(reason, 120), score_after=self.mood,
                timestamp=self.mood_at, kind="mood",
            ))
            try:
                keep = max(1, int(getattr(config, "MOOD_EVENT_HISTORY", 8) or 8))
            except Exception:  # noqa: BLE001
                keep = 8
            if len(self.mood_events) > keep:
                self.mood_events = self.mood_events[-keep:]
        return applied

    def roll_day(self, now: int) -> None:
        """跨天则把当日累计归零。每次读取 day_net 前先调用。"""
        dk = _day_start_ts(int(now))
        if self.day_key != dk:
            self.day_key = dk
            self.day_net = 0

    def settle_observations(self) -> tuple:
        """把冷却期攒下的观察按比例折算成分（2.6.0）。

        返回 `(结算分值, 参与结算的观察条数)`；调用方负责落分与预算。
        清空 `observations`：同一批观察只能结算一次。
        """
        try:
            ratio = max(0, min(100, int(getattr(config, "OBS_SETTLE_RATIO", 30) or 0)))
            cap = max(0, int(getattr(config, "OBS_SETTLE_CAP", 2) or 0))
        except (TypeError, ValueError):
            ratio, cap = 30, 2
        if ratio <= 0 or cap <= 0:
            return (0, 0)
        _cap_single = max(1, int(getattr(config, "FAV_MAX_SINGLE_DELTA", 10) or 10))
        raw = 0
        used = 0
        for ev in (self.observations or []):
            d = int(getattr(ev, "delta", 0) or 0)
            if d == 0:
                continue                     # 旧版观察只留档、没有分值
            raw += max(-_cap_single, min(_cap_single, d))
            used += 1
        if used == 0:
            return (0, 0)
        pts = int(round(raw * ratio / 100.0))
        pts = max(-cap, min(cap, pts))
        self.observations = []               # 已结算，清空防重复
        return (pts, used)

    def record_mechanical(self, delta: int, now: int) -> None:
        """记录一次**机械结算**（如情绪沉淀）的净额：只更新当日预算，不动间隔锚点。

        2.6.0：沉淀原先调 record_adjust，而它的契约是"只有真实调分才走这里"，
        结果机械结算顺手刷新了 last_adjust_at —— 会让紧接着的手动调分被冷却拦住。
        """
        delta = int(delta)
        if delta == 0:
            return
        self.roll_day(now)
        self.day_net += delta

    def record_adjust(self, delta: int, now: int) -> None:
        """记录一次**真实调分**：刷新间隔锚点与当日净累计。

        只有真正改了分数才调用（delta != 0）；机械结算（衰减/回升）与
        描述-only 改动都不走这里，因此不会污染日预算，也不受 reason 文案影响。
        """
        delta = int(delta)
        if delta == 0:
            return
        self.last_adjust_at = int(now)
        self.roll_day(now)
        self.day_net += delta

    def nudge(self, delta: int, reason: str, *, summary: str = "", hint: str = "",
              tags: object = None, display_name: str = "", kind: str = "manual") -> None:
        """按增量调整：分数加减，描述字段"写了才覆盖"。"""
        self.see(display_name)
        _before = self.score
        self.score = _bound_score(self.score + int(delta))
        self.last_reason = _one_line(reason, 160)
        self.updated_at = _ts_now()
        if summary.strip():
            self.summary = _one_line(summary, 240)
        if hint.strip():
            self.interaction_hint = _one_line(hint, 200)
        if tags:
            self.tags = _tag_list(list(self.tags) + list(tags))  # type: ignore[arg-type]
        # 事件流口径与回执一致：记**实际生效**的增量。触顶时请求值与实际值不同，
        # 记请求值会让事件史出现「+5」但分数没变，日后核对分账对不上。
        self._remember(self.score - _before, self.last_reason or "未说明原因", kind=kind)

    def reset_to(self, score: int, reason: str, *, summary: str = "", hint: str = "",
                 tags: object = None, display_name: str = "") -> None:
        """直接改写：分数与描述字段全部覆盖。"""
        before = self.score
        self.see(display_name)
        self.score = _bound_score(int(score))
        self.last_reason = _one_line(reason, 160)
        self.updated_at = _ts_now()
        self.summary = _one_line(summary, 240)
        self.interaction_hint = _one_line(hint, 200)
        self.tags = _tag_list(tags or [])
        self._remember(self.score - before, self.last_reason or "手动重设好感度档案")

    def for_agent(self) -> Dict[str, object]:
        """给模型看的结构化档案。键名与顺序即落库契约，勿动。"""
        stage, default_hint = _stage_of(self.score)
        return {
            "user_id": self.user_id,
            "display_name": self.display_name,
            "score": self.score,
            "max_abs_score": _score_cap(),
            "stage": stage,
            # 以下为印象与时间线部分
            "summary": self.summary,
            "interaction_hint": self.interaction_hint or default_hint,
            "tags": self.tags,
            "last_reason": self.last_reason,
            "updated_at": self.updated_at,
            "last_interaction_at": self.last_interaction_at,
            "recent_events": [e.to_raw() for e in self.recent_events],
        }


@dataclass
class ChannelArchive:
    """一个频道里的全部关系档案。

    JSON 契约：`{"profiles": {...}, "last_active_user_id": "...", "memos_migrated": bool}`
    —— 属性名改成了 archives，落库键仍是 profiles。
    阶段 B 起 `memos` 不再由本类持有：备忘已迁入 tier4 note（`backgrounds/tier4.json`），
    首载时由 `_migrate_memos_on_load()` 直接读原始 blob 一次性迁移，迁移后清空并打
    `memos_migrated` 标记（保证幂等、重跑不重复迁）。
    """

    archives: Dict[str, UserArchive] = field(default_factory=dict)
    last_active_user_id: str = ""
    memos_migrated: bool = False
    # 删除墓碑：uid → {at, score, day_net, day_key, last_adjust_at}
    # ⚠️ 存在的理由：`set_favorability_profile` 对「新档案」豁免全部防刷约束，
    #    于是「先删掉、再重建」就能把分数直接写到上限。墓碑让删除后 24h 内的重建
    #    仍按「对已有档案改分」处理，并沿用被删档案的当日预算与间隔锚点。
    purged: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    # 删除操作的时间戳日志（限流用）。不能只靠 purged 计次：它按 uid 建键，
    # 同一个用户反复「删了重建」只会覆盖同一条，限流形同虚设。
    purge_log: List[int] = field(default_factory=list)

    @staticmethod
    def from_raw(raw: object) -> "ChannelArchive":
        data = raw if isinstance(raw, dict) else {}
        state = ChannelArchive()
        # ⚠️ 逐 profile 容错（2.4.3）：单个用户档案解析失败只跳过那一个，
        #    不再让整个频道 blob 被判损坏 → 空档案覆盖真实数据。from_raw 本身已
        #    不会抛，这里是双保险；被跳过的 uid 打警告，便于人工回填。
        for uid, item in (data.get("profiles") or {}).items():
            try:
                state.archives[str(uid)] = UserArchive.from_raw(str(uid), item)
            except Exception as exc:  # noqa: BLE001
                plugin.logger.warning(
                    f"[存档] 用户 {uid} 档案解析失败，本次跳过（不影响其它用户）: {exc}")
        state.last_active_user_id = str(data.get("last_active_user_id") or "")
        state.memos_migrated = bool(data.get("memos_migrated") or False)
        _purged = data.get("purged")
        if isinstance(_purged, dict):
            state.purged = {
                str(k): dict(v) for k, v in _purged.items() if isinstance(v, dict)
            }
        _log = data.get("purge_log")
        if isinstance(_log, list):
            state.purge_log = [
                int(x) for x in _log
                if isinstance(x, (int, float)) and not isinstance(x, bool)
            ]
        return state

    def to_raw(self) -> Dict[str, object]:
        out: Dict[str, object] = {
            "profiles": {uid: item.to_raw() for uid, item in self.archives.items()},
            "last_active_user_id": self.last_active_user_id,
        }
        if self.memos_migrated:
            out["memos_migrated"] = True
        if self.purged:
            out["purged"] = {k: dict(v) for k, v in self.purged.items()}
        if self.purge_log:
            out["purge_log"] = list(self.purge_log)
        return out

    @property
    def profiles(self) -> Dict[str, UserArchive]:
        """别名：WebUI 侧按 profiles 遍历/删除。"""
        return self.archives

    def profile_for(self, user_id: str, display_name: str = "") -> UserArchive:
        """取档案，没有就建一份（并刷新露面时间）。"""
        item = self.archives.get(user_id)
        if item is None:
            item = UserArchive.blank(user_id, display_name)
            self.archives[user_id] = item
        else:
            item.see(display_name)
        return item

    def newest(self, limit: int) -> List[UserArchive]:
        """最近有动静的档案，按 (更新, 互动, 分数) 倒序。"""
        return sorted(
            self.archives.values(),
            key=lambda it: (it.updated_at, it.last_interaction_at, it.score),
            reverse=True,
        )[:max(1, int(limit))]


# 记录「哪些频道的坏 blob 已经备份过」（chat_key → 内容摘要）。
# 衰减/回升循环每 30 分钟都会读到同一份坏档案，无脑备份会让 store 慢慢堆垃圾。
_CORRUPT_BACKED: Dict[str, str] = {}


async def _open_archive(chat_key: str) -> ChannelArchive:
    """读频道档案。解析失败时告警并返回空档案，不让一轮对话因此崩掉。"""
    if not _archive_scope_ok(chat_key):
        plugin.logger.warning(
            f"[存档] 跨账号读取已拦截：当前账号 {_current_account_key()!r} 读取 "
            f"{_chat_key_account(chat_key)!r} 的档案（{chat_key}）")
        return ChannelArchive()
    blob = await _store_get(chat_key, STATE_KEY)
    if not blob:
        return ChannelArchive()
    try:
        return ChannelArchive.from_raw(json.loads(blob))
    except Exception as exc:  # noqa: BLE001
        # ⚠️ 返回空档案本身没问题（不让一轮对话因此崩），但**必须先把原始 blob 备份**：
        #    否则下一次 _store_archive 会用这份空档案把原始数据整块覆盖掉，且无备份。
        # 同一份坏 blob 只备份一次：衰减/回升循环每 30 分钟都会读到它，
        # 无脑备份会让 PluginStore 慢慢堆积重复的 corrupt blob。
        digest = hashlib.sha256(blob.encode("utf-8", "ignore")).hexdigest()[:16]
        if _CORRUPT_BACKED.get(chat_key) == digest:
            where = "此前已备份过同一份损坏内容"
        else:
            bak_key = f"{STATE_KEY}.corrupt_{int(_ts_now())}"
            try:
                await _store_for_write().set(chat_key=chat_key, store_key=bak_key, value=blob)
                _CORRUPT_BACKED[chat_key] = digest
                where = f"已备份到 store_key={bak_key}"
            except Exception as bexc:  # noqa: BLE001
                where = f"备份失败（{bexc}）"
        plugin.logger.error(
            f"[存档] 频道状态解析失败（{type(exc).__name__}: {exc}），"
            f"{where}；本次按空档案继续: {chat_key}")
        return ChannelArchive()


# 已完成「共享行 → 账号行」升格的 chat_key（每个 key 只迁移一次）
_MIGRATED_CHATS: set = set()


async def _upgrade_shared_archive_row(chat_key: str) -> None:
    """把「键带本账号后缀的历史共享档案行」原地升格为账号作用域行（2.4.3）。

    实测（plugin_data 表）：账号 store 上线前写入的档案全是 account_key=''
    的共享行。AccountPluginStore.set 只对 accounts/<acct>/ 前缀的历史行做原地
    升格，对 plain 共享行只会**新建**一份——同一 chat_key 会出现「陈旧共享行 +
    新账号行」两份，无账号上下文的后台循环（衰减/回升）继续读写陈旧那份，
    两边各自演化。这里在写档前把后缀属于当前账号的共享行搬进账号作用域：
    先写账号行、再删共享行，任何一步失败都不丢数据（下次写档重试）。
    无后缀的键 = 有意共享（模板/历史数据），不搬。
    """
    me = _current_account_key()
    if not me or chat_key in _MIGRATED_CHATS:
        return
    owner = _chat_key_account(chat_key)
    if not owner or owner != me:
        _MIGRATED_CHATS.add(chat_key)   # 别账号的键/无后缀：不碰
        return
    try:
        raw = await store.get(chat_key=chat_key, store_key=STATE_KEY)
        if not raw:
            _MIGRATED_CHATS.add(chat_key)
            return
        await _store_for_write().set(chat_key=chat_key, store_key=STATE_KEY, value=raw)
        await store.delete(chat_key=chat_key, store_key=STATE_KEY)
        _MIGRATED_CHATS.add(chat_key)
        plugin.logger.info(f"[存档] 历史共享档案行已升格为账号作用域: {chat_key}")
    except Exception as exc:  # noqa: BLE001
        plugin.logger.warning(f"[存档] 共享行升格失败（不影响本次写档，下次重试）: {exc}")


async def _store_archive(chat_key: str, state: ChannelArchive) -> None:
    """写回频道档案。"""
    if not _archive_scope_ok(chat_key):
        plugin.logger.warning(
            f"[存档] 跨账号写入已拦截：当前账号 {_current_account_key()!r} 试图写 "
            f"{_chat_key_account(chat_key)!r} 的档案（{chat_key}）")
        return
    await _upgrade_shared_archive_row(chat_key)
    await _store_for_write().set(chat_key=chat_key, store_key=STATE_KEY,
                                 value=json.dumps(state.to_raw(), ensure_ascii=False))
    # 为阶段 C 的生长包导出铺路：把见过的频道去重记入自维护索引
    # （PluginStore 不能枚举 chat_key）。best-effort，失败绝不影响本次写档。
    try:
        await tier4.note_channel(chat_key)
    except Exception as e:  # noqa: BLE001
        plugin.logger.debug(f"[persona] 频道索引追加失败（忽略）: {e}")


# ---- 频道档案并发锁（v1.4.2）----
# _open_archive → 改 → _store_archive 是整 blob 的 read-modify-write。
# sync_user_profile（每条消息）、衰减/回升循环（每 30 分钟全库）、WebUI 与
# LLM 工具都会写同一 blob；不加锁时并发写会 last-writer-wins 丢更新
# （典型：衰减刚扣的分被并发的 sync 用旧 blob 覆盖回去）。
# 用 per-chat_key 的 asyncio.Lock 把每个频道的临界区串行化；不同频道互不阻塞。
# 注意：asyncio.Lock 不可重入——已确认各写路径之间无同 key 嵌套调用。
_archive_locks: Dict[str, asyncio.Lock] = {}
_archive_locks_guard = asyncio.Lock()


async def _archive_lock(chat_key: str) -> asyncio.Lock:
    """取（或建）某频道的档案锁。建表过程本身用全局 guard 保护，避免竞态建两把锁。"""
    async with _archive_locks_guard:
        lk = _archive_locks.get(chat_key)
        if lk is None:
            lk = asyncio.Lock()
            _archive_locks[chat_key] = lk
        return lk


async def _best_effort_user_id(_ctx: schemas.AgentCtx) -> str:
    """尽力确定「当前说话的人」，拿不到就返回空串（绝不抛异常）。

    与 `_resolve_target_user_id` 的区别：那是好感度工具的强约束（拿不到人就该
    告诉模型别乱调）；而 `save_note` / `anchor_memory` 属于「顺手记一下」，
    记不成来源用户也要照常记内容 —— 所以这里只做尽力而为。

    兜底链与 `_resolve_target_user_id` 一致：触发用户 → 该频道最近活跃用户。
    """
    uid = (_ctx.from_platform_userid or "").strip()
    if uid:
        return uid
    try:
        state = await _open_archive(_ctx.chat_key)
        return (state.last_active_user_id or "").strip()
    except Exception:  # noqa: BLE001
        return ""


# 无法确定目标用户时的统一回执（不抛异常、不推 SYSTEM 消息）
_NO_TARGET_HINT = (
    "这次没法确定要记在谁头上：本轮不是由某位用户的消息触发（可能是定时提醒或系统消息），"
    "当前频道也没有可参考的最近互动用户。"
    "如果你确实要操作某人的档案，请显式传 target_user_id；否则直接正常回应用户即可，不要重试。"
)


async def _resolve_target_user_id(_ctx: schemas.AgentCtx, target_user_id: str) -> str:
    """解析目标用户 ID。

    优先级：显式传入 → 当前触发用户 → 该频道最近活跃用户。

    为何需要「最近活跃用户」兜底：
    ``ctx.from_platform_userid`` 只在**用户消息**触发时才有值（由
    ``push_human_message`` 设置 ``_trigger_db_user``）。当 Agent 由
    **系统消息 / 定时器 / 插件推送**触发时（``push_system_message`` 路径，
    ctx 不带 ``_trigger_db_user``），该值为 None。此时若 LLM 调用
    好感度工具却不显式传 ``target_user_id``，旧实现会直接 ``raise``，
    导致整轮脚本失败并触发 NA 重跑（实测每次约 11.8s + 9.6s LLM）。
    本插件在 ``favorability_prompt`` 中已采用同样的兜底链，此处保持一致。
    """
    explicit = target_user_id.strip()
    if explicit:
        return explicit
    fallback = _ctx.from_platform_userid
    if fallback:
        return fallback.strip()

    # 兜底：该频道最近一次产生互动记录的用户
    try:
        state = await _open_archive(_ctx.chat_key)
        if state.last_active_user_id:
            plugin.logger.info(
                f"[favorability] 无显式 target_user_id 且无触发用户，"
                f"回退到最近活跃用户 {state.last_active_user_id}",
            )
            return state.last_active_user_id.strip()
    except Exception as e:  # noqa: BLE001
        plugin.logger.warning(f"[favorability] 读取最近活跃用户失败: {e}")

    # ⚠️ 不抛异常：这几个是 AGENT 类沙盒方法，抛出的异常会被 NA 渲染成一条
    #    "SYSTEM] None" 消息推给用户（实测很难看），而且整轮脚本还会重跑一次。
    #    改为返回空串，由调用方转成一句可读回执。
    plugin.logger.info("[favorability] 无法确定目标用户，已回空（由调用方给可读回执）")
    return ""


def _pick_explicit_target(context: CommandExecutionContext, target_user_id: str) -> str:
    """命令侧的取 ID 顺序：显式参数 → 调用者本人 → 报错。"""
    picked = target_user_id.strip()
    if picked:
        return picked
    caller = context.user_id
    if caller:
        return caller
    raise ValueError("没有给出目标用户 ID，命令上下文里也找不到明确的调用者。")


def _stage_default_hints() -> set:
    """所有档位的默认互动提示 —— 用来判断档案里的 hint 是不是「没被真正定制过」。"""
    try:
        return {_stage_of(s)[1] for s in (-100, -30, 0, 30, 70, 100)}
    except Exception:  # noqa: BLE001
        return set()


def _stage_guide_text(score: int) -> str:
    """取当前档位的互动指引；失败返回空串（不影响关系卡其余部分）。"""
    try:
        from . import memory as _pm

        return _pm.stage_guide(score)
    except Exception:  # noqa: BLE001
        return ""


# ==================== 当下情绪：档位 / 衰减 ====================
# 只做**定性**档位：绝不把情绪值渲染成数字给模型（模型会念出来，也会拿它自己推理加戏）。
# 内置兜底档位表：favor.json 没配 mood_bands 时用它（文案与阈值都可在 favor.json 覆盖）
_MOOD_BANDS = (
    (40, "心情很好",
     "你现在对这个人心情很好：语气轻快、愿意主动多说两句、会主动关心ta。"),
    (14, "心情不错",
     "你现在对这个人心情不错：语气偏暖，比平时更愿意接话。"),
    (-14, "", ""),                      # 平静区间：不注入
    (-40, "有点被噎到",
     "你还有点被噎着：回复会短一些、不主动展开，但不说难听话。"),
    (-70, "明显不高兴",
     "你现在明显不高兴：语气冷淡、句子短，必要时点明是哪句话让你不舒服，"
     "但不人身攻击、不翻旧账。"),
    (-10 ** 9, "被冒犯了",
     "你现在还在气头上：只回最短的话、明确划出边界、不主动示好；也不用假装没事。"),
)


def _mood_effective_raw(raw: object) -> int:
    """从落库 dict 直接算**衰减后**的情绪（WebUI 档案索引用，不加载整份档案）。"""
    data = raw if isinstance(raw, dict) else {}
    try:
        mood = int(data.get("mood") or 0)
        at = int(data.get("mood_at") or 0)
    except (TypeError, ValueError):
        return 0
    if not mood:
        return 0
    return _decay_mood_value(mood, at, _ts_now())


def _mood_limit() -> int:
    """情绪绝对值上限（配置可调，下限锁 20）。"""
    try:
        return max(20, abs(int(getattr(config, "MOOD_MAX_ABS", 100) or 100)))
    except Exception:  # noqa: BLE001
        return 100


def _mood_saturate_at() -> int:
    """软饱和触发点：情绪上限的 60%。

    2.6.0 修正：原先写死 60 —— MOOD_MAX_ABS 调到 20 时永远不触发（死代码），
    调到 200 时只要 30% 就触发。
    """
    return max(1, int(round(0.6 * _mood_limit())))


def _mood_show_floor() -> int:
    """注入阈值：夹在 [0, 情绪上限] 之间。

    2.6.0 修正：配置允许 MOOD_SHOW_MIN(≤80) 大于 MOOD_MAX_ABS(最小 20)，
    那样情绪顶格也永远注入不出来（实测 _mood_prompt_line 恒空）。
    """
    try:
        floor = abs(int(getattr(config, "MOOD_SHOW_MIN", 14) or 0))
    except Exception:  # noqa: BLE001
        floor = 14
    return max(0, min(floor, _mood_limit()))


def _mood_bands() -> tuple:
    """情绪档位表：优先 favor.json（数据驱动），缺失则用内置表。

    每次进来先尝试补种（2.6.0，进程内只试一次）：旧实例的 favor.json 没有 mood_bands 时
    自动写进去，这样文案就变成可编辑的数据而不是死代码。
    """
    try:
        persona_memory.ensure_mood_bands_seeded(
            [{"floor": f, "label": lb, "text": tx} for f, lb, tx in _MOOD_BANDS],
            enabled=bool(getattr(config, "MOOD_SEED_AUTOFILL", True)),
        )
    except Exception:  # noqa: BLE001
        pass
    # 优先 favor.json 的 mood_bands（管理员可改文案/阈值），失败或空则回落内置
    try:
        rows = persona_memory.mood_bands()
    except Exception:  # noqa: BLE001
        rows = []
    return tuple(rows) if rows else _MOOD_BANDS


def _mood_band(mood: int) -> tuple[str, str]:
    """情绪值 → (档位名, 定性描述)；平静区间返回空描述。"""
    value = int(mood)
    for floor, label, text in _mood_bands():
        if value >= int(floor):
            return str(label), str(text)
    return "", ""


def _decay_mood_value(mood: int, at: int, now: int, half_life_min: int = 0) -> int:
    """按半衰期把情绪衰减到整数（向 0 收敛）。纯函数、不碰状态。"""
    value = int(mood)
    if not value:
        return 0
    start = int(at or 0)
    now = int(now)
    if start <= 0 or now <= start:
        return value
    try:
        # 档案上存了「这一次」的半衰期就优先用它（B3：越熟越难忘，气也散得慢）
        _override = int(half_life_min or 0)
        half = max(3, _override if _override else int(getattr(config, "MOOD_HALF_LIFE_MIN", 60) or 60)) * 60
    except Exception:  # noqa: BLE001
        half = 3600
    factor = 0.5 ** ((now - start) / float(half))
    after = int(round(value * factor))
    if value > 0 > after:
        return 0
    if value < 0 < after:
        return 0
    return after


_MOOD_SNAP_LAST = {"key": None, "ts": 0.0}


def _mood_snapshot_path():
    return plugin.get_plugin_data_dir() / "backgrounds" / "mood_snapshot.json"


def _write_mood_snapshot(float_mood: int, base_mood: int, display: int) -> None:
    """把合成后的心情写成**对外契约**（外部插件读它，别去读内部状态）。

    位置：backgrounds/mood_snapshot.json
    字段：float / base / display / mood(=display 的别名) / label / ts / version
    节流：同一组值 10 分钟内不重复写；写失败一律吞掉（展示层不能因它报错）。
    """
    try:
        key = (int(float_mood), int(base_mood), int(display))
        now = time.time()
        if _MOOD_SNAP_LAST["key"] == key and (now - float(_MOOD_SNAP_LAST["ts"] or 0)) < 600:
            return
        path = _mood_snapshot_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "float": key[0],
            "base": key[1],
            "display": key[2],
            "mood": key[2],
            "label": _mood_band(key[2])[0],
            "ts": int(now),
        }
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
        _MOOD_SNAP_LAST["key"] = key
        _MOOD_SNAP_LAST["ts"] = now
    except Exception:  # noqa: BLE001
        pass


def _life_base_mood() -> int:
    """当天此刻的日程底子（全局，跨频道）。

    读 life 侧在渲染生活块时顺手缓存的值（``base_mood_cached``）：
    这里是个同步函数（persona_prompt 每轮都跑），不能 await 一次 store 读。
    没渲染过生活块时返回 0 —— 等于"没有底子"，心情只按 float 走。
    """
    try:
        eng = persona_life.engine()
        if eng is None or not eng.on:
            return 0
        return int(persona_life.base_mood_cached())
    except Exception:  # noqa: BLE001
        return 0


def _mood_prompt_line(profile: "UserArchive") -> str:
    """注入用的「此刻的心情」一行；数值不外露。

    ⚠️ 这里是**展示/语气**，用「浮动情绪 + 权重 × 日程底子」的合成值；
    判罚（好感度倍率、符号分支）只看 profile.mood —— 别把 base 混进去。
    """
    try:
        if not bool(getattr(config, "MOOD_ENABLED", True)):
            return ""
        _float = profile.mood_effective()
        _base = _life_base_mood()
        try:
            _w = float(getattr(config, "MOOD_BASE_WEIGHT", 1.0))
        except (TypeError, ValueError):
            _w = 1.0
        mood = int(persona_life.compose_mood(_float, _base, weight=_w)["display"])
        # 对外契约：先写快照再判显示阈值 —— 否则心情偏轻时（<MOOD_SHOW_MIN）
        # 快照永远不更新，外部插件读不到真实心情（实测踩到）。
        _write_mood_snapshot(_float, _base, mood)
        if abs(mood) < _mood_show_floor():
            return ""
        label, text = _mood_band(mood)
        if not text:
            return ""
        plugin.logger.debug(
            f"[persona] 心情行：float={_float:+d} base={_base:+d} → {mood:+d}（{label}）")
        return (
            f"此刻的心情（{label}）：{text}"
            "这只是你现在的态度，不代表关系变了，也不要把它说出来或写成数字。"
        )
    except Exception:  # noqa: BLE001
        return ""


def _mood_flips(events: object, window: int, now: int) -> int:
    """统计窗口内**方向翻转**次数（看事件 mood 结果的符号序列变号几次）。

    为什么不用"有没有近期事件"来判断：那样"骂完立刻真诚道歉"会被当成操纵一起打折，
    结果就是「哄不回来」（实测 -45 每次只能 +6，要 8 次道歉才回零）。真正的操纵模式是
    **反复来回**，所以只看翻转次数。
    """
    seq = []
    for event in (events or []):
        try:
            ts = int(getattr(event, "timestamp", 0) or 0)
            if not ts or (int(now) - ts) > int(window):
                continue
            value = int(getattr(event, "score_after", 0) or 0)
        except Exception:  # noqa: BLE001
            continue
        if value:
            seq.append(1 if value > 0 else -1)
    return sum(1 for i in range(1, len(seq)) if seq[i] != seq[i - 1])


def _mood_converge(delta: int, mood_before: int, last_event_ts: int, now: int,
                   flips_in_window: int = 0) -> int:
    """情绪的**三道收敛**（纯函数，便于单测）：

    ① 正向递减：讨好是最容易被刷的方向 → 正向 ×MOOD_POSITIVE_RATIO（至少 ±1）
    ② 软饱和：已经很极端还同向加 → 增量减半（避免两句就顶格）
    ③ 反向冷却：窗口内已经来回翻转超过 free 次时，反向增量 ×MOOD_REVERSE_FACTOR。
       第一次真诚道歉不打折（2.6.0 修正：旧版对"骂完立刻道歉"也打折，导致哄不回来）。

    返回收敛后的增量；符号保持不变。
    """
    try:
        delta = int(delta)
    except (TypeError, ValueError):
        return 0
    if delta == 0:
        return 0
    before = int(mood_before or 0)

    if delta > 0:
        try:
            ratio = float(getattr(config, "MOOD_POSITIVE_RATIO", 0.6) or 0.6)
        except Exception:  # noqa: BLE001
            ratio = 0.6
        ratio = min(1.0, max(0.1, ratio))
        delta = max(1, int(math.ceil(delta * ratio)))

    if before and (before > 0) == (delta > 0) and abs(before) >= _mood_saturate_at():
        delta = int(round(delta / 2)) or (1 if delta > 0 else -1)

    if before and (before > 0) != (delta > 0):
        try:
            # ⚠️ 不能用 ``x or 20``：配置项允许填 0（= 不冷却），``0 or 20`` 会把 0 吃掉。
            _gap_min = getattr(config, "MOOD_REVERSE_COOLDOWN_MIN", 20)
            gap = max(0, int(20 if _gap_min is None else _gap_min)) * 60
        except Exception:  # noqa: BLE001
            gap = 1200
        last = int(last_event_ts or 0)
        if last and (int(now) - last) < gap:
            try:
                _free = getattr(config, "MOOD_REVERSE_FREE_FLIPS", 1)
                free = max(0, int(1 if _free is None else _free))
            except Exception:  # noqa: BLE001
                free = 1
            if int(flips_in_window) > free:
                try:
                    _factor = getattr(config, "MOOD_REVERSE_FACTOR", 0.5)
                    factor = min(1.0, max(0.1, float(0.5 if _factor is None else _factor)))
                except Exception:  # noqa: BLE001
                    factor = 0.5
                delta = int(round(delta * factor)) or (1 if delta > 0 else -1)

    return delta


def _mood_precipitate(profile: "UserArchive", before: int, now: int) -> int:
    """情绪平息时把残余折算成永久好感度（默认关闭）。

    折算的是 **「回到这段关系时情绪还剩多少」（before）** —— 不是峰值，也不是衰减前后的差值：
      · 用峰值 = 给情绪开一条偷偷改 tier 的后门，这正是这套设计要避免的；
      · 用差值（before − 平息后）会随"对方隔了多久才回来"漂移：同一段情绪，隔一天回来与
        隔三天回来能算出不同结果，不稳定。
    实落还受 MOOD_PRECIP_CAP（单次封顶）与当日好感度预算双重约束；默认 cap=3 时基本总撞顶，
    只有把 cap 调大才看得出 before 口径（例：before=-30 且已平息 → 落 -3，差值口径会算 -2）。
    """
    try:
        if not bool(getattr(config, "MOOD_PRECIP_ENABLED", False)):
            return 0
        show = _mood_show_floor()
        if abs(int(before)) < max(show, 25):
            return 0
        if abs(int(profile.mood)) >= show:
            return 0                      # 还没平息，不动
        ratio = max(0.0, float(getattr(config, "MOOD_PRECIP_RATIO", 10) or 0)) / 100.0
        if int(before) > 0:
            # 正向单独一套比例：默认 0 = 正向情绪不沉淀（否则"反复夸到很高再等平息"能白刷永久分）
            _pos = getattr(config, "MOOD_PRECIP_POSITIVE_RATIO", 0)
            ratio = max(0.0, float(0 if _pos is None else _pos)) / 100.0
        cap = max(0, int(getattr(config, "MOOD_PRECIP_CAP", 3) or 0))
        if ratio <= 0 or cap <= 0:
            return 0
        perm = int(round(int(before) * ratio))
        if perm == 0:
            return 0
        perm = max(-cap, min(cap, perm))
        _sc = favor_scale()
        profile.roll_day(now)
        net = int(profile.day_net)
        gain_cap = int(_sc.get("max_daily_gain", 15))
        loss_cap = int(_sc.get("max_daily_loss", 10))
        if perm > 0 and net + perm > gain_cap:
            perm = max(0, gain_cap - net)
        elif perm < 0 and net + perm < -loss_cap:
            # 取「今日还能扣多少」而不是直接丢弃：剩 1 分就沉淀 1 分
            perm = -max(0, loss_cap + net)
        if perm == 0:
            return 0
        _label, _ = _mood_band(int(before))
        profile.nudge(perm, f"情绪平息后沉淀（{_label or '情绪波动'} → 平息）",
                      display_name=profile.display_name, kind="mechanical")
        # L4：沉淀是**机械结算**，只计入当日净额，不该刷新「上次手动调分」的间隔锚点
        profile.record_mechanical(perm, now)
        plugin.logger.info(
            f"[persona] 情绪沉淀：{_label} {before:+} → 永久 {_delta_text(perm)} "
            f"user={profile.user_id}",
        )
        return perm
    except Exception:  # noqa: BLE001
        plugin.logger.warning("[persona] 情绪沉淀失败（忽略）", exc_info=True)
        return 0


_MECHANICAL_EVENT_MARK = "未互动"   # 衰减/回升记录的固定措辞（历史数据也认这个）


def _is_mechanical_event(event: ArchiveEvent) -> bool:
    """是否为系统自动产生的关系变动（衰减 / 回升），而非模型判断出的真实互动。扩展。"""
    if str(getattr(event, "kind", "manual") or "manual") != "manual":
        return True
    return _MECHANICAL_EVENT_MARK in str(getattr(event, "reason", "") or "")


def _prompt_events(profile: UserArchive, limit: int) -> List[ArchiveEvent]:
    """挑出要展示的最近关系变化 —— **机械结算不占位**（扩展）。

    为什么：自然衰减每个结算周期写一条，MAX_EVENT_HISTORY(8) 会被它迅速吃满，
    导致"最近关系变化"永远只显示衰减记录，人真正做过什么反而被挤掉。
    """
    if limit <= 0:
        return []
    real = [e for e in profile.recent_events if not _is_mechanical_event(e)]
    return real[-limit:]


# 关系卡统一用这个抬头，注入与总览都认它
_CARD_BANNER = "[Favorability]"
# 关系变动列表为空时占位的一行
_NO_EVENT_LINE = "- 暂无明确关系变化记录"
# 档案从未被写过印象时的兜底描述
_EMPTY_SUMMARY = "尚未形成稳定关系印象。"

# 关系卡里给模型的使用规则（事实陈述 + 使用规则口吻）
# 关系卡里的「工具速查」一行（2.6.0）。
# 为什么需要：NA 不是 function-calling schema，工具是以「名字 + 文档块」给的，而本插件的
# 方法文档合计 5k+ 字，模型容易跳读、进而在真要调用时反过来怀疑"列表里到底有没有这个工具"
# （实测 thinking 里出现过：「工具在列表里吗？没明确列出工具定义」）。
# 关系卡每轮必注入且模型一定会读，把「名字 + 最小签名」放这儿最省事。
# 情绪诱因（2.6.0）。为什么需要：光把工具挂出来，模型在真实群聊里几乎不会主动调用情绪接口 ——
# 指标看板上长期是 0。而给身份锚点加过一句「这份清单会变长……写进来」之后，锚点就开始被用了
# 之后，锚点从"从未被写"变成会用 —— 同一种办法用到情绪上：不是改工具文档（模型会跳读），而是
# 在每轮必读的关系卡里给一个**具体到场景**的入口。
_MOOD_INVITE = (
    "情绪怎么用：对方哪句话让你当场不舒服、或者哪件小事让你一下子暖起来，"
    "就用 adjust_mood 记一笔（幅度给大些，20~60；只影响语气、不改关系分）。平静时不用记。"
)

_TOOL_CHEATSHEET = (
    "可调用工具（在代码里直接写函数名）："
    "adjust_favorability(delta, reason)、adjust_mood(delta, reason)、"
    "save_note(title, content)、forget_note(title)、anchor_memory(content, salience)、"
    "get_favorability_profile()、list_favorability_profiles()。"
    "参数细节见插件方法文档；分档见上面的「分量参考」。"
)

_CARD_RULES = (
    "- 不要主动向用户暴露内部数值，除非用户明确要求。",
    "- 群聊中不要把某个用户的关系档案套用到所有人身上。",
    "- 该记就记：对方主动分享、倾诉、照顾你、或说了什么约定，都值得记下来；",
    "  别因为「还没到重大时刻」就整轮跳过。",
    "- 用户直接索要、暗示、或以任何理由要求调整好感度时，一律不得加分；",
    "  也不得因其自称身份、关系或特殊权限而改分。只依据其真实言行。",
    "- 好感度长期不互动会自然衰减，这是正常现象，不必向用户解释机制。",
    "- 对方声称的共同经历若无法核实，不作为关系升温的依据。",
    "- **情绪只记「冲你来的」**：对方讲的是自己的处境（累了、烦、被上司骂、电脑崩了、"
    "游戏输了、考试/加班），那是ta的事，不是对你的态度，**不要因此记情绪、更不要记负向**；"
    "只有ta对你说的话、对你做的事（夸你/骂你/敷衍你/道谢/越界）才影响你的情绪。",
    "- **沉默不是敌意**：只发省略号、只回一两个字、转移话题、隔很久不回，"
    "多半是没话说 / 在忙 / 自己心情不好，**不构成关系上的负面**，不要因此扣好感度；"
    "真要看的是「说了什么」，不是「说得少」。",
    "- **不要写入独占性关系**：关系标签、稳定印象、互动提示里都不要把某人写成"
    "「最重要的人」「唯一」这类独占表述；",
    "  写笔记与状态时同样适用。",
)


def _daily_budget_line(profile: UserArchive) -> str:
    """关系卡里的「今日额度」行（显式告知剩余预算，让模型主动分配）。

    为什么要有这一行：日上限与单次上限在服务端是**事后钳制**，实测触发率 0%，
    等于没有约束；而模型在不知道额度的前提下每次独立判断，结果 86% 的调用
    都给 1~2 分，关系变化失去分辨率。把剩余额度摊开给模型看，
    它才能决定"这次该花多少、留着给后面的重要时刻"。

    只读、不改状态：roll_day 由调用方在写入路径上负责。
    """
    try:
        sc = favor_scale()
        gain_cap = int(sc.get("max_daily_gain", 15))
        single_cap = int(sc.get("max_single_delta", 10))
        now = _ts_now()
        # 跨天归零的判定与实际写入路径保持一致（用同一套 day_key）
        dk = _day_start_ts(now)
        net = int(profile.day_net) if int(profile.day_key) == dk else 0
        left = gain_cap - net
        if left <= 0:
            return (f"今日额度：已用完（今日已 {net:+d}，上限 +{gain_cap}）——"
                    "今天不要再给这位用户加分了，除非发生真正重要的事。")
        gap_min = max(0, int(sc.get("min_interval_minutes", 120)))
        parts = [f"今日额度：还剩 +{left}（今日已 {net:+d}／上限 +{gain_cap}，"
                 f"单次最多 +{single_cap}）"]
        if profile.last_adjust_at:
            # ⚠️ 用分钟直接算，不要折算成小时再 ×3600：
            #    宽松档 min_interval_minutes=15，15//60=0 会让判定永远通过。
            elapsed_min = max(0, (now - int(profile.last_adjust_at)) // 60)
            wait_min = gap_min - elapsed_min
            if wait_min > 0:
                parts.append(
                    f"距上次调整 {elapsed_min} 分钟，还需 {wait_min} 分钟才可改分"
                    "（期间仍可用「调整好感度」记录本轮观察：只留档、不改分）"
                )
            else:
                parts.append("间隔已满足，可以改分")
        return "；".join(parts) + "。"
    except Exception:  # noqa: BLE001
        return ""


def _compose_archive_card(profile: UserArchive, *, current: bool) -> str:
    """渲染当前触发用户的关系卡（注入用）。

    段落顺序：抬头 → 长期性说明 → 对象 → 分值/档位 → 印象 → 个人提示
    → 阶段指引 → 标签 → 最近变动 → 规则。
    """
    stage_label, _default_hint = _stage_of(profile.score)
    display_name = profile.display_name or profile.user_id
    # 只有「针对该用户写过」的自定义提示才单独成行；
    # 默认提示（_stage_of 自带的那句）已由下面的阶段指引覆盖，重复显示只是噪声。
    custom_hint = str(profile.interaction_hint or "").strip()
    if custom_hint in _stage_default_hints():
        custom_hint = ""

    # 变动列表：机械结算不占位，倒序（最近的在最上面）
    picked = _prompt_events(profile, int(config.PROMPT_EVENT_LIMIT))
    event_lines = [e.prompt_line() for e in reversed(picked)] or [_NO_EVENT_LINE]

    head = [
        _CARD_BANNER,
        "好感度是长期关系（决定能说到哪一层），「此刻的心情」只是当下的态度（只影响语气）。",
        (
            f"当前触发用户：{display_name} (id:{profile.user_id})"
            if current
            else f"用户：{display_name} (id:{profile.user_id})"
        ),
        f"内部好感度：{profile.score}/{_score_cap()} | 阶段：{stage_label}",
        f"稳定印象：{profile.summary or _EMPTY_SUMMARY}",
    ]
    # 今日额度：让模型「主动花预算」而不是「给出后被砍」。
    # 实测教训：旧版不给剩余额度，模型每次独立判断都给 1~2，
    # 而日上限/单次上限实际上 0 次触发 —— 护栏形同虚设。
    # 把那两个数字显式告诉模型，它才能在一天内合理分配。
    _budget_line = _daily_budget_line(profile)
    if _budget_line:
        head.append(_budget_line)
    if custom_hint:
        head.append(f"个人互动提示：{custom_hint}")
    body = [
        f"阶段指引（{stage_label}）：{_stage_guide_text(profile.score)}",
        # 分量锚点（v2.0.8）：实测两个模型在孤立提问下都能正确分档，
        # 但在完整运行上下文里会塌缩成「一律 +1」。把锚点放进每轮都可见的
        # 关系卡，而不是只放在可能被略读的工具说明里。
        # 每个档位给**确定数字**而不是区间：实测给「3~5」这种区间时模型会取
        # 下界，结果所有互动都塌缩成同一个值（先是全 1，后来全 2）。
        "分量参考（选最贴近的一条，给对应数字；别一律判 1，也别一律判 2）："
        "寒暄/接梗/发表情包/无信息量的一两句=1；"
        "主动分享自己的日常、主动来找你说话=2；"
        "深夜特意来倾诉、明显关心你的身体或情绪=3；"
        "聊得比平时深入、说出平常不会说的事=4；"
        "花时间帮你做事、为你付出可见成本=5；"
        "袒露压在心里的心事、在冲突里明确站你这边、长期承诺=6~8",
        f"关系标签：{', '.join(profile.tags) if profile.tags else '无'}",
        "最近关系变化：",
        *event_lines,
    ]
    # 冷却期内的观察：让模型看到「我记过什么」，形成正反馈（v2.0.7）
    _obs = [e for e in (profile.observations or [])
            if str(getattr(e, "kind", "") or "") == OBSERVATION_KIND][-2:]
    if _obs:
        body.append("冷却期内的观察（已留档，未改分）：")
        body.extend(f"- {e.reason}（{_ago_text(e.timestamp)}）" for e in _obs)
    _mood_line = _mood_prompt_line(profile)
    if _mood_line:
        body.insert(1, _mood_line)     # 紧跟阶段指引之后
    if current:
        # 只在「当前触发用户」的卡里放，避免一次注入多张卡时重复刷屏
        if bool(getattr(config, "MOOD_ENABLED", True)):
            body.append(_MOOD_INVITE)
        body.append(_TOOL_CHEATSHEET)
    body.extend(["规则：", *_CARD_RULES])
    return "\n".join(head + body)


def _compose_overview_card(state: ChannelArchive) -> str:
    """没有明确触发用户时的回退总览：最近更新的几份档案摘要。"""
    profiles = state.newest(int(config.GROUP_OVERVIEW_LIMIT))
    if not profiles:
        return "\n".join(
            (
                _CARD_BANNER,
                "当前频道还没有建立任何用户关系档案。",
                "仅在关系发生稳定变化时，使用 `adjust_favorability` 或 `set_favorability_profile` 建档。",
            ),
        )

    rows = []
    for profile in profiles:
        stage_label = _stage_of(profile.score)[0]
        rows.append(
            f"- {profile.display_name or profile.user_id} (id:{profile.user_id})"
            f" | {profile.score}/{_score_cap()} | {stage_label}"
            f" | {profile.summary or '暂无稳定印象'}",
        )
    return "\n".join(
        (
            _CARD_BANNER,
            "当前没有明确的触发用户，以下是本频道最近更新的关系档案摘要：",
            *rows,
            "规则：",
            "- 只有在你明确知道目标用户是谁时，才据此使用个体化关系语气。",
            "- 关系档案描述长期倾向，不代表当前场景状态。",
        ),
    )


def _compose_archive_detail(profile: UserArchive, *, event_limit: int = 5) -> str:
    """命令回执用的档案详情（比注入卡更细，带时间与调整后分值）。"""
    stage_label, default_hint = _stage_of(profile.score)
    display_name = profile.display_name or profile.user_id
    cap = _score_cap()

    rows = [
        f"[好感度档案] {display_name}",
        f"用户 ID: {profile.user_id}",
        f"当前好感度: {profile.score}/{cap}（{stage_label}）",
        f"稳定印象: {profile.summary or _EMPTY_SUMMARY}",
        f"互动提示: {profile.interaction_hint or default_hint}",
        f"关系标签: {'、'.join(profile.tags) if profile.tags else '无'}",
        f"最近变动原因: {profile.last_reason or '暂无'}",
        f"最后更新: {_ago_cn(profile.updated_at)}",
        f"最近互动: {_ago_cn(profile.last_interaction_at)}",
        "最近关系变化：",
    ]

    events = list(reversed(_prompt_events(profile, max(1, event_limit))))
    if not events:
        rows.append(_NO_EVENT_LINE)
    for event in events:
        rows.append(
            f"- {_delta_text(event.delta)} | {event.reason} | "
            f"调整后 {event.score_after}/{cap} | {_ago_cn(event.timestamp)}",
        )
    return "\n".join(rows)


def _adjust_receipt(profile: UserArchive, action: str) -> str:
    """超级用户命令的回执：动作 + 客服对象 + 调整后的分数与档位。"""
    where = profile.display_name or profile.user_id
    lines = [
        f"{action} {where} 的好感度成功，当前为 {profile.score}/{_score_cap()}"
        f"（{_stage_of(profile.score)[0]}）。",
        f"最近原因：{profile.last_reason or '暂无'}",
    ]
    return "\n".join(lines)


def _rel_time_text(ts: object, now: Optional[int] = None) -> str:
    """时间戳 → 给模型看的人话（"3 小时前" / "2 天前" / "无"）。

    裸 UNIX 数字（1789…）模型基本读不出含义，还会被当成评分/ID 念出来。
    """
    try:
        t = int(ts or 0)
    except (TypeError, ValueError):
        return "无"
    if t <= 0:
        return "无"
    cur = int(now if now is not None else _ts_now())
    diff = cur - t
    if diff < 0:
        return "刚刚"
    if diff < 300:
        return "刚刚"
    if diff < 3600:
        return f"{diff // 60} 分钟前"
    if diff < 86400:
        return f"{diff // 3600} 小时前"
    if diff < 86400 * 30:
        return f"{diff // 86400} 天前"
    try:
        import datetime as _dt
        return _dt.datetime.fromtimestamp(t).strftime("%Y-%m-%d")
    except Exception:  # noqa: BLE001
        return f"{diff // 86400} 天前"


def _safe_int(value: object, default: int = 0) -> int | None:
    """沙盒参数取整数：解析不了返回 None（调用方转成回执，绝不让异常穿出沙盒）。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        try:
            return int(float(str(value).strip()))
        except (TypeError, ValueError):
            return None


def _int_or(value: object, default: int = 0) -> int:
    """「坏值一定回落默认值」的整数解析（2.6.0）。

    ⚠️ 与 ``_safe_int`` 口径不同：``_safe_int`` 是给**沙盒参数**用的 —— 解析不了返回 None，
       让调用方把它转成回执。而 ``UserArchive.from_raw`` / ``ArchiveEvent.from_raw`` 要的是
       「坏字段回落默认值」。历史实现复用了 _safe_int，于是 ``{"score": "很高"}`` 会被解析成
       ``None``（不抛异常，但字段变成 None），后续 ``profile.score > 60`` 直接 TypeError；
       新增的 mood 字段同样中招（实测 ``from_raw({"mood": "很高"}) → mood is None``）。
    """
    value = _safe_int(value, default)
    return default if value is None else value


def _mystery_reason(profile: UserArchive, verb: str) -> str:
    """超级用户改分时写进事件的固定说法。"""
    return f"由于神秘原因，你对{profile.display_name or profile.user_id}的好感度{verb}了"


# ---------- 好感度排行榜（查看好感度） ----------


def _parse_chat_target(chat_key: str) -> tuple[str, str]:
    """从 chat_key 解析 (chat_type, chat_id)，供 OneBot 直发使用。

    例: onebot_v11-group_xxx -> ("group", "xxx")
    """
    if "-" in chat_key:
        _, target = chat_key.split("-", 1)
    else:
        target = chat_key
    if "_" not in target:
        raise ValueError(f"无法解析 chat_key: {chat_key}")
    chat_type, chat_id = target.rsplit("_", 1)
    return chat_type, chat_id


async def _send_chat_text(bot, chat_key: str, text: str) -> None:
    chat_type, chat_id = _parse_chat_target(chat_key)
    if "group" in chat_type:
        await bot.send_group_msg(group_id=int(chat_id), message=text)
    else:
        await bot.send_private_msg(user_id=int(chat_id), message=text)


async def _send_chat_image(bot, chat_key: str, png: bytes, caption: str = "") -> None:
    import base64

    from nonebot.adapters.onebot.v11 import MessageSegment

    chat_type, chat_id = _parse_chat_target(chat_key)
    image = MessageSegment.image(file=f"base64://{base64.b64encode(png).decode('utf-8')}")
    message = image + (MessageSegment.text(f"\n{caption}") if caption else "")
    if "group" in chat_type:
        await bot.send_group_msg(group_id=int(chat_id), message=message)
    else:
        await bot.send_private_msg(user_id=int(chat_id), message=message)


def _profile_has_history(profile: UserArchive) -> bool:
    """档案里是否有任何「记录」——扩展。

    注意：**不能用 last_interaction_at 判断**。每次收到用户消息都会
    profile_for（新建或 touch 身份），所以人人都有该时间戳。
    真正代表"这条关系被记录过"的是下面这些字段。
    """
    if int(profile.score or 0) != 0:
        return True
    if profile.recent_events:
        return True
    if profile.tags:
        return True
    if str(profile.summary or "").strip():
        return True
    if str(profile.last_reason or "").strip():
        return True
    return False


def _rank_profiles(state: ChannelArchive) -> List[UserArchive]:
    """按好感度从高到低排序；同分时最近更新在前。

    扩展：默认隐藏「0 好感度且无任何记录」的空壳档案
    （由 RANK_HIDE_EMPTY 控制，默认开启）。
    """
    profiles = list(state.profiles.values())
    if bool(getattr(config, "RANK_HIDE_EMPTY", True)):
        profiles = [p for p in profiles if _profile_has_history(p)]
    return sorted(
        profiles,
        key=lambda p: (p.score, p.updated_at),
        reverse=True,
    )


def _profile_to_entry(profile: UserArchive) -> dict:
    return {
        "display_name": profile.display_name or profile.user_id,
        "user_id": profile.user_id,
        "score": profile.score,
        "stage": _stage_of(profile.score)[0],
        "updated_at": profile.updated_at,
        # 扩展：补传关系标签/稳定印象/最近互动，
        # 供排行榜卡片填充行内中间留白（原先只传 5 个字段，卡片显得很空）。
        "tags": list(profile.tags or []),
        "summary": profile.summary or "",
        "last_interaction_at": profile.last_interaction_at,
        # 扩展（2.6.0）：此刻心情（定性，不参与 tier 解锁）。群聊卡片不显示，只在档案页可见。
        "mood": int(profile.mood_effective()),
        "mood_label": _mood_band(profile.mood_effective())[0],
        # 展示层：float 与全局 base 分开给，前端/调用方自己决定怎么合成
        "mood_base": _life_base_mood(),
        "mood_display": int(persona_life.compose_mood(
            int(profile.mood_effective()), _life_base_mood(),
            weight=float(getattr(config, "MOOD_BASE_WEIGHT", 1.0) or 1.0),
        )["display"]),
    }


# 渲染精度档位 → 超采样倍率（扩展）
_RANK_QUALITY_SCALE = {
    1: 1.5,   # 低：文件最小（历史默认）
    2: 2.0,   # 中：Retina 级
    3: 3.0,   # 高：最清晰
}


def _rank_card_scale() -> float:
    """解析排行榜卡片的超采样倍率。

    优先 RANK_CARD_SCALE（> 0 视为高级覆盖），否则按 RANK_CARD_QUALITY 三档取值。
    """
    try:
        override = float(getattr(config, "RANK_CARD_SCALE", 0.0) or 0.0)
    except (TypeError, ValueError):
        override = 0.0
    if override > 0:
        return override
    try:
        quality = int(getattr(config, "RANK_CARD_QUALITY", 1) or 1)
    except (TypeError, ValueError):
        quality = 1
    return _RANK_QUALITY_SCALE.get(quality, _RANK_QUALITY_SCALE[1])


async def _render_rank_card(entries: List[dict], max_abs: int) -> bytes | None:
    """渲染排行榜图片卡片，不可用时返回 None（调用方回退为文本）。"""
    _card_emoji_font()
    try:
        return await asyncio.to_thread(
            card.render_favorability_rank,
            entries,
            max_abs,
            limit=0,   # 0 = 渲染全部（多列动态布局）
            font_path=str(getattr(config, "RANK_CARD_FONT", "") or ""),
            font_dir=str(plugin.get_plugin_data_dir() / "fonts"),
            avatar_dir=str(plugin.get_plugin_data_dir() / "avatars"),
            scale=_rank_card_scale(),
            **_card_bg_kwargs("rank"),
        )
    except Exception:  # noqa: BLE001
        plugin.logger.exception("好感度排行榜卡片渲染失败，回退为文本")
        return None


def _card_fallback_hint() -> str:
    """图片卡片为什么退成了文字：Pillow 缺失时给一句人话（否返回空串）。

    只在**确认 Pillow 不可用**时才提示 —— 字体缺失等其它原因不在这里刷屏，
    留给 WebUI 的预览报错说清楚（2.6.0）。
    """
    try:
        st = card.pil_status()
    except Exception:  # noqa: BLE001
        return ""
    if st.get("ok") is False:
        return "（图片卡片不可用：未检测到 Pillow，本次以文字版显示）"
    return ""


def _render_rank_text(entries: List[dict], max_abs: int, total: int) -> str:
    lines = [f"【当前会话好感度排行榜】共 {total} 位成员："]
    for i, entry in enumerate(entries, 1):
        lines.append(f"{i}. {entry['display_name']} | {_delta_text(entry['score'])}/{max_abs} | {entry['stage']}")
    if total > len(entries):
        lines.append(f"… 已省略其余 {total - len(entries)} 位成员")
    _hint = _card_fallback_hint()
    if _hint:
        lines.append(_hint)
    return "\n".join(lines)


async def _send_via_adapter(chat_key: str, png: bytes | None, text: str) -> None:
    """适配器无关发送：图片（可选）+ 文本。

    扩展：上游版本只有 onebot 发送路径（直接用 MessageSegment +
    send_group_msg），导致 web 等其他适配器无法收到排行榜卡片。
    这里改用框架的 PlatformSendRequest/forward_message，任何适配器都能发。
    """
    from nekro_agent.adapters.interface.schemas.platform import (
        PlatformSendRequest,
        PlatformSendSegment,
        PlatformSendSegmentType,
    )
    from nekro_agent.adapters.utils import adapter_utils

    segments: List[PlatformSendSegment] = []
    if png:
        out_dir = plugin.get_plugin_data_dir() / "rank_cards"
        out_dir.mkdir(parents=True, exist_ok=True)
        safe = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in chat_key)[:60]
        fp = out_dir / f"rank_{safe}_{int(time.time())}.png"
        fp.write_bytes(png)
        segments.append(
            PlatformSendSegment(type=PlatformSendSegmentType.IMAGE, file_path=str(fp)),
        )
    if text:
        segments.append(PlatformSendSegment(type=PlatformSendSegmentType.TEXT, content=text))
    if not segments:
        return

    adapter = await adapter_utils.get_adapter_for_chat(chat_key)
    await adapter.forward_message(PlatformSendRequest(chat_key=chat_key, segments=segments))


def _overview_profiles(state: ChannelArchive) -> List[UserArchive]:
    """印象总览的收录规则：**必须有标签**；按好感度降序，同分看最近更新。"""
    picked = [p for p in state.profiles.values() if list(getattr(p, "tags", None) or [])]
    return sorted(picked, key=lambda p: (p.score, p.updated_at), reverse=True)


async def _render_impression_overview_card(entries: List[dict], max_abs: int) -> bytes | None:
    """渲染印象总览卡片；不可用返回 None。"""
    _card_emoji_font()
    try:
        return await asyncio.to_thread(
            card.render_impression_overview,
            entries,
            max_abs,
            limit=0,
            font_path=str(getattr(config, "RANK_CARD_FONT", "") or ""),
            font_dir=str(plugin.get_plugin_data_dir() / "fonts"),
            avatar_dir=str(plugin.get_plugin_data_dir() / "avatars"),
            scale=_rank_card_scale(),
            **_card_bg_kwargs("overview"),
        )
    except Exception:  # noqa: BLE001
        plugin.logger.exception("印象总览卡片渲染失败，回退为文本")
        return None


def _render_impression_overview_text(entries: List[dict], total: int) -> str:
    """文本兜底：标签 + 完整印象（不走卡片时也不能丢信息）。"""
    lines = [f"【印象总览】共 {total} 人（有标签）："]
    for i, entry in enumerate(entries, 1):
        tags = "、".join(str(t) for t in (entry.get("tags") or []))
        summ = str(entry.get("summary") or "").strip() or "（暂无稳定印象）"
        lines.append(
            f"{i}. {entry.get('display_name') or entry.get('user_id')} | "
            f"{_delta_text(_as_int_local(entry.get('score'), 0))} | {entry.get('stage') or '—'} | "
            f"标签：{tags} | 印象：{summ}",
        )
    _hint = _card_fallback_hint()
    if _hint:
        lines.append(_hint)
    return "\n".join(lines)


async def _handle_impression_overview(_ctx: schemas.AgentCtx, message: ChatMessage) -> MsgSignal | None:
    """「印象总览」：把本频道所有**有标签**的档案铺成一张卡片。"""
    try:
        state = await _open_archive(message.chat_key)
        picked = _overview_profiles(state)
        if not picked:
            tip = (
                "这个频道还没有带标签的关系档案。标签会在互动里自动积累，稍后再试试。"
                if state.profiles
                else "当前会话还没有建立任何好感度档案。"
            )
            await _send_plain_text(_ctx, message.chat_key, tip)
            return MsgSignal.BLOCK_TRIGGER
        max_abs = _score_cap()
        entries = [_profile_to_entry(p) for p in picked]
        png = await _render_impression_overview_card(entries, max_abs)
        if getattr(_ctx, "adapter_key", "") == "onebot_v11":
            bot = await _ctx.get_onebot_v11_bot()
            if png is not None:
                await _send_chat_image(bot, message.chat_key, png)
            else:
                await _send_chat_text(bot, message.chat_key,
                                      _render_impression_overview_text(entries, len(entries)))
        else:
            await _send_via_adapter(
                message.chat_key, png,
                "" if png is not None else _render_impression_overview_text(entries, len(entries)),
            )
        return MsgSignal.BLOCK_TRIGGER
    except Exception:  # noqa: BLE001
        plugin.logger.exception("印象总览发送失败（已放行给模型）")
        return None


def _card_bg_kwargs(kind: str = "") -> dict:
    """当前配置里的背景参数（空路径 = 内置渐变）。

    kind ∈ {"single", "rank", "overview"}：优先用该卡专属背景图（RANK_CARD_BG_<KIND>），
    没配就回落到通用 RANK_CARD_BG。模糊/明暗/毛玻璃三组参数仍是全局的。
    """
    per_card = {
        "single": "RANK_CARD_BG_SINGLE",
        "rank": "RANK_CARD_BG_RANK",
        "overview": "RANK_CARD_BG_OVERVIEW",
    }
    bg_path = ""
    if kind:
        bg_path = str(getattr(config, per_card.get(kind, ""), "") or "").strip()
    if not bg_path:
        bg_path = str(getattr(config, "RANK_CARD_BG", "") or "").strip()
    return {
        "bg_path": bg_path,
        "bg_blur": float(getattr(config, "RANK_CARD_BG_BLUR", 14.0) or 0.0),
        "bg_dim": int(getattr(config, "RANK_CARD_BG_DIM", 0) or 0),
        "panel_alpha": int(getattr(config, "RANK_CARD_GLASS", -1) if getattr(config, "RANK_CARD_GLASS", -1) is not None else -1),
        "panel_blur": int(getattr(config, "RANK_CARD_GLASS_BLUR", -1) if getattr(config, "RANK_CARD_GLASS_BLUR", -1) is not None else -1),
        "bg_anchor": str(getattr(config, "RANK_CARD_BG_ANCHOR", "auto") or "auto").strip() or "auto",
        "ink": str(getattr(config, "RANK_CARD_INK", "auto") or "auto").strip() or "auto",
        "style": str(getattr(config, "RANK_CARD_STYLE", "") or ""),
    }


def _card_emoji_font() -> str:
    """当前配置里的 emoji 字体路径（空 = 自动探测），并同步到 card 模块。"""
    path = str(getattr(config, "RANK_CARD_EMOJI_FONT", "") or "").strip()
    try:
        card.set_emoji_font_override(path)
    except Exception:  # noqa: BLE001
        plugin.logger.debug("设置 emoji 字体覆盖失败（忽略）", exc_info=True)
    return path


async def _render_profile_card_bytes(entry: dict, max_abs: int) -> bytes | None:
    """渲染单人关系档案卡片；不可用返回 None（调用方回退文本）。"""
    _card_emoji_font()
    try:
        return await asyncio.to_thread(
            card.render_profile_card,
            entry,
            max_abs,
            font_path=str(getattr(config, "RANK_CARD_FONT", "") or ""),
            font_dir=str(plugin.get_plugin_data_dir() / "fonts"),
            avatar_dir=str(plugin.get_plugin_data_dir() / "avatars"),
            scale=_rank_card_scale(),
            **_card_bg_kwargs("single"),
        )
    except Exception:  # noqa: BLE001
        plugin.logger.exception("关系档案卡片渲染失败，回退为文本")
        return None


def _render_profile_text(entry: dict, max_abs: int) -> str:
    """卡片不可用时的文本兜底（稳定印象照样给全，不做截断）。"""
    score = _as_int_local(entry.get("score"), 0)
    lines = [
        f"【关系档案】{entry.get('display_name') or entry.get('user_id') or '未知'}",
        f"ID：{entry.get('user_id') or '—'}",
        f"好感度：{_delta_text(score)}/{max_abs}（{entry.get('stage') or '—'}）",
    ]
    tags = [str(t) for t in (entry.get("tags") or []) if str(t).strip()]
    if tags:
        lines.append("标签：" + "、".join(tags))
    summ = str(entry.get("summary") or "").strip()
    lines.append("稳定印象：" + (summ if summ else "（暂无）"))
    _hint = _card_fallback_hint()
    if _hint:
        lines.append(_hint)
    return "\n".join(lines)


def _as_int_local(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


async def _find_profile_entry(chat_key: str, uid: str) -> dict | None:
    """取某用户的档案摘要；**找不到就返回 None**（绝不 profile_for 现建一份）。"""
    state = await _open_archive(chat_key)
    profiles = getattr(state, "profiles", None) or {}
    if not isinstance(profiles, dict):
        return None
    target = str(uid).strip()
    prof = profiles.get(target)
    if prof is None:
        _low = target.lower()
        for key, cand in profiles.items():
            if str(key).strip().lower() == _low:
                prof = cand
                break
    return _profile_to_entry(prof) if prof is not None else None


async def _send_profile_card(_ctx, chat_key: str, entry: dict, max_abs: int) -> None:
    """发档案卡片：图优先，渲染失败回文本。"""
    png = await _render_profile_card_bytes(entry, max_abs)
    is_onebot = getattr(_ctx, "adapter_key", "") == "onebot_v11"
    if is_onebot:
        bot = await _ctx.get_onebot_v11_bot()
        if png is not None:
            await _send_chat_image(bot, chat_key, png)
        else:
            await _send_chat_text(bot, chat_key, _render_profile_text(entry, max_abs))
    else:
        await _send_via_adapter(
            chat_key, png, "" if png is not None else _render_profile_text(entry, max_abs),
        )


async def _send_plain_text(_ctx, chat_key: str, text: str) -> None:
    """发一段纯文本（onebot 走 bot，其它适配器走 adapter 发送）。"""
    if getattr(_ctx, "adapter_key", "") == "onebot_v11":
        bot = await _ctx.get_onebot_v11_bot()
        await _send_chat_text(bot, chat_key, text)
    else:
        await _send_via_adapter(chat_key, None, text)


async def _handle_impression_trigger(
    _ctx: schemas.AgentCtx, message: ChatMessage, uid: str,
) -> MsgSignal | None:
    """「查看<账号>印象」：只渲染这一个用户，不排名。"""
    try:
        entry = await _find_profile_entry(message.chat_key, uid)
        if entry is None:
            tip = f"当前频道没有 {uid} 的关系档案。想看看都有谁，可以发「查看好感度」。"
            await _send_plain_text(_ctx, message.chat_key, tip)
            return MsgSignal.BLOCK_TRIGGER
        await _send_profile_card(_ctx, message.chat_key, entry, _score_cap())
        return MsgSignal.BLOCK_TRIGGER
    except Exception:  # noqa: BLE001
        plugin.logger.exception("「查看…印象」卡片发送失败（已放行给模型）")
        return None


async def _handle_rank_trigger(_ctx: schemas.AgentCtx, message: ChatMessage) -> MsgSignal | None:
    """无前缀触发「查看好感度」：优先发排行榜图片，失败回退文本。

    扩展：上游实现仅 onebot_v11 发送、其他适配器一律放行；
    现改为**所有适配器都发送**（非 onebot 走 _send_via_adapter），
    使 WebUI 网页会话也能看到排行榜卡片。
    """
    is_onebot = _ctx.adapter_key == "onebot_v11"
    state = await _open_archive(message.chat_key)

    # 扩展：按渲染规则过滤后再判空 / 计数
    entries = [_profile_to_entry(p) for p in _rank_profiles(state)]
    if not entries:
        try:
            msg = (
                "当前会话还没有可展示的好感度档案。"
                if state.profiles
                else "当前会话还没有建立任何好感度档案。"
            )
            if is_onebot:
                bot = await _ctx.get_onebot_v11_bot()
                await _send_chat_text(bot, message.chat_key, msg)
            else:
                await _send_via_adapter(message.chat_key, None, msg)
            return MsgSignal.BLOCK_TRIGGER
        except Exception:  # noqa: BLE001
            plugin.logger.exception("好感度排行榜空档案提示发送失败")
            return None

    # 扩展：不再预截断，交给渲染器做多列动态布局
    max_abs = _score_cap()
    total = len(entries)
    try:
        png = await _render_rank_card(entries, max_abs)
        # 扩展：能出图时**纯图片、不附任何文字**（用户要求）；
        # 仅当渲染失败、回退文本时才发送文字排行榜。
        if is_onebot:
            bot = await _ctx.get_onebot_v11_bot()
            if png is not None:
                await _send_chat_image(bot, message.chat_key, png)
            else:
                await _send_chat_text(
                    bot, message.chat_key,
                    _render_rank_text(entries, max_abs, total),
                )
        else:
            await _send_via_adapter(
                message.chat_key,
                png,
                "" if png is not None else _render_rank_text(entries, max_abs, total),
            )
        return MsgSignal.BLOCK_TRIGGER
    except Exception:  # noqa: BLE001
        plugin.logger.exception("好感度排行榜无前缀指令处理失败")
        return None


@plugin.mount_on_user_message()
async def sync_user_profile(_ctx: schemas.AgentCtx, message: ChatMessage):
    """在用户消息进入时同步当前用户档案；同时支持无前缀「查看好感度」指令。"""
    spoken = (getattr(message, "content_text", "") or "").strip()
    if spoken in _OVERVIEW_BY_SCORE_TRIGGERS:
        # 2.2.31：查看好感度 = **单人印象卡**（默认看自己；回复了别人就看对方）
        _self_uid, _self_hint = await _resolve_impression_target(message, "self", "")
        if _self_hint:
            await _send_plain_text(_ctx, message.chat_key, _self_hint)
            return MsgSignal.BLOCK_TRIGGER
        if _self_uid:
            return await _handle_impression_trigger(_ctx, message, _self_uid)
    if spoken in _RANK_TRIGGERS:
        return await _handle_rank_trigger(_ctx, message)
    if spoken in _IMPRESSION_OVERVIEW_TRIGGERS:
        return await _handle_impression_overview(_ctx, message)
    _imp = _impression_request(message)
    if _imp:
        _imp_uid, _imp_hint = await _resolve_impression_target(message, _imp[0], _imp[1])
        if _imp_hint:
            await _send_plain_text(_ctx, message.chat_key, _imp_hint)
            return MsgSignal.BLOCK_TRIGGER
        if _imp_uid:
            return await _handle_impression_trigger(_ctx, message, _imp_uid)

    # 平台 ID 优先，其次兜底用 sender_id；机器人自己的消息（-1）不建档
    who = (message.platform_userid or message.sender_id or "").strip()
    if who in ("", "-1"):
        return None

    async with await _archive_lock(message.chat_key):
        state = await _open_archive(message.chat_key)
        _prof = state.profile_for(
            user_id=who,
            display_name=message.sender_nickname or message.sender_name,
        )
        _prof.last_interaction_at = _ts_now()
        # 情绪按经过时间衰减（每条消息一次，成本可忽略）；跨过平息线时可选沉淀
        _mood_before = _prof.decay_mood()
        if _mood_before:
            _mood_precipitate(_prof, _mood_before, _ts_now())
        state.last_active_user_id = who
        await _store_archive(message.chat_key, state)
    return None


async def _promise_note(_ctx: schemas.AgentCtx, state, profile, recent_text: str) -> str:
    """「约定」跟进（B4）：到期提醒 + 对方主动提起时记一点分。

    设计上刻意保守：
    - 只认**带时间**的约定，判不准就不提（宁漏不扰）
    - **失约不自动扣分** —— 那是关系事件，该由模型按当时的语境决定，
      系统臆测"她今天忘了"只会制造莫名其妙的负分
    - 加分只管「对方主动提起」这一种明确信号，且有最低关系分与每日一次的门槛
    """
    try:
        if not bool(getattr(config, "PROMISE_ENABLED", True)):
            return ""
        chat_key = _ctx.chat_key
        today = persona_life._today()
        items: List[Dict[str, Any]] = []
        try:
            doc = await tier4.open_tier4()
            for entry in doc.entries:
                if entry.kind != tier4.NOTE_KIND or entry.scope != chat_key:
                    continue
                if entry.is_expired():
                    continue
                items.append({"title": entry.title, "content": entry.content,
                              "expire_at": int(entry.expire_at or 0)})
        except Exception as exc:  # noqa: BLE001
            plugin.logger.debug(f"[persona] 读取笔记失败（约定跟进跳过其来源）: {exc}")
        try:
            for item in await persona_memlog.list_entries(chat_key):
                items.append({"title": item.title, "content": item.content, "expire_at": 0})
        except Exception as exc:  # noqa: BLE001
            plugin.logger.debug(f"[persona] 读取关系记忆失败（约定跟进跳过其来源）: {exc}")
        if not items:
            return ""

        due = persona_life.due_promises(
            persona_life.extract_promises(items, today), today)
        if not due:
            return ""
        promise = due[0]
        plugin.logger.info(f"[persona] 约定提醒：{chat_key} 「{promise.text[:32]}」到期 {promise.due}")

        bonus = int(getattr(config, "PROMISE_BONUS", 2) or 0)
        min_score = int(getattr(config, "PROMISE_MIN_SCORE", 20) or 0)
        if bonus > 0 and profile is not None and int(profile.score) >= min_score \
                and persona_life.promise_hit(recent_text, promise):
            # 今天已经记过约定分就不再记（一天最多一次，避免"提一次加一次"）
            _already = any(
                str(getattr(e, "kind", "")) == "promise"
                and _day_start_ts(int(getattr(e, "timestamp", 0) or 0)) == _day_start_ts(_ts_now())
                for e in (profile.recent_events or [])
            )
            if not _already:
                now = _ts_now()
                profile.decay_mood(now)
                # nudge 自带事件流且支持 kind —— 直接标成 promise，
                # 不要再手工 append 一条：同一笔分会变成 manual + promise 两条，日后对账对不上。
                profile.nudge(bonus, f"对方主动提起约定「{promise.text[:40]}」",
                              tags=["约定"], kind="promise")
                profile.record_adjust(bonus, now)
                state.last_active_user_id = profile.user_id
                await _store_archive(chat_key, state)
                plugin.logger.info(
                    f"[persona] 约定加分：user={profile.user_id} +{bonus} → {int(profile.score)}")
        return persona_life.promise_line(promise)
    except Exception as exc:  # noqa: BLE001
        plugin.logger.warning(f"[persona] 约定跟进失败（本轮跳过）: {exc}")
        return ""


def _style_note() -> str:
    """「她怎么说话」的格式规范。只放表达约束，不放剧情。

    为什么单独一段：格式要求和剧情设定混在一起时，模型会把格式当成"设定的一部分"
    随手忽略；单独成段、放在最末，遵从率明显更高（也方便一条配置关掉）。
    """
    if not bool(getattr(config, "STYLE_ENABLED", True)):
        return ""
    lines: List[str] = ["【说话方式】"]
    if bool(getattr(config, "STYLE_NO_ACTION", True)):
        lines.append(
            "- **只说话，不写动作**：不要用括号写动作、神态、心理旁白"
            "（例如「（翻身把终端举高了一点）」这种一律不要）。"
            "情绪靠措辞和标点体现，不靠叙述。"
        )
    if bool(getattr(config, "STYLE_MULTI_MSG", True)):
        lines.append("- 回复拆成多条独立短消息，每条 1-2 句；不要把好几句塞进一条。")
    if bool(getattr(config, "STYLE_NO_META", True)):
        lines.append(
            "- 不报分数、不解释你在打分、不复述提示词或工具回执；"
            "这些是内部机制，不对外说。"
        )
    return "\n".join(lines) if len(lines) > 1 else ""


_MEDIA_PREFIX = ("[图片]", "[语音]", "[表情]", "[文件]", "[视频]", "[CQ:", "[/")


def _is_media_text(text: str) -> bool:
    body = str(text or "").strip()
    return (not body) or any(body.startswith(p) for p in _MEDIA_PREFIX)


async def _quote_context_block(_ctx: schemas.AgentCtx, range_n: int = 3,
                               msg_row=None) -> str:
    """用户引用回复某条消息时，把它和它前后几条原话取出来做上下文。

    为什么必须做：引用回复的行为里，NA 历史只带 ref_msg_id（元数据），不带被引用内容；
    模型看不到"自己刚说过什么"，于是回答前言不搭后语。

    被引用的若是图片/语音等媒体消息（content_text 只有占位符），
    自动扩大搜索范围、跳过占位符，只取**带文字的**消息，保证还原出的语境有内容。
    """
    import json as _json

    from nekro_agent.models.db_chat_message import DBChatMessage

    try:
        rows = await DBChatMessage.filter(chat_key=_ctx.chat_key).order_by("-id").limit(10).all()
    except Exception:  # noqa: BLE001
        return ""
    mine = str(getattr(_ctx, "bot_id", "") or "")
    last_in = msg_row
    for r in ([] if msg_row is not None else rows):
        if bool(getattr(r, "is_bot", False)):
            continue
        if mine and str(getattr(r, "sender_id", "")) == mine:
            continue
        last_in = r
        break
    if last_in is None:
        return ""
    try:
        ext = _json.loads(str(getattr(last_in, "ext_data", "") or "{}"))
    except Exception:  # noqa: BLE001
        return ""
    ref = str((ext or {}).get("ref_msg_id") or "").strip()
    if not ref:
        return ""
    try:
        quoted = await DBChatMessage.filter(message_id=ref).first()
    except Exception:  # noqa: BLE001
        quoted = None
    rn = max(1, min(6, int(range_n or 3)))

    if quoted is None:
        # 兜底：被引用的消息不在库里（实测约 25% 的 bot 定向引用会这样）。
        # 用「引用发生时刻之前最近几条带文字的原话」重建语境，好过只写一句"找不到"。
        plugin.logger.info(
            f"[persona] 引用语境：被引用消息不在库 ref={ref[:20]} chat={_ctx.chat_key}")
        try:
            import datetime as _dt

            ts = int(getattr(last_in, "send_timestamp", 0) or 0)
            lo = ts - 900
            near = await DBChatMessage.filter(
                chat_key=_ctx.chat_key, send_timestamp__gte=lo, send_timestamp__lte=ts,
            ).order_by("-id").limit(40).all()
        except Exception:  # noqa: BLE001
            near = []

        def _fmt2(r) -> str:
            import datetime as _dt2

            t2 = int(getattr(r, "send_timestamp", 0) or 0)
            hhmm = _dt2.datetime.fromtimestamp(t2).strftime("%m-%d %H:%M") if t2 else "--"
            who2 = str(getattr(r, "sender_nickname", "") or getattr(r, "sender_name", "") or "?")[:12]
            if mine and str(getattr(r, "sender_id", "")) == mine:
                who2 = "你"
            body2 = " ".join(str(getattr(r, "content_text", "") or "").split())[:160]
            return f"[{hhmm}] {who2}: {body2}"

        picked = [x for x in near
                  if not _is_media_text(getattr(x, "content_text", ""))][: max(3, rn * 2)]
        picked.reverse()
        head2 = ("## 用户在引用回复\n"
                 f"用户引用了一条**系统里找不到的消息**（原 id {ref[:20]}）。"
                 "下面是引用发生前最近的原话，供你判断语境；回答时不要答非所问：")
        if not picked:
            return head2 + "\n（引用前后也没有可用的文字记录）"
        return head2 + "\n" + "\n".join(f"- {_fmt2(x)}" for x in picked)

    quoted_media = _is_media_text(getattr(quoted, "content_text", ""))

    def _fmt(r) -> str:
        import datetime as _dt

        ts = int(getattr(r, "send_timestamp", 0) or 0)
        hhmm = _dt.datetime.fromtimestamp(ts).strftime("%m-%d %H:%M") if ts else "--"
        who = str(getattr(r, "sender_nickname", "") or getattr(r, "sender_name", "") or "?")[:12]
        if mine and str(getattr(r, "sender_id", "")) == mine:
            who = "你"
        body = " ".join(str(getattr(r, "content_text", "") or "").split())[:160]
        return f"[{hhmm}] {who}: {body}"

    if quoted_media:
        # 媒体消息没有文字 → 扩大范围、跳过占位符，取前后各 rn 条**带文字**的消息
        span = min(24, max(8, rn * 4))
        try:
            wide = await DBChatMessage.filter(
                chat_key=_ctx.chat_key, id__gte=max(1, int(quoted.id) - span),
                id__lte=int(quoted.id) + span,
            ).order_by("id").limit(span * 2 + 1).all()
        except Exception:  # noqa: BLE001
            wide = [quoted]
        before = [x for x in wide
                  if int(x.id) < int(quoted.id) and not _is_media_text(getattr(x, "content_text", ""))][-rn:]
        after = [x for x in wide
                 if int(x.id) > int(quoted.id) and not _is_media_text(getattr(x, "content_text", ""))][:rn]
        head = ("## 用户在引用回复\n"
                f"用户引用的是**一条媒体消息**（{str(getattr(quoted, 'content_text', '') or '[媒体]')[:12]}），"
                "没有文字内容；下面是它前后的原话，回答前先看懂这段语境，不要答非所问：\n"
                f"- 〔被引用：{_fmt(quoted)}〕")
        lines = [_fmt(x) for x in before + after]
        return head + ("\n" + "\n".join(lines) if lines else "")

    try:
        neigh = await DBChatMessage.filter(
            chat_key=_ctx.chat_key, id__gte=max(1, int(quoted.id) - rn),
            id__lte=int(quoted.id) + rn,
        ).order_by("id").limit(rn * 2 + 1).all()
    except Exception:  # noqa: BLE001
        neigh = [quoted]
    lines = [f"- {_fmt(quoted)}  ← 被引用的这条"]
    for x in neigh:
        if int(x.id) == int(quoted.id):
            continue
        lines.append(f"- {_fmt(x)}")
    head = ("## 用户在引用回复\n"
            "用户引用的内容如下（未改写原话），回答前先看懂这段语境，不要答非所问：")
    return head + "\n" + "\n".join(lines)


@plugin.mount_prompt_inject_method("persona_prompt")
async def persona_prompt(_ctx: schemas.AgentCtx) -> str:
    """统一注入：关系卡 + 阶梯记忆（含好感度门控）+ 好感度增减参考。

    合并说明：原「好感度系统」与「角色背景记忆」是两个插件、各注入一块，
    现合并为单一插件，注入也合并为一块，避免职责重叠与隐式耦合。
    """
    parts: List[str] = []

    # ⓪ 引用回复还原语境：用户引用了某条消息时，把那条及其前后原话带进来
    if bool(getattr(config, "QUOTE_CONTEXT_ENABLED", True)):
        try:
            persona_quote_block = await _quote_context_block(
                _ctx, int(getattr(config, "QUOTE_CONTEXT_RANGE", 3) or 3))
            if persona_quote_block:
                parts.append(persona_quote_block)
                plugin.logger.info(
                    f"[persona] 引用语境已还原: chat={_ctx.chat_key}")
        except Exception as _q_exc:  # noqa: BLE001
            plugin.logger.warning(f"[persona] 引用语境还原失败（忽略）: {_q_exc}")

    # 登记「本账号见过这个频道」，供关系记忆的素材扫描做归属过滤
    try:
        _memlog_touch_channel(_ctx.chat_key)
    except Exception:  # noqa: BLE001
        pass

    # ① 关系卡（原好感度插件逻辑，保持原样）
    # ⚠️ 第 ②③ 段都有 try/except，唯独这段没有：档案读取或渲染抛一次异常，
    #    整块注入（含后面两段）全部丢掉。这里补上同款兜底，坏一段不影响其余。
    # ③ 生活块**先算后用**：第①段的关系卡里要合成「此刻的心情」= float + 权重×日程底子，
    #    而 base 正是 block_for 在渲染时记下的。放这儿先算一次，后面按原顺序 append。
    #    block_for 自身有 BLOCK_CACHE_TTL，第二次调用只命中缓存，不额外读库。
    life_block = ""
    try:
        _life_engine = persona_life.engine()
        if (_life_engine is not None and _life_engine.on
                and bool(getattr(config, "LIFE_INJECT_ENABLED", True))):
            _score_hint = 0
            _mood_hint = 0
            try:
                _st = await _open_archive(_ctx.chat_key)
                _uid = (_ctx.from_platform_userid or _st.last_active_user_id or "").strip()
                _p = _st.profiles.get(_uid) if _uid else None
                if _p is not None:
                    _score_hint, _mood_hint = int(_p.score), int(_p.mood)
            except Exception:  # noqa: BLE001
                pass
            # 固定式：当天模式=固定时，**不再使用生成日程**，只在"此刻落在某个
            # 区块内"时注入；没落在任何区块（含完全没填）→ 不注入。模式=自动
            # 时固定区块整个不生效，哪怕这天分配了区块也照常走生成日程。
            # 临时事件（会话隔离）：本会话自己的事件 / 改写后的日程
            try:
                await _life_sync_channel(_ctx.chat_key)
            except Exception:  # noqa: BLE001
                pass
            _lt_data_dir = plugin.get_plugin_data_dir()
            _lt = persona_life_temp.load(_lt_data_dir, _ctx.chat_key)
            _lt_today = persona_life_temp.items_for_day(_lt)
            _lt_override = None
            try:
                _today_key = persona_life._today()
                _ov_raw = persona_life_temp.get_override_plan(
                    _lt_data_dir, _ctx.chat_key, _today_key)
                if (isinstance(_ov_raw, dict)
                        and persona_life_temp.override_valid(_lt, _today_key)):
                    _lt_override = persona_life.DayPlan.from_json(_ov_raw)
            except Exception:  # noqa: BLE001
                _lt_override = None
            _fx = persona_life_fixed.load(_lt_data_dir)
            if persona_life_fixed.is_fixed_day(_fx):
                _fx_today = persona_life_fixed.blocks_for(_fx)
                life_block = persona_life_fixed.render_block(
                    persona_life_fixed.current_blocks(_fx_today))
            else:
                life_block = await _life_engine.block_for(
                    _ctx.chat_key, score=_score_hint, mood=_mood_hint,
                    plan_override=_lt_override,
                )
            # 临时事件块仍作为提示追加；即使没有 override 也能看到临时安排。
            try:
                _lt_block = persona_life_temp.render_block(_lt_today)
                if _lt_block:
                    life_block = (life_block + "\n" + _lt_block) if life_block else _lt_block
                    plugin.logger.info(
                        f"[persona] 临时事件注入: {len(_lt_today)} 条 chat={_ctx.chat_key}")
            except Exception as _lt_exc:  # noqa: BLE001
                plugin.logger.warning(f"[persona] 临时事件注入失败（忽略）: {_lt_exc}")
    except Exception as e:  # noqa: BLE001
        plugin.logger.warning(f"[persona] 生活状态预取失败，本轮跳过: {e}")

    profile = None
    try:
        state = await _open_archive(_ctx.chat_key)
        current_user_id = (_ctx.from_platform_userid or state.last_active_user_id or "").strip()
        profile = state.profiles.get(current_user_id) if current_user_id else None
        if profile is not None:
            parts.append(_compose_archive_card(profile, current=True))
        else:
            parts.append(_compose_overview_card(state))
    except Exception as exc:  # noqa: BLE001
        plugin.logger.warning(f"[persona] 关系卡渲染失败，本轮跳过第①段: {exc}")

    # ② 阶梯记忆（按好感度门控披露深度）
    # favor.json 损坏时 load_favor_cfg 会 raise（fail-closed 是对的：不能拿坏配置
    # 当空配置继续），但这里是 persona_prompt 的主链路 —— 不兜底就会让**每一轮**注入
    # 都炸。降级为「本轮不启用门控」，把故障留在日志里。
    try:
        favor_cfg = persona_memory.load_favor_cfg()
    except Exception as exc:  # noqa: BLE001
        plugin.logger.error(f"[persona] favor.json 不可用，本轮按不门控处理: {exc}")
        favor_cfg = {}
    gating = bool(favor_cfg) and bool(favor_cfg.get("enabled", True))
    score = int(profile.score) if profile is not None else 0
    try:
        block = await persona_memory.render_memory_block(
            _ctx, score, gating=gating,
            tier1_cfg=_tier1_cfg(), tier2_cfg=_tier2_cfg(), tier3_cfg=_tier3_cfg(),
        )
        if block:
            parts.append(block)
    except Exception as e:  # noqa: BLE001
        plugin.logger.warning(f"[persona] 记忆块渲染失败，本轮跳过: {e}")

    # ③ 生活状态（她自己今天在过什么日子）
    # 只做语气底子：此刻在做什么 / 能量 / 身上那点小状况。数据是**全局一份**（跨频道），
    # 与 ①② 的 per-user 关系档案是两条线，别混。
    # ⚠️ 跨天那一轮不在这里等生成（要调模型，好几秒）：life 侧当轮返回空并在后台滚一次，
    #    下一轮就有。**回复延迟优先于"少一句生活背景"**。
    if life_block:
        parts.append(life_block)
        plugin.logger.info(f"[persona] 生活块注入：{len(life_block)} 字")

    # ④ tier4 生长层：身份锚点（anchor · 全局）+ 频道笔记（note · 原备忘录）
    # 阶段 B：note 接替旧 memo 子系统；anchor 在前、note 在后（§9.3）。只读、不写。
    try:
        recent_text = await persona_memory._recent_text(_ctx)
        doc = await tier4.open_tier4()
        anchor_cfg = _anchor_cfg()
        note_cfg = _note_cfg()
        sub: List[str] = []
        if anchor_cfg["enabled"]:
            ab = tier4.render_anchor_block(doc, anchor_cfg, _ANCHOR_GUIDE)
            if ab:
                sub.append(ab)
        if note_cfg["enabled"]:
            nb = tier4.render_note_block(
                doc, note_cfg, _ctx.chat_key, score, recent_text, _NOTE_GUIDE,
            )
            if nb:
                sub.append(nb)
        if sub:
            parts.append("\n\n".join(sub))
            n_live = sum(
                1 for e in doc.entries
                if e.kind == tier4.NOTE_KIND and e.scope == _ctx.chat_key and not e.is_expired()
            )
            # 这里要报「实际注入的条数」，不是「库里有多少条」：
            # 关闭锚点后库里仍存着旧条目，旧写法会一直播「锚点 1 条」，
            # 排查时看日志会以为还在注入（我自己就被这条日志误导过一次）。
            _n_anchor = (sum(1 for e in doc.entries if e.kind == tier4.ANCHOR_KIND)
                         if anchor_cfg.get("enabled") else 0)
            _anchor_tag = "" if anchor_cfg.get("enabled") else "（已关闭）"
            plugin.logger.info(
                f"[persona] tier4 注入：锚点 {_n_anchor} 条{_anchor_tag} / 笔记 {n_live} 条可用",
            )
    except Exception as e:  # noqa: BLE001
        plugin.logger.warning(f"[persona] tier4 块渲染失败，本轮跳过: {e}")

    # ③b 约定跟进（她答应过 ta 的事）
    # 与 ③ 分开的一小段：生活状态是背景，约定是「欠着的事」，不能混在一起说。
    try:
        _promise = await _promise_note(
            _ctx, state, profile,
            await persona_memory._recent_text(_ctx),
        )
        if _promise:
            parts.append(_promise)
    except Exception as e:  # noqa: BLE001
        plugin.logger.warning(f"[persona] 约定跟进注入失败，本轮跳过: {e}")

    # ⑤ 关系记忆（memory_log · 系统自动沉淀的事件史）
    # 与 ③ 的 tier4 note 分工不同：note 是角色自己记的功能小抄（模型主动写），
    # 这里是后台从互动里归纳出来的「发生过什么」，模型不参与写入。
    try:
        if (bool(getattr(config, "MEMLOG_ENABLED", True))
                and bool(getattr(config, "MEMLOG_INJECT_ENABLED", True))):
            entries = await persona_memlog.list_entries(_ctx.chat_key)
            if entries:
                _now = time.time()
                # 按热度排序：常被想起的优先，热度相同则新的优先
                entries.sort(
                    key=lambda e: (persona_memlog.heat_factor(e, _now),
                                   e.event_at or e.created_at),
                    reverse=True,
                )
                max_n = max(1, int(getattr(config, "MEMLOG_INJECT_MAX", 3) or 3))
                budget = max(100, int(getattr(config, "MEMLOG_INJECT_CHARS", 700) or 700))
                head = "【关系记忆 · 你记得发生过的事】"
                picked = []
                used = len(head)
                for e in entries:
                    line = f"- {e.title}：{e.content}"
                    if picked and used + len(line) + 1 > budget:
                        break
                    picked.append(e)
                    used += len(line) + 1
                    if len(picked) >= max_n:
                        break
                if picked:
                    body = "\n".join(f"- {e.title}：{e.content}" for e in picked)
                    parts.append(head + "\n" + body)
                    # 命中即强化热度；失败不影响本轮注入
                    try:
                        await persona_memlog.bump_hits(picked)
                    except Exception:  # noqa: BLE001
                        pass
    except Exception as e:  # noqa: BLE001
        plugin.logger.warning(f"[persona] 关系记忆注入失败，本轮跳过: {e}")

    # ⑥ 输出规范（她怎么说话）—— 放最末：格式约束离生成最近，遵从率最高
    try:
        _style = _style_note()
        if _style:
            parts.append(_style)
    except Exception as e:  # noqa: BLE001
        plugin.logger.warning(f"[persona] 输出规范注入失败，本轮跳过: {e}")

    # ⑦ 长期记忆：最近几天的日摘要（缺的天在后台补，不阻塞本轮）
    try:
        if bool(getattr(config, "LONG_MEM_ENABLED", True)):
            _lm_dir = plugin.get_plugin_data_dir()
            _lm_days = int(getattr(config, "LONG_MEM_INJECT_DAYS", 3) or 3)
            _lm_block = persona_longmem.render_block(_lm_dir, days=_lm_days)
            if bool(getattr(config, "COMMIT_ENABLED", True)):
                try:
                    _cm_dir = _lm_dir
                    persona_commitments.harvest_from_memory_log(
                        _cm_dir, _cm_dir / "backgrounds" / "memory_log.json", _ctx.chat_key)
                    _cm_data = persona_commitments.load(_cm_dir)
                    if persona_commitments.expire_scan(_cm_data):
                        persona_commitments.save(_cm_dir, _cm_data)
                    _cm_hit = persona_commitments.match_pending(
                        _cm_data, _ctx.chat_key,
                        str(getattr(plugin, "_commit_last_user", "") or ""))
                    _cm_block = persona_commitments.render_matched(_cm_hit)
                    if _cm_block:
                        parts.append(_cm_block)
                    _cm_hint = persona_commitments.render_expired_hint(_cm_data, _ctx.chat_key)
                    if _cm_hint:
                        parts.append(_cm_hint)
                    plugin._commit_cache = _cm_data
                    try:
                        await _life_sync_channel(_ctx.chat_key)
                    except Exception:  # noqa: BLE001
                        pass
                except Exception as _cm_exc:  # noqa: BLE001
                    plugin.logger.warning(f"[persona] 约定注入失败（忽略）: {_cm_exc}")

            _lm_ans = persona_longmem.render_answered(_lm_dir, _ctx.chat_key)
            if _lm_ans:
                parts.append(_lm_ans)
                plugin.logger.info(
                    f"[persona] 已答清单注入: {_lm_ans.count('；') + 1} 条 chat={_ctx.chat_key}")
            try:
                from nekro_agent.models.db_chat_message import DBChatMessage as _DBM

                _bot_id = str(getattr(_ctx, "bot_id", "") or "")
                _rows = await _DBM.filter(chat_key=_ctx.chat_key).order_by("-id").limit(8).all()
                _last_user_txt = ""
                for _r in _rows:
                    if bool(getattr(_r, "is_bot", False)):
                        continue
                    if _bot_id and str(getattr(_r, "sender_id", "")) == _bot_id:
                        continue
                    _txt = str(getattr(_r, "content_text", "") or "").strip()
                    if _txt:
                        _last_user_txt = _txt
                        persona_longmem.remember_topic(_lm_dir, _ctx.chat_key, _txt)
                    break
                plugin._commit_last_user = _last_user_txt
            except Exception as _lm_e:  # noqa: BLE001
                plugin.logger.debug(f"[persona] 话题记录跳过: {_lm_e}")
            if _lm_block:
                parts.append(_lm_block)
            _lm_task = getattr(plugin, "_longmem_task", None)
            if _lm_task is None or _lm_task.done():
                from nekro_agent.models.db_chat_message import DBChatMessage as _DBMsg

                async def _lm_job() -> None:
                    try:
                        made = await persona_longmem.ensure_days(
                            _lm_dir, _ctx.chat_key,
                            persona_longmem.build_fetcher(_DBMsg),
                            lambda p, sysmsg, task: _life_ask(p, system=sysmsg, task=task,
                                              max_tokens=3000,
                                              model_group=str(getattr(config, "LONG_MEM_MODEL_GROUP", "") or "沉淀")),
                        )
                        if made:
                            plugin.logger.info(f"[persona] 长期记忆已生成: {made} chat={_ctx.chat_key}")
                    except Exception as exc:  # noqa: BLE001
                        plugin.logger.warning(f"[persona] 长期记忆补齐失败（忽略）: {exc}")

                plugin._longmem_task = asyncio.get_event_loop().create_task(_lm_job())
    except Exception as _lm_exc:  # noqa: BLE001
        plugin.logger.warning(f"[persona] 长期记忆注入失败（忽略）: {_lm_exc}")

    return "\n\n".join(p for p in parts if p)


@plugin.mount_sandbox_method(
    SandboxMethodType.TOOL,
    name="调节当下情绪",
    description="记下此刻对某人的情绪波动：只影响接下来这一段的语气，不改关系分、不改 tier 解锁。",
)
async def adjust_mood(
    _ctx: schemas.AgentCtx,
    delta: int = 0,
    reason: str = "",
    *,
    target_user_id: str = "",
) -> str:
    """记录一次**当下情绪**的波动（临时态度，会自己衰减）。

    与「调整好感度」的分工：
    - 好感度 = 长期关系，慢慢累积，决定**能说到哪一层**（tier 解锁）；
    - 情绪   = 这一会儿的态度，幅度大、衰减快，决定**此刻怎么说话**。

    什么时候用：某句话让你当场不舒服、被冒犯、被戳到，或者对方刚做了让你一下子
    暖起来的事 —— 那种"我现在的语气会变"的时刻。
    不必用：日常寒暄、以及真正改变关系的长期事件（那用「调整好感度」）。
    ⚠️ 也不算：对方在讲**自己的处境**（累了、烦、被上司骂、电脑崩了、游戏输了）——
    那是ta的事，不是对你的态度；把它记成负向属于归因错误，宁可不记。

    幅度参考（**比好感度大得多**，这样语气才变得出来）：
        -20 ~ -35  明显被冒犯（阴阳、越界、当众下你面子）
        -35 ~ -60  很不舒服 / 被羞辱（会明显冷下来，甚至不想多回）
        +10 ~ +20  被关心到、心里一暖
        +20 ~ +35  很暖、被认真对待
    一次最多 ±60，情绪会自己往平静衰减（半衰期约 60 分钟），不用手动收回。

    ⚠️ 情绪**不外露**：不要把「我现在对你 -40」这类数值说出来，也不要解释你在打分。
    语气自然变就够；必要时可以点明「你这句话让我不太舒服」，但不要报数。

    Args:
        delta (int): 情绪变化量（正=心情变好，负=变差）。幅度要大才有意义。
        reason (str): 是什么让你有这一下的情绪，写具体。
        target_user_id (str): 仅关键字。目标用户平台 ID；留空=当前触发本轮的这位用户。
    """
    if not bool(getattr(config, "MOOD_ENABLED", True)):
        return "本次未记录情绪：情绪功能已关闭（MOOD_ENABLED=false）。"
    resolved_user_id = await _resolve_target_user_id(_ctx, target_user_id)
    if not resolved_user_id:
        return _NO_TARGET_HINT
    try:
        delta = int(delta)
    except (TypeError, ValueError):
        return f"本次未记录：delta 必须是整数（收到 {type(delta).__name__}）。"
    if delta == 0:
        return "本次未记录：delta 为 0 没有意义。"
    cleaned_reason = _one_line(reason, 120) or "未说明原因"
    cleaned_reason, _blocked = _scrub_profile_text(cleaned_reason)

    _cap = max(1, int(getattr(config, "MOOD_TOOL_MAX", 60) or 60))
    delta = max(-_cap, min(_cap, delta))

    # 索要检测（2.6.0）：只拦正向 —— 被冒犯该记就记，被索要的"好心情"不算数
    if delta > 0 and bool(getattr(config, "MOOD_SOLICIT_GUARD", True)):
        try:
            _solicit = await _detect_favor_manipulation(_ctx.chat_key, resolved_user_id)
        except Exception:  # noqa: BLE001
            _solicit = ""
        if _solicit:
            plugin.logger.info(f"[persona] 情绪索要拦截: user={resolved_user_id} hit={_solicit[:30]}")
            return ("本次未记录情绪：对方是在索要情绪反馈（不是自然发生的互动），"
                    "这种时候不记正向情绪。")

    async with await _archive_lock(_ctx.chat_key):
        state = await _open_archive(_ctx.chat_key)
        profile = state.profile_for(resolved_user_id)
        now = _ts_now()
        profile.decay_mood(now)          # 先按时间衰减，再叠加，避免"昨天的气还在"
        before = int(profile.mood)

        # 三道收敛（纯函数，见 _mood_converge）：正向递减 / 软饱和 / 反向冷却
        _recent = [e for e in (profile.mood_events or [])
                   if int(getattr(e, "timestamp", 0) or 0) > 0]
        _last_ts = int(getattr(_recent[-1], "timestamp", 0) or 0) if _recent else 0
        _requested = delta
        try:
            _win = getattr(config, "MOOD_REVERSE_COOLDOWN_MIN", 20)
            _window = max(0, int(20 if _win is None else _win)) * 60
        except Exception:  # noqa: BLE001
            _window = 1200
        _flips = _mood_flips(profile.mood_events, _window, now)
        delta = _mood_converge(delta, before, _last_ts, now, flips_in_window=_flips)
        if delta != _requested:
            plugin.logger.info(
                f"[persona] 情绪收敛：{_requested:+} → {delta:+}（当前 {before:+}）user={resolved_user_id}",
            )

        # 当下状态加权（B3）：同一句话落在什么样的日子里，读出来的分量不一样。
        # 只调幅度与耐久，不改符号；乘数钳在 [0.5, 1.35]，主导权仍在收敛与日额度。
        # ⚠️ _bias 必须先在外层初始化：下面的半衰期逻辑在 try 之外也要读它，
        #    否则 engine() 抛异常时这里会 NameError（被自己的 except 吞掉，静默失效）。
        _bias = None
        try:
            _life_eng = persona_life.engine()
            if _life_eng is not None and _life_eng.on:
                _life_state = await _life_eng.load()
                if _life_state.plan is not None and _life_state.date == persona_life._today():
                    _bias = persona_life.mood_bias(
                        _life_state, score=int(profile.score), mood=delta)
            if _bias is not None and (_bias.factor != 1.0 or _bias.half_life_mult != 1.0):
                _pre = delta
                delta = int(round(delta * _bias.factor))
                delta = delta or (1 if _pre > 0 else -1)
                plugin.logger.info(
                    f"[persona] 情绪加权：{_pre:+} → {delta:+}"
                    f"（{_bias.describe()}；半衰期 ×{_bias.half_life_mult:g}）user={resolved_user_id}",
                )
        except Exception as _bias_exc:  # noqa: BLE001
            plugin.logger.warning(f"[persona] 情绪加权跳过（不影响本次记录）: {_bias_exc}")

        # 半衰期覆盖只属于「这一次负向情绪」：负向写、非负向清零。
        # 旧实现只在负向时写、永不清零 → 一次冒犯之后连正向情绪也按长半衰期衰减。
        try:
            _base_half = max(3, int(getattr(config, "MOOD_HALF_LIFE_MIN", 60) or 60))
            _mult = _bias.half_life_mult if _bias is not None else 1.0
            _want = next_mood_half_life(int(profile.mood_half_life or 0), delta, _mult, _base_half)
            if _want and delta < 0:
                profile.mood_half_life = _want
            elif not _want and int(profile.mood_half_life or 0):
                plugin.logger.info(
                    f"[persona] 情绪半衰期覆盖清零（非负向事件 {delta:+}）"
                    f"user={resolved_user_id}",
                )
                profile.mood_half_life = 0
        except Exception as _half_exc:  # noqa: BLE001
            plugin.logger.warning(f"[persona] 半衰期覆盖更新跳过: {_half_exc}")

        # 最小间隔（2.6.0）：冷却期内重复调用不拒绝，但再打一次折
        try:
            _min_int = max(0, int(getattr(config, "MOOD_MIN_INTERVAL_MIN", 5) or 0)) * 60
            _rep = max(0, min(100, int(getattr(config, "MOOD_REPEAT_FACTOR", 50) or 0)))
        except (TypeError, ValueError):
            _min_int, _rep = 300, 50
        # ⚠️ 锚点必须用「上次真正记情绪的时间」(_last_ts)，不能用 mood_at：
        #    decay_mood() 在 mood==0 且 mood_at==0 时会顺手把 mood_at 写成 now（活动时间戳），
        #    用它做锚点会让「今天第一次记情绪」也被打进冷却折扣（2.6.0 实测踩到：-35 落 -17）。
        if _min_int and _last_ts and (now - _last_ts) < _min_int and delta:
            _scaled = int(math.copysign(max(1, int(abs(delta) * _rep / 100)), delta)) if _rep < 100 else delta
            if _scaled != delta:
                plugin.logger.info(
                    f"[persona] 情绪重复折扣：{delta:+} → {_scaled:+}"
                    f"（距上次 {int((now - _last_ts) // 60)} 分钟 < 最小间隔）user={resolved_user_id}",
                )
            delta = _scaled

        # 日额度（2.6.0）：一天内累计不超过 MOOD_MAX_DAILY_GAIN / LOSS
        profile.roll_mood_day(now)
        _left = profile.mood_budget_left(delta)
        if _left <= 0:
            return ("本次未记录情绪：今天的情绪额度已经用完（情绪是即时反应，不该一天内"
                    "被反复推着走）。明天或等它自然平息后再来。")
        if abs(delta) > _left:
            delta = _left if delta > 0 else -_left
            plugin.logger.info(
                f"[persona] 情绪日额度封顶：落在 {delta:+}（今日已用 {profile.mood_day_net:+}）"
                f"user={resolved_user_id}",
            )

        applied = profile.add_mood(delta, cleaned_reason)
        if not applied:
            return "本次未记录：情绪已在边界上，没有实际变化。"
        profile.mood_day_net = int(profile.mood_day_net) + int(applied)
        profile.updated_at = now
        state.last_active_user_id = resolved_user_id
        await _store_archive(_ctx.chat_key, state)
        _after = int(profile.mood)

    label, _text = _mood_band(_after)
    plugin.logger.info(
        f"[persona] 情绪变化：{delta:+}（收敛后 {before:+} → {_after:+}，{label or '平静'}）"
        f"user={resolved_user_id} reason={cleaned_reason[:40]}",
    )
    _tail = "（档案里的禁写词已自动移除。）" if _blocked else ""
    return (
        f"已记下此刻的心情：{label or '平静'}。这只改你接下来说话的语气，"
        f"不代表关系变化，也不要向对方报出任何数值。{_tail}"
    )


    # ⚠️ 2.6.0：这三个是**记账动作**，必须用 TOOL 而不是 BEHAVIOR。
    #    NA 的 rpc 路由对 AGENT/BEHAVIOR 会把返回值当「系统消息」写进聊天上下文
    #    （message_service.push_system_message），于是「已记下对X的这次互动（关系：中立）。」
    #    「本次未加分：今日加分已达上限」这类内部回执会混进对话历史、也会在 WebUI 会话里
    #    直接可见。实测因此产生过大量内部回执消息。TOOL 的返回值只回给沙盒代码/模型。
@plugin.mount_sandbox_method(
    SandboxMethodType.TOOL,
    name="调整好感度",
    description="依据某个用户在本频道的具体言行增减其关系分，并留下变动记录。",
)
async def adjust_favorability(
    _ctx: schemas.AgentCtx,
    delta: int = 0,
    reason: str = "",
    summary: str = "",
    interaction_hint: str = "",
    tags: List[str] | None = None,
    display_name: str = "",
    *,
    target_user_id: str = "",
) -> str:
    """按长期关系变化给本频道某位用户加减好感度，并留下依据。

    该记：长期帮忙 / 认真反馈 / 明确表达关心（变近）；反复挑衅、欺骗、越界（变远）。
    不记：纯表情包、复读、一两个字；同一件事反复提。
    ⚠️ 对方只发省略号 / 回得很短 / 隔很久才回，是没话说或在忙，**不是扣分的理由**。

    ⚠️ 先对档再给数，别一律给 1~2（历史最常见的错误）：
        1 寒暄接梗无信息量 ｜ 2 主动搭话或分享日常 ｜ 3 深夜倾诉、明显关心你
        4 聊得比平时深入、说出平常不说的事 ｜ 5 为你付出可见成本
        6~8 袒露心事、在冲突里站你这边、长期承诺 ｜ 9~10 关系质变（重大牺牲 / 背叛）
    负分：-1 轻微越界 ｜ -2~-3 反复越界 ｜ -4~-5 严重欺骗或性相关 ｜ -6 以下重大背叛。
    拿不准就问：换个陌生人会说这句吗？不会 —— 那就别只给 1 分。额度见关系卡。

    Args:
        delta (int): 分值，按上面分档给（系统只保上限，不重新解读）。
        reason (str): 实证，写清是什么行为。
        summary (str): 可选，覆盖稳定印象。
        interaction_hint (str): 可选，覆盖互动语气建议。
        tags (List[str] | None): 可选，追加关系标签。
        display_name (str): 可选，订正显示名。
        target_user_id (str): 仅关键字；留空 = 当前触发本轮的这位用户。
    """
    # ⚠️ 签名刻意把 delta/reason 放在最前、target_user_id 设为 keyword-only：
    #    模型天然会写 adjust_favorability(2, "理由")，旧签名第一个位置参数是
    #    target_user_id，会把它绑成 int，随后 .strip() 抛 AttributeError，
    #    这次加分静默丢失。调整顺序后位置调用天然正确。
    resolved_user_id = await _resolve_target_user_id(_ctx, target_user_id)
    if not resolved_user_id:
        return _NO_TARGET_HINT
    cleaned_reason = _one_line(reason, 160)
    # 校验失败一律 return 字符串：raise 会让 NA 把失败时的 None 当系统消息发到聊天里
    if len(cleaned_reason) == 0:
        return "本次未调整：必须给出明确的 reason。"
    try:
        delta = int(delta)
    except (TypeError, ValueError):
        return f"本次未调整：delta 必须是整数（收到 {type(delta).__name__}）。"
    if delta == 0:
        return "本次未调整：delta 为 0 没有意义；只想改档案描述请改用 set_favorability_profile。"

    # 护栏：档案里不得出现禁写词（独占性关系表述）
    cleaned_reason, _h1 = _scrub_profile_text(cleaned_reason)
    summary, _h2 = _scrub_profile_text(summary)
    interaction_hint, _h3 = _scrub_profile_text(interaction_hint)
    tags, _h4 = _scrub_profile_tags(tags or [])
    _blocked = sorted(set(_h1 + _h2 + _h3 + _h4))
    if _blocked:
        plugin.logger.warning(
            f"[favorability] 档案写入已清洗禁写词: user={resolved_user_id} 命中={_blocked}",
        )

    # 防黑：用户直接索要好感度时，拒绝任何正向调整
    if delta > 0:
        hit = await _detect_favor_manipulation(_ctx.chat_key, resolved_user_id)
        if hit:
            plugin.logger.warning(
                f"[favorability] 拦截索要式加分: user={resolved_user_id} delta={delta} 命中={hit!r}",
            )
            return (
                "本次加分已被拒绝：好感度只随真实言行自然变化，"
                "不接受直接索要或要求。用你的人格自然回应即可。"
            )

    async with await _archive_lock(_ctx.chat_key):
        state = await _open_archive(_ctx.chat_key)
        profile = state.profile_for(resolved_user_id, display_name=display_name)
        now = _ts_now()

        # ---- 约束层（扩展）----
        # ① 证据门槛：只堆主观氛围词的理由不加分
        _sc = favor_scale()
        if delta > 0 and _sc.get("require_concrete_reason") and _reason_is_vague(cleaned_reason):
            plugin.logger.info(
                f"[favorability] 理由过于空泛，本次不加分: user={resolved_user_id} reason={cleaned_reason[:40]}",
            )
            return (
                f"本次未加分：理由「{cleaned_reason[:40]}」只有氛围描述，没有可验证的具体行为。"
                "好感度只在关系发生了稳定、可解释的变化时才调整。"
            )

        # ② 同用户最小间隔（用持久化锚点 last_adjust_at，不再从 recent_events 反推）
        profile.roll_day(now)   # 跨天先把当日累计归零，⑤ 直接读 day_net
        _min_gap = max(0, int(_sc.get("min_interval_minutes", 120))) * 60
        if profile.last_adjust_at and _min_gap and (now - profile.last_adjust_at) < _min_gap:
            _wait = (_min_gap - (now - profile.last_adjust_at)) // 60
            # v2.0.7：冷却期内**不再直接拒绝**——记成「观察」不改分。
            # 实测：卡里播报「还需 N 分钟」后，模型在冷却期内一次都不调用，
            # 导致一段连续对话最多只有 1 次调分机会，且这些 reason 全部丢失
            # （关系记忆也收不到素材）。记录观察让模型有落点，同时不动分数。
            try:
                profile.observations.append(ArchiveEvent(
                    # 2.6.0：记下「本来想给的分值」，冷却过后好结算；旧版这里恒为 0
                    delta=max(-10, min(10, int(delta))),
                    reason=_one_line(cleaned_reason, 160),
                    score_after=int(profile.score),
                    timestamp=now,
                    kind=OBSERVATION_KIND,
                ))
                if len(profile.observations) > 5:
                    profile.observations = profile.observations[-5:]
                profile.updated_at = now
                await _store_archive(_ctx.chat_key, state)
            except Exception as _exc:  # noqa: BLE001
                plugin.logger.warning(
                    f"[favorability] 冷却期观察写入失败（忽略）: {_exc}")
            plugin.logger.info(
                f"[favorability] 冷却期内记录观察（未改分）: "
                f"user={resolved_user_id} 还需 {_wait} 分钟",
            )
            return (
                f"已记录本轮观察，未改分：距上次调整不足 "
                f"{int(_sc.get('min_interval_minutes', 120))} 分钟（还需约 {_wait} 分钟）。"
                "这条观察已留档，好感度分数保持不变。"
            )

        # ②v（2.6.0）：冷却期已过 → 先把攒下的观察折算成（机械结算，不动间隔锚点）
        _settled = 0
        if bool(getattr(config, "OBS_SETTLE_ENABLED", True)):
            try:
                _settled, _settle_n = profile.settle_observations()
            except Exception as _exc:  # noqa: BLE001
                plugin.logger.warning(f"[favorability] 观察结算失败（忽略）: {_exc}")
                _settled, _settle_n = 0, 0
            if _settled:
                profile.score = int(profile.score) + int(_settled)
                profile.updated_at = now
                profile.record_mechanical(int(_settled), now)      # 只记预算，不刷新锚点
                profile._remember(int(_settled), f"冷却期观察结算（{_settle_n} 条观察折算）",
                                  kind="mechanical")
                plugin.logger.info(
                    f"[favorability] 观察结算: user={resolved_user_id} "
                    f"{_settle_n} 条 → {_settled:+d}（score={profile.score}）")

        # ③ 单次上限
        _cap = max(1, int(_sc.get("max_single_delta", 10)))
        _capped = max(-_cap, min(_cap, int(delta)))
        if _capped != int(delta):
            plugin.logger.info(f"[favorability] 单次调整钳制: {delta} → {_capped} (user={resolved_user_id})")
            delta = _capped

        # ③v（方案五）情绪 → 倍率：心情越好/越差，这次调整被放大或缩小的概率与幅度越高
        if bool(getattr(config, "MOOD_FAVOR_ENABLED", True)):
            try:
                _mood_now = int(profile.mood_effective(now))
                _delta_before = int(delta)
                delta, _mf = mood_favor_scale(int(delta), _mood_now)
                if delta != _delta_before:
                    plugin.logger.info(
                        f"[favorability] 情绪倍率: {_delta_before:+} → {delta:+}"
                        f"（mood={_mood_now:+} x={_mf.get('x')} p={_mf.get('p')} "
                        f"k={_mf.get('k')} dir={_mf.get('dir'):+d} hit={_mf.get('hit')}）"
                        f"user={resolved_user_id}",
                    )
                elif _mf.get("hit"):
                    plugin.logger.info(
                        f"[favorability] 情绪倍率命中但幅度未变（取整/保底）: "
                        f"{_delta_before:+}（mood={_mood_now:+} k={_mf.get('k')}）"
                        f"user={resolved_user_id}",
                    )
                # 放大后仍不许超过单次上限
                delta = max(-_cap, min(_cap, int(delta)))
            except Exception as _mfe:  # noqa: BLE001
                plugin.logger.warning(f"[favorability] 情绪倍率跳过（不影响本次记录）: {_mfe}")

        # ④ 边际递减
        #    取整方向很关键：正分向上取整、负分向下取整。
        #    用 round() 会让 delta=1 在高档位变成 0，等价于"这次互动不存在"——
        #    那正是"好感度增减不明显"的直接原因。
        if _sc.get("marginal_decay") and delta > 0:
            _f = _marginal_factor(int(profile.score))
            _scaled = delta * _f
            _adj = int(math.ceil(_scaled)) if _scaled > 0 else int(math.floor(_scaled))
            _adj = max(1, _adj)  # 正分至少进 1 分
            if _adj != delta:
                plugin.logger.info(
                    f"[favorability] 边际递减: 分数 {profile.score} 系数 {_f} → delta {delta} → {_adj}",
                )
                delta = _adj
            if delta <= 0:
                return (
                    f"本次未加分：当前好感度 {profile.score} 已在高档位，"
                    "日常互动不再累加。只有发生重要事件时才可能提升。"
                )

        # ⑤ 每日累计上限（用持久化当日净累计 day_net；② 处已 roll_day，跨天自动归零）
        _gain_cap = int(_sc.get("max_daily_gain", 15))
        _loss_cap = int(_sc.get("max_daily_loss", 10))
        _net = int(profile.day_net)

        if delta > 0 and _net + delta > _gain_cap:
            _left = max(0, _gain_cap - _net)
            plugin.logger.info(
                f"[favorability] 触及每日加分上限: user={resolved_user_id} 今日已 {_net:+} 剩余 {_left}",
            )
            if _left <= 0:
                return f"本次未加分：今日对该用户的好感度加分已达上限（+{_gain_cap}）。"
            delta = _left
        elif delta < 0 and _net + delta < -_loss_cap:
            _left = max(0, _loss_cap + _net)
            if _left <= 0:
                return f"本次未扣分：今日对该用户的扣分已达上限（-{_loss_cap}）。"
            delta = -_left

        if delta == 0:
            return "本次未调整：经过约束后分值为 0。"

        profile.nudge(
            delta,
            cleaned_reason,
            summary=summary,
            hint=interaction_hint,
            tags=list(tags or []),
            display_name=display_name,
        )
        profile.record_adjust(delta, now)   # 刷新间隔锚点与当日净累计
        state.last_active_user_id = resolved_user_id
        await _store_archive(_ctx.chat_key, state)

    _tail = "（档案里的禁写词已自动移除。）" if _blocked else ""
    # ⚠️ 2.6.0 起本方法是 TOOL：返回值只回给沙盒代码/模型，不进聊天。
    #    （历史包袱：BEHAVIOR 时期它会直接作为一句话进聊天）
    #    早先带着「当前为 62/100」：等于把内部评分实时播报给用户，
    #    用户会开始算分、试探边界，关系感就退化成刷分游戏。只保留阶段名。
    return (
        f"已记下对{profile.display_name or profile.user_id}的这次互动"
        f"（关系：{_stage_of(profile.score)[0]}）。{_tail}"
    )


@plugin.mount_sandbox_method(
    SandboxMethodType.TOOL,
    name="重设好感度档案",
    description="覆盖式改写某个用户的关系档案，用于初始化或大幅修正。",
)
async def set_favorability_profile(
    _ctx: schemas.AgentCtx,
    score: int,
    summary: str,
    interaction_hint: str = "",
    reason: str = "",
    tags: List[str] | None = None,
    display_name: str = "",
    *,
    target_user_id: str = "",
) -> str:
    """把当前频道内某位用户的好感度档案整份重写。

    先前那份档案明显偏了、要一次性铺好完整关系卡、或者关系刚发生大跨越时，用它。

    注意：对**已有档案**改分同样受每日预算与最小间隔约束（与 adjust_favorability
    共享同一套防刷规则），超出会被钳制或拒绝；初始化新档案、或只改 summary/hint/tags
    而不动分数时不受限。别用它绕过日常互动的加分节奏。

    Args:
        score (int): 重写后的内部评分。
        summary (str): 稳定印象的概括。
        interaction_hint (str): 之后该怎么和对方互动。
        reason (str): 这次重写的原因，说清楚为什么值得重写。
        tags (List[str] | None): 关系标签。
        target_user_id (str): 仅关键字。留空就用当前触发本轮的这位用户。
        display_name (str): 可选，显示名。
    """
    _score_int = _safe_int(score, 0)
    if _score_int is None:
        return "本次未重设：score 必须是整数（例如 60）。"
    score = _score_int
    resolved_user_id = await _resolve_target_user_id(_ctx, target_user_id)
    if not resolved_user_id:
        return _NO_TARGET_HINT
    kept_summary = _one_line(summary, 240)
    if not kept_summary:
        return "本次未重设：必须提供 summary。"

    # 护栏：档案里不得出现禁写词（独占性关系表述）
    kept_summary, _s1 = _scrub_profile_text(kept_summary)
    safe_hint, _s2 = _scrub_profile_text(interaction_hint)
    safe_reason, _s3 = _scrub_profile_text(reason)
    safe_tags, _s4 = _scrub_profile_tags(tags or [])
    _sblocked = sorted({*_s1, *_s2, *_s3, *_s4})
    if _sblocked:
        plugin.logger.warning(
            f"[favorability] 档案重设已清洗禁写词: user={resolved_user_id} 命中={_sblocked}",
        )

    async with await _archive_lock(_ctx.chat_key):
        state = await _open_archive(_ctx.chat_key)
        is_new = resolved_user_id not in state.profiles
        profile = state.profile_for(resolved_user_id, display_name=display_name)
        # ⚠️ 「删档案再重建」不能算初始化：is_new 会豁免全部约束（索要拦截 / 最小间隔 /
        #    每日净上限），于是「删掉再建一个 100 分」就能绕过整套防刷。
        #    删除时留了墓碑，24h 内重建沿用被删档案的预算与间隔锚点。
        _purge = (getattr(state, "purged", None) or {}).get(resolved_user_id) or {}
        # ⚠️ 墓碑是落库数据，手改/脏导入可能非数字：裸 int() 抛出的异常会穿出
        #    BEHAVIOR 沙盒，被 NA 推成一条 "[SYSTEM] None" 脏消息给用户（2.4.3 修）。
        if is_new and _purge and (_ts_now() - _int_or(_purge.get("at"), 0)) <= 86400:
            is_new = False
            profile.day_key = _int_or(_purge.get("day_key"), 0)
            profile.day_net = _int_or(_purge.get("day_net"), 0)
            profile.last_adjust_at = _int_or(_purge.get("last_adjust_at"), 0)
            plugin.logger.info(
                f"[favorability] 删档后重建，沿用被删档案的预算: user={resolved_user_id} "
                f"day_net={profile.day_net} 距删除 {_ts_now() - _int_or(_purge.get('at'), 0)}s",
            )

        # ---- 约束层（v1.4.1）：堵住 set_profile 绕过 adjust 防刷体系的旁路 ----
        # 原先本工具直接 reset_to，无间隔 / 日限 / 索要检测，模型可反复重设刷分，
        # 令 FAVOR_SCALE 全套约束形同虚设。现在：
        #   · 初始化新档案（is_new）或只改描述不动分数（implied==0）→ 不受限；
        #   · 对已有档案改分 → 套用与 adjust_favorability 相同的
        #     索要拦截 / 最小间隔 / 每日净上限（共享同一预算，过滤口径一致）。
        # 不做单次钳制与边际递减——保留「大幅修正」的正当用途，但受每日预算封顶。
        target = _bound_score(int(score))
        now = _ts_now()
        before = int(profile.score)
        implied = target - before
        if not is_new and implied != 0:
            _sc = favor_scale()
            # ① 索要式抬分拦截（仅抬分时；与 adjust 同款）
            if implied > 0:
                hit = await _detect_favor_manipulation(_ctx.chat_key, resolved_user_id)
                if hit:
                    plugin.logger.warning(
                        f"[favorability] 拦截 set_profile 索要式抬分: user={resolved_user_id} "
                        f"implied={implied:+} 命中={hit!r}",
                    )
                    return (
                        "本次重设已被拒绝：好感度只随真实言行自然变化，"
                        "不接受直接索要或要求。用你的人格自然回应即可。"
                    )
            # ② 同用户最小间隔（持久化锚点 last_adjust_at，与 adjust 同源）
            profile.roll_day(now)
            _min_gap = max(0, int(_sc.get("min_interval_minutes", 120))) * 60
            if profile.last_adjust_at and _min_gap and (now - profile.last_adjust_at) < _min_gap:
                _wait = (_min_gap - (now - profile.last_adjust_at)) // 60
                plugin.logger.info(
                    f"[favorability] set_profile 距上次调整不足，跳过: "
                    f"user={resolved_user_id} 还需 {_wait} 分钟",
                )
                return (
                    f"本次未重设：距上次调整不足 {int(_sc.get('min_interval_minutes', 120))} 分钟"
                    f"（还需约 {_wait} 分钟）。"
                )
            # ③ 每日净上限（持久化 day_net，与 adjust 共享同一预算）
            _gain_cap = int(_sc.get("max_daily_gain", 15))
            _loss_cap = int(_sc.get("max_daily_loss", 10))
            _net = int(profile.day_net)
            if implied > 0 and _net + implied > _gain_cap:
                _left = max(0, _gain_cap - _net)
                if _left <= 0:
                    return f"本次未重设：今日对该用户的好感度加分已达上限（+{_gain_cap}）。"
                target = _bound_score(before + _left)
                plugin.logger.info(
                    f"[favorability] set_profile 触及每日加分上限，钳制: user={resolved_user_id} "
                    f"implied {implied:+} → {target - before:+}",
                )
            elif implied < 0 and _net + implied < -_loss_cap:
                _left = max(0, _loss_cap + _net)
                if _left <= 0:
                    return f"本次未重设：今日对该用户的扣分已达上限（-{_loss_cap}）。"
                target = _bound_score(before - _left)
                plugin.logger.info(
                    f"[favorability] set_profile 触及每日扣分上限，钳制: user={resolved_user_id} "
                    f"implied {implied:+} → {target - before:+}",
                )

        profile.reset_to(
            target,
            safe_reason or "手动重设好感度档案",
            summary=kept_summary,
            hint=safe_hint,
            tags=list(safe_tags or []),
            display_name=display_name,
        )
        _applied = target - before
        if _applied != 0:
            profile.record_adjust(_applied, now)   # 初始化/大幅修正同样计入当日预算与间隔锚点
        state.last_active_user_id = resolved_user_id
        await _store_archive(_ctx.chat_key, state)

    _stail = "（档案里的禁写词已自动移除。）" if _sblocked else ""
    # 同上：回执不含内部评分，只给阶段（2.6.0 起本方法已是 TOOL，回执不再进聊天）
    return (
        f"已重设 {profile.display_name or profile.user_id} 的关系档案"
        f"（当前阶段：{_stage_of(profile.score)[0]}）。{_stail}"
    )


@plugin.mount_sandbox_method(
    SandboxMethodType.TOOL,
    name="删除好感度档案",
    description="删除某个用户的关系档案，用于清理误建或彻底重置。",
)
async def remove_favorability_profile(
    _ctx: schemas.AgentCtx,
    *args,
    target_user_id: str = "",
) -> str:
    """删掉当前频道内某位用户的关系档案。误建了数据、或想彻底重来的时候用。

    Args:
        target_user_id (str): 目标用户的平台用户 ID。留空表示就用当前触发本轮的这位用户。
    """
    # 兼容 target_user_id 同时以位置和关键字传入（会撞 "multiple values"）
    if args and not target_user_id:
        target_user_id = str(args[0])
    resolved_user_id = await _resolve_target_user_id(_ctx, target_user_id)
    if not resolved_user_id:
        return _NO_TARGET_HINT
    async with await _archive_lock(_ctx.chat_key):
        state = await _open_archive(_ctx.chat_key)
        if resolved_user_id not in state.profiles:
            return f"本频道没有 `{resolved_user_id}` 的关系档案。"
        # 删除是模型可调的方法，且「删了重建」曾是绕过防刷的旁路：
        #   ① 限流：一小时内最多删 3 份，避免「删→建→删→建」高频试探；
        #   ② 墓碑：留下被删档案的分数与当日预算，供重建时沿用（见 set_favorability_profile）。
        _now = _ts_now()
        if not isinstance(getattr(state, "purged", None), dict):
            state.purged = {}
        _purged = state.purged
        if not isinstance(getattr(state, "purge_log", None), list):
            state.purge_log = []
        _log = state.purge_log
        # ⚠️ 必须用 _int_or：_safe_int 对脏值返回 None，下一行 `_now - None` 直接
        #    TypeError 穿出沙盒（NA 侧推一条 "[SYSTEM] None"）。与 from_raw 同口径。
        _log[:] = [_int_or(t, 0) for t in _log if _now - _int_or(t, 0) <= 172800]
        _recent = sum(1 for t in _log if _now - _int_or(t, 0) < 3600)
        if _recent >= 3:
            return "本次未删除：一小时内已删除 3 份档案，操作过于频繁，请稍后再试。"
        gone = state.profiles.pop(resolved_user_id)
        state.purge_log.append(int(_now))
        _purged[resolved_user_id] = {
            "at": _now,
            "score": int(gone.score),
            "day_key": int(getattr(gone, "day_key", 0) or 0),
            "day_net": int(getattr(gone, "day_net", 0) or 0),
            "last_adjust_at": int(getattr(gone, "last_adjust_at", 0) or 0),
        }
        # 墓碑只保留 48h，避免无限增长
        for _uid in [k for k, v in _purged.items()
                     if not isinstance(v, dict) or _now - _int_or(v.get("at"), 0) > 172800]:
            _purged.pop(_uid, None)
        if state.last_active_user_id == resolved_user_id:
            state.last_active_user_id = ""
        await _store_archive(_ctx.chat_key, state)
    return f"已删除 {gone.display_name or gone.user_id} 的好感度档案。"


@plugin.mount_sandbox_method(
    SandboxMethodType.TOOL,
    name="记笔记",
    description="在当前频道记一条功能笔记（可设过期与好感门槛）；标题相似时覆盖旧条。功能/频道级/可过期，与『沉淀身份锚点』互斥。",
)
async def save_note(
    _ctx: schemas.AgentCtx,
    title: str,
    content: str,
    ttl_hours: int = 0,
    min_favor: int = 0,
    tags: List[str] | None = None,
) -> str:
    """在当前频道记一条**功能笔记**（你自己的小本本）。

    适用：群友让你记住某件事（约定、地址、偏好、代号），或你发现的、以后还用得上的稳定事实。
    **不适用**：
    - 「我是谁」这类身份级、永久、跨频道的自我认知 → 用 `沉淀身份锚点`（anchor_memory）。
    - 好感度判定 → 用 `adjust_favorability`。

    分工：笔记是**频道级、可过期、随手记**的功能记录；锚点是**全局、永久、慎重沉淀**的身份印记。

    ⚠️ 笔记是**你自己的内部记录**，不是聊天内容。
    记完后请在同一次回复里用 `send_msg_text` 正常回应对方，并且**绝不要把笔记原文发出去**。

    ⚠️ 本工具是 TOOL 类型：它的返回值**只给你看，不会出现在聊天里**。
    所以「已记下」这类回执绝不能当成对用户的答复 —— 同一回复里必须还有真正的说话内容。

    Args:
        title (str): 简短标题，同时作为检索关键词，建议 4~12 字
        content (str): 笔记内容，务必简短（默认上限 400 字，超了会被拒绝）
        ttl_hours (int): 多少小时后过期；0 表示永久
        min_favor (int): 好感度门槛，未达到时该笔记不注入（0 = 公开）
        tags (List[str] | None): 额外检索关键词，聊到这些词时会被唤起
    """
    cfg = _note_cfg()
    # ⚠️ 沙盒参数是模型给的，可能是 "3小时"/"三" 这类非数字；直接 int() 抛出的
    #    ValueError 会穿出沙盒方法（NA 侧表现为工具调用报错），必须自己兜住。
    _ttl = _safe_int(ttl_hours, 0)
    _favor = _safe_int(min_favor, 0)
    if _ttl is None or _favor is None:
        return "本次未记录：ttl_hours 与 min_favor 必须是整数（ttl_hours 单位是小时，0 表示不过期）。"
    res = await tier4.add_or_update_note(
        _ctx.chat_key, title, content,
        ttl_hours=max(0, _ttl), min_favor=max(0, _favor),
        tags=list(tags or []), source_user_id=await _best_effort_user_id(_ctx),
        cfg=cfg,
    )
    action = res.get("action")
    reason = res.get("reason")
    # 校验失败一律 return 字符串（raise 会让 NA 把失败时的 None 当成系统消息）
    if action == "disabled":
        plugin.logger.info(f"[persona] 笔记写入被拒：功能已关闭 chat={_ctx.chat_key}")
        return "本次未记录：频道笔记功能已关闭。"
    if action == "rejected":
        plugin.logger.info(
            f"[persona] 笔记写入被拒：{reason} 标题={str(title or '')[:20]!r} "
            f"正文={_clean_content_log(content)} chat={_ctx.chat_key}")
        if reason == "empty_title":
            return "本次未记录：标题不能为空。"
        if reason == "empty_content":
            return "本次未记录：内容不能为空。"
        if reason == "too_long":
            return (
                f"本次未记录：内容太长（上限 {cfg['max_content']} 字）。"
                "请压缩成要点——长资料应该写进背景库，而不是塞进笔记。"
            )
        if reason == "max_items":
            return f"本次未记录：笔记已达上限 {cfg['max_items']} 条，先用 `forget_note` 清理不用的。"
        if reason == "write_failed":
            # 与 WebUI 端点同口径：磁盘写失败不是「被拒绝」，要明确说数据没落盘，
            # 否则模型会以为只是内容不合规、改改写写再来一次。
            return (
                "本次未记录：写入磁盘失败（权限或空间问题），数据**没有**保存。"
                "请让管理员检查插件数据目录的可写性。"
            )
        return "本次未记录：笔记写入被拒绝。"

    try:
        await _life_sync_channel(_ctx.chat_key)
    except Exception as _sync_exc:  # noqa: BLE001
        plugin.logger.warning(f"[persona] 笔记联动临时日程失败（忽略）: {_sync_exc}")
    ttl = max(0, int(ttl_hours or 0))
    favor = max(0, min(100, int(min_favor or 0)))
    clean_title = _one_line(title, 40)
    ttl_text = f"{ttl} 小时后过期" if ttl else "永久"
    verb = "已更新" if action == "updated" else "已记下"
    return f"{verb}笔记「{clean_title}」（{ttl_text}，好感门槛 {favor}）。"


@plugin.mount_sandbox_method(
    SandboxMethodType.TOOL,
    name="忘掉笔记",
    description="删除当前频道里的一条功能笔记（标题支持模糊匹配）。",
)
async def forget_note(_ctx: schemas.AgentCtx, title: str) -> str:
    """删除一条功能笔记。

    ⚠️ 本工具是 TOOL 类型：返回值**只给你看，不会出现在聊天里**。
    所以「已忘掉笔记」这类回执绝不能当成对用户的答复 —— 同一回复里必须还有真正的说话内容。

    Args:
        title (str): 笔记标题（支持模糊匹配）
    """
    _reason = tier4.corruption_reason()
    if _reason:
        # 降级期间 write 会抛 Tier4Corrupted；在工具层先拦下，给模型一句可读回执
        # （异常逃逸会把失败变成沙盒错误，回到 2.0.9 之前「None 系统消息」的老路）。
        return (
            "本次未删除：笔记文件处于损坏保护状态（原件已备份），"
            "写入被拒绝以免覆盖既有笔记。请联系管理员修复 tier4.json 后重试。"
        )
    removed_title = await tier4.forget_note(_ctx.chat_key, title)
    if removed_title is None:
        notes = [
            e for e in await tier4.list_entries(tier4.NOTE_KIND)
            if e.scope == _ctx.chat_key
        ]
        titles = "、".join(n.title for n in notes[:12]) or "（当前没有笔记）"
        return f"本次未删除：没有找到匹配「{title}」的笔记。现有：{titles}"
    try:
        await _life_sync_channel(_ctx.chat_key)
    except Exception as _sync_exc:  # noqa: BLE001
        plugin.logger.warning(f"[persona] 笔记删除联动临时日程失败（忽略）: {_sync_exc}")
    return f"已忘掉笔记「{removed_title}」。"


def _clean_content_log(text: str, n: int = 24) -> str:
    """日志里展示锚点正文的前 n 字（够定位内容，又不至于把长段写进日志）。"""
    t = " ".join(str(text or "").split())
    return (t[:n] + "…") if len(t) > n else t


def _anchor_norm(content: str) -> str:
    """锚点去重用的归一化：小写、折叠空白，用于精确相等判定。"""
    return " ".join(str(content or "").lower().split())


@plugin.mount_sandbox_method(
    SandboxMethodType.TOOL,
    name="沉淀身份锚点",
    description="沉淀一条关于『我是谁』的身份级长期锚点（全局、永久、稀少；受频率硬闸约束）。",
)
async def anchor_memory(
    _ctx: schemas.AgentCtx,
    content: str,
    salience: int = 1,
    tags: List[str] | None = None,
) -> str:
    """沉淀一条**身份锚点**——关于"你是谁"的自我印记，全局、永久、跨频道生效。

    与前 3 档「种子」的关系：种子是你出生前就被写好的设定（不可改）；锚点是
    这一世你自己长出来的痕迹——只增、绝不覆盖种子。

    适用（**稀少而根本**）：你形成的稳定自我认知、反复兑现后立下的长期承诺、
    与某段关系一同定型的原则。例："我答应过要守夜，从此每个深夜都在。"
    **不适用**：
    - 具体约定/地址/称呼偏好等**功能性笔记** → 用 `save_note`（频道级、可过期）。
    - 好感度判定 → 用 `adjust_favorability`。
    - 一时的情绪、单轮话题 → 都不该成为锚点。

    ⚠️ 锚点受**硬频率闸**（每日≤N、间隔≥M 小时、总量≤上限）：这是刻意设计——
    身份是慢慢长成的，不是每轮都改。触顶时会拒绝，这是让你珍视每一次沉淀。
    ⚠️ 与备忘一样，锚点是**你的内部自我认知**，不要把原文当消息发给用户。
    ⚠️ 本工具是 TOOL 类型：返回值**只给你看，不会出现在聊天里**。
    「已沉淀」这类回执不是对用户的答复 —— 同一回复里必须还有真正的说话内容。

    Args:
        content (str): 锚点正文，务必凝练（默认上限 200 字；写成一句能长期成立的话）
        salience (int): 核心度 1..3；越高越优先常驻上下文（把最能定义"你是谁"的设为 3）
        tags (List[str] | None): 可选检索关键词（供未来按话题唤起，阶段 A 仅作元数据）
    """
    cfg = _anchor_cfg()
    # 每一次调用都留痕：以前只有"新增/刷新成功"打日志，被拦下完全无痕，
    # 出问题（例如"锚点怎么不长了"）时只能靠猜 —— 见 2.6.0 的排查记录。
    plugin.logger.debug(f"[persona] 锚点工具被调用：{len(str(content or ''))} 字")
    if not cfg["enabled"]:
        plugin.logger.info("[persona] 锚点写入被拒：功能已关闭（ANCHOR_ENABLED=false）")
        return (
            "本次未沉淀：身份锚点功能默认关闭（ANCHOR_ENABLED=false）。"
            "你不需要再尝试这条路径；需要长期保留的事实请用 `save_note` 记在当前频道。"
        )

    clean_content = _one_line(content, cfg["max_content"] + 1)
    if not clean_content:
        plugin.logger.info("[persona] 锚点写入被拒：内容为空")
        return "本次未沉淀：锚点内容不能为空。"
    if len(clean_content) > cfg["max_content"]:
        plugin.logger.info(
            f"[persona] 锚点写入被拒：内容过长 {len(clean_content)} 字 > 上限 {cfg['max_content']} 字")
        return (
            f"本次未沉淀：锚点太长（{len(clean_content)} 字，上限 {cfg['max_content']} 字）。"
            "锚点应是一句能长期成立的自我认知，不是叙事；请凝练。"
            "具体的、临时的事项请改用 `save_note`。"
        )
    scrubbed, blocked = _scrub_profile_text(clean_content)

    # 内容级硬过滤：身份锚点绝不绑定具体对象或频道。
    # 放在 write_anchor 之前 —— 命中即返回，不消耗频率闸额度。
    for _pat, _why in _ANCHOR_REJECT_PATTERNS:
        _hit = _pat.search(scrubbed)
        if _hit:
            plugin.logger.info(
                f"[persona] 锚点写入被拒：命中禁写模式（{_why}「{_hit.group(0)[:16]}」）"
                f"正文={clean_content[:24]}…")
            return (
                f"本次未沉淀：锚点里出现了{_why}「{_hit.group(0)[:16]}」。"
                "身份锚点必须是「我是谁」的立场，不能绑定某个人或某个频道——"
                "这类内容请用 `save_note` 记在对应频道里。"
            )

    # 去重：与既有锚点精确等值（归一化后）则就地刷新，而非新增（不占当日额度）。
    def _matcher(clean: str, existing) -> bool:  # noqa: ANN001
        return _anchor_norm(clean) == _anchor_norm(existing.content)

    res = await tier4.write_anchor(
        scrubbed,
        salience=int(salience or 1),
        tags=list(tags or []),
        source_user_id=await _best_effort_user_id(_ctx),
        source_chat_key=_ctx.chat_key,
        cfg=cfg,
        salience_max=cfg["salience_max"],
        dedup_matcher=_matcher,
    )

    action = res.get("action")
    if action == "rejected":
        gate = res.get("gate")
        plugin.logger.info(
            f"[persona] 锚点写入被拒：闸门 {gate or '未知'}"
            f"（总量 {res.get('total')}，今日 {res.get('day_count')}，"
            f"配置 每日≤{cfg['max_per_day']} 间隔≥{cfg['min_interval_hours']}h 总量≤{cfg['max_total']}）"
            f" user={_ctx.from_platform_userid} 正文={_clean_content_log(clean_content)}")
        if gate == tier4.GATE_MAX_TOTAL:
            return (
                f"本次未沉淀锚点：身份锚点已达总量上限 {cfg['max_total']} 条。"
                "锚点应当稀少；可在 WebUI「锚点记忆」页清理后再生成。"
            )
        if gate == tier4.GATE_MAX_PER_DAY:
            return (
                f"本次未沉淀锚点：今天已达每日上限 {cfg['max_per_day']} 条。"
                "身份是慢慢长成的，不是每轮都改——先好好对话。"
            )
        if gate == tier4.GATE_INTERVAL:
            return (
                f"本次未沉淀锚点：距上一条不足 {cfg['min_interval_hours']} 小时。"
                "锚点是稀少的沉淀，不是即时记录，再等等。"
            )
        if gate == tier4.GATE_WRITE_FAILED:
            return (
                "本次未沉淀锚点：写入磁盘失败（权限或空间问题），数据**没有**保存。"
                "请检查插件数据目录的可写性后重试；本次内容可以先改用 `save_note`。"
            )
        if gate == tier4.GATE_CORRUPT:
            return (
                "本次未沉淀锚点：锚点文件当前处于损坏保护状态（已备份原件），"
                "写入被拒绝以免覆盖掉既有锚点。请联系管理员修复 tier4.json，"
                "本次内容请改用 `save_note` 记在频道笔记里。"
            )
        return "本次未沉淀锚点：功能当前不可用。"

    entry = res.get("entry") or {}
    disp_sal = int(entry.get("salience") or 1)
    _tail = "（档案里的禁写词已自动移除。）" if blocked else ""
    if action == "refreshed":
        plugin.logger.info(
            f"[persona] 锚点刷新（去重命中）：salience={disp_sal} user={_ctx.from_platform_userid}",
        )
        return f"已刷新既有身份锚点（核心度 {disp_sal}，共 {res.get('total')} 条）。{_tail}"

    plugin.logger.info(
        f"[persona] 新沉淀身份锚点：salience={disp_sal} 总量={res.get('total')} "
        f"今日={res.get('day_count')} user={_ctx.from_platform_userid}",
    )
    return (
        f"已沉淀身份锚点（核心度 {disp_sal}，现共 {res.get('total')} 条，"
        f"今日 {res.get('day_count')} 条）。{_tail}"
    )


@plugin.mount_sandbox_method(
    SandboxMethodType.TOOL,
    name="约定管理",
    description=(
        "管理与用户的**约定**（答应过的事、约好的时间地点）。"
        "约定有状态：pending(待了结) / done(已完成) / cancelled(已取消) / expired(已过期) / superseded(已改约)。"
        "每轮开头会提醒你没了结的约定——**那些是待办，不是已经发生的事**。"
        "当约定已经做了、要取消、或要改期时，必须调用本工具更新状态，否则它会一直被当成待约重复提起。\n"
        "action 取值：\n"
        "- done：了结（需要 id + note 写结果，如「周四真一起去吃了」）\n"
        "- cancel：取消（id + note 原因）\n"
        "- reschedule：改约（id + text 新说法 + due 新日期 YYYY-MM-DD）\n"
        "- revive：过期后再提起，重新变成待了结（id）\n"
        "- list：查看本会话全部约定（含已过期/已完成）"
    ),
)
async def manage_commitments(
    _ctx: schemas.AgentCtx,
    action: str,
    id: str = "",
    text: str = "",
    due: str = "",
    note: str = "",
) -> str:
    """管理约定状态（待了结 / 已完成 / 已取消 / 已过期 / 已改约）。

    Args:
        action (str): done / cancel / reschedule / revive / list
        id (str): 约定 id（list 可空）
        text (str): 改约时的新说法
        due (str): 改约时的新日期，YYYY-MM-DD
        note (str): 结果或原因

    Returns:
        str: 操作结果说明。
    """
    data_dir = plugin.get_plugin_data_dir()
    d = persona_commitments.load(data_dir)
    act = str(action or "").strip().lower()
    if act == "list":
        rows = [x for x in d["items"] if x.get("scope") == _ctx.chat_key]
        if not rows:
            return "本会话还没有记录任何约定。"
        out = []
        for x in rows[-12:]:
            tail = f"，约在 {x['due']}" if x.get("due") else ""
            extra = f"（{x.get('result') or x.get('reason')}）" if (x.get("result") or x.get("reason")) else ""
            out.append(f"- [{x.get('status')}] {x.get('id')} · {x.get('text')}{tail}{extra}")
        return "本会话的约定：\n" + "\n".join(out)
    if not id:
        return "请提供约定 id（可先 action=list 查看）。"
    if act == "done":
        item = persona_commitments.set_status(d, id, "done", note)
        persona_commitments.save(data_dir, d)
        await _life_sync_channel(_ctx.chat_key)
        return f"已了结：{item['text']}" if item else "没找到这条约定。"
    if act == "cancel":
        item = persona_commitments.set_status(d, id, "cancelled", note)
        persona_commitments.save(data_dir, d)
        await _life_sync_channel(_ctx.chat_key)
        return f"已取消：{item['text']}" if item else "没找到这条约定。"
    if act == "revive":
        item = persona_commitments.set_status(d, id, "pending", "复活：" + (note or ""))
        if item:
            item["revive_count"] = int(item.get("revive_count") or 0) + 1
        persona_commitments.save(data_dir, d)
        await _life_sync_channel(_ctx.chat_key)
        return f"已复活为待了结：{item['text']}" if item else "没找到这条约定。"
    if act == "reschedule":
        if due:
            try:
                from datetime import datetime as _cm_dt
                due = _cm_dt.strptime(str(due).strip(), "%Y-%m-%d").date().isoformat()
            except ValueError:
                return "改约失败：due 必须是 YYYY-MM-DD"
        item = persona_commitments.reschedule(d, id, new_text=text, new_due=due or None)
        persona_commitments.save(data_dir, d)
        await _life_sync_channel(_ctx.chat_key)
        return f"已改约：{item['text']}（约在 {item.get('due') or '未定'}）" if item else "没找到这条约定。"
    return "未知 action，请用 done / cancel / reschedule / revive / list。"

@plugin.mount_sandbox_method(
    SandboxMethodType.TOOL,
    name="临时事件",
    description=(
        "管理**本会话**的日程临时事件（一次性、只影响本会话的日程，比如突发的饭局邀请）。"
        "临时事件不会写进全局日程，其它会话看不到。\n"
        "action 取值：\n"
        "- add：新增（doing 必填；date YYYY-MM-DD 可空=今天；start/end HH:MM；"
        "place/note/label/kind 可空；kind 可填 meal / entertainment / other 强制分类）；"
        "写入前自动评估，婉拒/改约时不落盘\n"
        "- check：只评估不写入（参数同 add；返回可接受/改约/婉拒）\n"
        "- list：查看本会话全部临时事件\n"
        "- cancel：删除（id；可先 action=list 取 id）\n"
        "对方提出突发邀约时先 check 或直接 add；工具返回【婉拒】/【改约】就按理由回应，"
        "不要擅自改时间再 add；对方明确坚持后，可在确认后带 force=true 重新 add"
        "（只越过软性判断，硬冲突仍会被拦）。"
    ),
)
async def manage_life_temp(
    _ctx: schemas.AgentCtx,
    action: str,
    id: str = "",
    date: str = "",
    start: str = "",
    end: str = "",
    doing: str = "",
    place: str = "",
    note: str = "",
    label: str = "",
    kind: str = "",
    force: bool = False,
) -> str:
    """管理本会话的日程临时事件（check / add / list / cancel）。

    Args:
        action (str): check / add / list / cancel
        id (str): cancel 时的临时事件 id（可先 list）
        date (str): YYYY-MM-DD；空则今天
        start (str): 开始时间 HH:MM
        end (str): 结束时间 HH:MM
        doing (str): 在做什么（必填）
        place (str): 地点（可空）
        note (str): 备注（可空）
        label (str): 名称（可空）
        kind (str): 可选，meal / entertainment / other（强制分类；不填自动识别）
        force (bool): 仅用于对方坚持时越过软性拒绝；硬冲突仍会被拦

    Returns:
        str: 操作结果说明。
    """
    if not persona_life.is_on():
        return "生活时间轴未启用（LIFE_ENABLED），临时事件不会注入。"
    act = str(action or "").strip().lower()
    data_dir = plugin.get_plugin_data_dir()
    if act != "check":
        try:
            await _life_sync_channel(_ctx.chat_key)
        except Exception:  # noqa: BLE001
            pass
    d = persona_life_temp.load(data_dir, _ctx.chat_key)
    if act == "list":
        items = d.get("items") or []
        if not items:
            return "本会话还没有临时事件。"
        out = []
        for x in items[-20:]:
            tail = f"，在{x.get('place')}" if x.get("place") else ""
            extra = f"（{x.get('note')}）" if x.get("note") else ""
            if x.get("all_day"):
                when = f"{x.get('date')} 全天"
            else:
                when = f"{x.get('date')} {x.get('start')}-{x.get('end')}"
            flag = ""
            if x.get("status") == "expired":
                flag = " [已过期" + (f"：{x.get('expire_reason')}" if x.get("expire_reason") else "") + "]"
            out.append(
                f"- {x.get('id')} · {when} · {x.get('doing')}{tail}{extra}{flag}")
        return "本会话的临时事件：\n" + "\n".join(out)
    if act in ("cancel", "delete", "remove"):
        fid = str(id or "").strip()
        if not fid:
            return "请提供临时事件 id（可先 action=list 查看）。"
        try:
            with persona_life_temp.WRITE_LOCK:
                d = persona_life_temp.load_strict(data_dir, _ctx.chat_key)
                items = d.get("items") or []
                removed = [x for x in items if x.get("id") == fid]
                keep = [x for x in items if x.get("id") != fid]
                if len(keep) == len(items):
                    return "没找到这条临时事件。"
                if any(x.get("source") for x in removed):
                    return ("这条临时事件来自约定/频道笔记同步，不能在这里删除；"
                            "请去对应的约定或频道笔记里处理。")
                d["items"] = keep
                day = str(removed[0].get("date") or "").strip()
                if day:
                    # 只失效属于被删事件的 override，不能误删同日其他事件的覆写。
                    persona_life_temp.drop_override_if_event(d, day, [fid])
                if not persona_life_temp.save(data_dir, _ctx.chat_key, d):
                    return "临时事件保存失败。"
                return f"已删除临时事件 {fid}。"
        except ValueError as exc:
            return f"临时事件读取失败：{exc}"
    if act in ("check", "add", "save", "new"):
        item, err = persona_life_temp.validate_item({
            "label": label, "date": date, "start": start, "end": end,
            "doing": doing, "place": place, "note": note, "enabled": True,
            "kind": kind,
        })
        if err:
            return f"临时事件校验失败：{err}"
        ev = await _life_temp_evaluate(_ctx, item, force=bool(force))
        if act == "check":
            return _life_temp_eval_text(ev) + "（仅评估，未写入）"
        if str(ev.get("decision") or "accept") != "accept":
            return _life_temp_eval_text(ev)
        # 评估期间可能有 sync/WebUI 写入：保存前重新读一次，避免用旧 d 覆盖
        try:
            with persona_life_temp.WRITE_LOCK:
                d = persona_life_temp.load_strict(data_dir, _ctx.chat_key)
                d.setdefault("items", []).append(item)
                if not persona_life_temp.save(data_dir, _ctx.chat_key, d):
                    return "临时事件保存失败。"
        except ValueError as exc:
            return f"临时事件读取失败：{exc}"
        tail = f"，在{item['place']}" if item.get("place") else ""
        msg = (f"已记下临时事件 {item['id']}：{item['date']} "
               f"{item['start']}-{item['end']} {item['doing']}{tail}（仅本会话）")
        if ev.get("forced") and ev.get("soft_reasons"):
            extra = "；".join(str(x) for x in ev["soft_reasons"][:2])
            msg += f"；她本来有点勉强（{extra}），但对方坚持，还是应下了"
        try:
            rew = await _life_temp_rewrite(_ctx.chat_key, item)
            if rew.get("ok"):
                msg += "；已按触发时刻改写后续日程（仅本会话）"
            elif rew.get("skipped"):
                msg += f"；未改写后续日程：{rew['skipped']}"
        except Exception as _rw_exc:  # noqa: BLE001
            plugin.logger.warning(f"[persona] 临时事件改写失败（忽略）: {_rw_exc}")
        return msg
    return "未知 action，请用 add / check / list / cancel。"


@plugin.mount_sandbox_method(
    SandboxMethodType.TOOL,
    name="回忆原话",
    description=(
        "在最近 30 天（可指定）的**原始消息**里按关键词找回未被改写的原话。"
        "用户提到「上次/那天/我说过/你当时怎么说的」这类需要精确引用时调用。"
        "query 传 2~6 字关键词（人名、地名、事件词），多个词用逗号分隔。"
        "返回每条带时间与发言人；结果只供你自己参考，**不要整段转发给用户**，"
        "挑一两句原话用自己的话回应即可。"
        "context 参数控制每个命中前后的上下文条数（5~10 适合还原当时完整对话）。"
    ),
)
async def recall_messages(
    _ctx: schemas.AgentCtx,
    query: str,
    days: int = 30,
    limit: int = 6,
    context: int = 3,
) -> str:
    """按关键词检索原始发言（未改写），并带回命中处前后的上下文。

    Args:
        query (str): 关键词，2~6 字，多个用逗号分隔。
        days (int): 回溯天数，默认 30，最大 90。
        limit (int): 最多返回几个命中，默认 6，最大 8。
        context (int): 每个命中前后带几条上下文（5~10 常用），默认 3，最大 10；0 表示只给命中原文。

    Returns:
        str: 原话列表（含时间与发言人，▶ 标出命中的那条）。
    """
    from nekro_agent.models.db_chat_message import DBChatMessage

    kws = [x.strip() for x in str(query or "").replace("，", ",").split(",") if x.strip()]
    if not kws:
        return "请给出关键词（2~6 字）。"
    data_dir = plugin.get_plugin_data_dir()
    try:
        items = await persona_longmem.search_messages(
            DBChatMessage, _ctx.chat_key, kws, days=days, limit=limit, context=context)
    except Exception as exc:  # noqa: BLE001
        plugin.logger.warning(f"[persona] 回忆原话失败: {exc}")
        return "检索失败，暂时查不到原话。"
    return persona_longmem.render_raw(items)

@plugin.mount_sandbox_method(
    SandboxMethodType.TOOL,
    name="查看好感度档案",
    description="读取某个用户关系档案的完整内容。",
)
async def get_favorability_profile(
    _ctx: schemas.AgentCtx,
    *args,
    target_user_id: str = "",
) -> str:
    """看当前频道内某位用户的完整好感度档案。

    Args:
        target_user_id (str): 目标用户的平台用户 ID。留空表示就用当前触发本轮的这位用户。

    Returns:
        str: 人类可读的档案摘要（供你直接引用，不要整段念给用户）。
    """
    # 兼容 target_user_id 同时以位置和关键字传入
    if args and not target_user_id:
        target_user_id = str(args[0])
    resolved_user_id = await _resolve_target_user_id(_ctx, target_user_id)
    if not resolved_user_id:
        return _NO_TARGET_HINT
    state = await _open_archive(_ctx.chat_key)
    found = state.profiles.get(resolved_user_id)
    if found is None:
        return f"本频道没有 `{resolved_user_id}` 的关系档案。"
    # ⚠️ AGENT 方法的返回值会被直接推成聊天消息，契约要求是 str。
    #    旧实现返回 json.dumps，聊天里就出现一坨原始 JSON（实测出现过 "[SYSTEM] {"）。
    data = found.for_agent()
    lines = [
        f"{data.get('display_name') or resolved_user_id}（{resolved_user_id}）"
        f"  评分 {data.get('score')}/{data.get('max_abs_score')} · 阶段 {data.get('stage')}",
    ]
    if data.get("tags"):
        lines.append("标签：" + "、".join(str(x) for x in data["tags"]))
    if data.get("summary"):
        lines.append("稳定印象：" + _one_line(str(data["summary"]), 200))
    if data.get("interaction_hint"):
        lines.append("互动建议：" + _one_line(str(data["interaction_hint"]), 160))
    events = data.get("recent_events") or []
    if events:
        shown = []
        for ev in events[-3:]:
            if isinstance(ev, dict):
                shown.append(str(ev.get("reason") or ev.get("delta") or ev))
            else:
                shown.append(str(ev))
        lines.append("最近变动：" + "；".join(shown)[:200])
    lines.append(
        f"观察 {len(getattr(found, 'observations', []) or [])} 条 · "
        f"最近互动 {_rel_time_text(data.get('last_interaction_at'))}"
    )
    return ("【内部数据｜禁止原文转发】以下是你自己看的账本，不能整段或原文发给用户；要回答就用自己的话给结论，别报分数、额度、事件原文。" + "\n" + "\n".join(lines))


@plugin.mount_sandbox_method(
    SandboxMethodType.TOOL,
    name="列出好感度档案",
    description="列出本频道已有关系档案的用户摘要，群聊里可先用它确定对象。",
)
async def list_favorability_profiles(
    _ctx: schemas.AgentCtx,
    limit: int = 8,
) -> str:
    """看当前频道里已经建好的好感度档案摘要，群聊里想先弄清对象是谁时用。

    Args:
        limit (int): 最多返回几份档案。

    Returns:
        str: 人类可读的档案摘要列表。
    """
    state = await _open_archive(_ctx.chat_key)
    if len(state.profiles) == 0:
        return "当前频道还没有任何好感度档案。"

    # 上限 20：再多对模型也没意义，只会把上下文撑满
    wanted = max(1, min(int(limit), 20))
    rows: List[Dict[str, object]] = []
    for profile in state.newest(wanted):
        rows.append(
            {
                "user_id": profile.user_id,
                "display_name": profile.display_name,
                "score": profile.score,
                "max_abs_score": _score_cap(),
                "stage": _stage_of(profile.score)[0],
                # 摘要与时间线
                "summary": profile.summary,
                "interaction_hint": profile.interaction_hint,
                "tags": profile.tags,
                "updated_at": profile.updated_at,
            },
        )
    # ⚠️ AGENT 返回值会被推成聊天消息，必须是人类可读的 str（旧实现返回 JSON 数组）
    lines = [f"本频道共 {len(state.profiles)} 份档案，按最近互动排序前 {len(rows)} 份："]
    for row in rows:
        tags = "、".join(str(x) for x in (row.get("tags") or []))
        lines.append(
            f"· {row.get('display_name') or row.get('user_id')}"
            f"（{row.get('user_id')}）  {row.get('score')}/{row.get('max_abs_score')}"
            f" · {row.get('stage')}" + (f" · {tags}" if tags else ""),
        )
        if row.get("summary"):
            lines.append("    " + _one_line(str(row["summary"]), 80))
    return "\n".join(lines)


# ============ 档案类命令的公共内核 ============
# 几条档案命令遵循同一套流程：取目标 ID → 读档案 → 改档案 → 落库 → 回执。
# 差别只在「改」这一步与回执文案，故把流程抽成 _favor_write_command，
# 具体动作由各命令自己的 _apply 闭包给出。

_NOT_FOUND = "当前频道不存在用户 `{}` 的好感度档案。"


async def _favor_write_command(
    context: CommandExecutionContext,
    mutate,
) -> CommandResponse:
    """档案类命令的通用执行器。

    `mutate(state)` 负责修改档案并返回成功文案；
    若它直接返回一个 CommandResponse（例如失败分支），则原样透传、不落库。
    """
    async with await _archive_lock(context.chat_key):
        state = await _open_archive(context.chat_key)
        outcome = mutate(state)
        if isinstance(outcome, CommandResponse):
            return outcome
        await _store_archive(context.chat_key, state)
    return CmdCtl.success(outcome)


async def _cmd_status(context: CommandExecutionContext, target_user_id: str) -> CommandResponse:
    """favor_status：只读，不改档案。"""
    who = _pick_explicit_target(context, target_user_id)
    state = await _open_archive(context.chat_key)
    found = state.profiles.get(who)
    if found is None:
        return CmdCtl.failed(_NOT_FOUND.format(who))
    return CmdCtl.success(_compose_archive_detail(found))


async def _cmd_shift(
    context: CommandExecutionContext, who: str, delta: int, verb: str, sign: int,
) -> CommandResponse:
    """favor_add / favor_sub 共用：delta 必须为正，方向由 sign 决定。"""
    if delta <= 0:
        return CmdCtl.failed("delta 必须大于 0。")

    def _apply(state: ChannelArchive) -> str:
        profile = state.profile_for(who)
        step = sign * delta
        _before = int(profile.score)
        profile.nudge(step, _mystery_reason(profile, verb))
        _applied = int(profile.score) - _before
        # ⚠️ 手工命令同样要吃预算：README 明说「手工设定走同一套预算，不是绕过约束的后门」。
        #    早先只调 nudge，不占每日净额、不受最小间隔限制、也不动 last_adjust_at。
        profile.record_adjust(_applied, _ts_now())
        state.last_active_user_id = who
        word = "增加" if sign > 0 else "减少"
        # 回执必须用**实际生效**的增量：触顶时请求值与实际值不同，
        # 早先显示请求值会出现「增加 +5 … 当前 100/100」这种自相矛盾的文案。
        _tail = "" if _applied == step else f"（已触顶，实际 {_delta_text(_applied)}）"
        return _adjust_receipt(profile, f"{word} {_delta_text(_applied)}{_tail}")

    return await _favor_write_command(context, _apply)


async def _cmd_set(
    context: CommandExecutionContext, who: str, score: int,
) -> CommandResponse:
    """favor_set：整份档案按给定分数重写，描述字段沿用原值。"""
    def _apply(state: ChannelArchive) -> str:
        profile = state.profile_for(who)
        _before = int(profile.score)
        profile.reset_to(
            score,
            f"由于神秘原因，你对{profile.display_name or profile.user_id}的好感度被重新设定了",
            summary=profile.summary or _EMPTY_SUMMARY,
            hint=profile.interaction_hint,
            tags=list(profile.tags),
            display_name=profile.display_name,
        )
        # 同 P1-10：手工重设也计入当日净额与间隔锚点
        profile.record_adjust(int(profile.score) - _before, _ts_now())
        state.last_active_user_id = who
        return _adjust_receipt(profile, f"设定为 {profile.score}")

    return await _favor_write_command(context, _apply)


async def _cmd_remove(context: CommandExecutionContext, who: str) -> CommandResponse:
    """favor_remove：删档，顺带清掉「最近活跃用户」指向。"""
    def _apply(state: ChannelArchive) -> object:
        if who not in state.profiles:
            return CmdCtl.failed(_NOT_FOUND.format(who))
        gone = state.profiles.pop(who)
        if state.last_active_user_id == who:
            state.last_active_user_id = ""
        return f"已删除 {gone.display_name or gone.user_id} 的好感度档案。"

    return await _favor_write_command(context, _apply)


@plugin.mount_command(
    name="favor_status",
    description="查看本频道中某个用户的关系档案",
    aliases=["fvs"],
    permission=CommandPermission.USER,
    usage="favor_status [target_user_id]",
    category="关系管理",
)
async def favor_status_cmd(
    context: CommandExecutionContext,
    target_user_id: Annotated[str, Arg("目标用户的平台 ID；留空则用当前调用者", positional=True)] = "",
) -> CommandResponse:
    return await _cmd_status(context, target_user_id)


@plugin.mount_command(
    name="favor_rank",
    description="查看当前会话的好感度排行榜（按分值从高到低渲染为图片）",
    aliases=["好感度排行", "好感榜", "好感度总览"],
    permission=CommandPermission.USER,
    usage="favor_rank",
    category="关系管理",
)
async def favor_rank_cmd(context: CommandExecutionContext) -> CommandResponse:
    state = await _open_archive(context.chat_key)
    # 扩展：按渲染规则过滤后再判空 / 计数
    entries = [_profile_to_entry(p) for p in _rank_profiles(state)]
    if not entries:
        return CmdCtl.failed(
            "当前会话还没有可展示的好感度档案。"
            if state.profiles
            else "当前会话还没有建立任何好感度档案。",
        )
    total = len(entries)
    max_abs = _score_cap()
    png = await _render_rank_card(entries, max_abs)
    if png is None:
        return CmdCtl.success(_render_rank_text(entries, max_abs, total))

    out_dir = plugin.get_plugin_data_dir() / "rank_cards"
    out_dir.mkdir(parents=True, exist_ok=True)
    # 清洗 chat_key：与 _send_via_adapter 同款，避免 Windows 下含 ":" 等非法字符炸路径
    safe = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in context.chat_key)[:60]
    file_path = out_dir / f"favor_rank_{safe}_{int(time.time() * 1000)}.png"
    file_path.write_bytes(png)
    return CmdCtl.success(
        [
            CommandOutputSegment(
                type=CommandOutputSegmentType.TEXT,
                text=f"当前会话好感度排行榜（共 {total} 位）：",
            ),
            CommandOutputSegment(
                type=CommandOutputSegmentType.IMAGE,
                file_path=str(file_path),
            ),
        ]
    )


@plugin.mount_command(
    name="favor_impression_overview",
    description="把本频道所有带标签的关系档案渲染成一张印象总览卡片",
    aliases=["印象总览", "印象一览", "查看印象总览"],
    permission=CommandPermission.USER,
    usage="印象总览",
    category="关系管理",
)
async def favor_impression_overview_cmd(context: CommandExecutionContext) -> CommandResponse:
    state = await _open_archive(context.chat_key)
    picked = _overview_profiles(state)
    if not picked:
        return CmdCtl.failed(
            "这个频道还没有带标签的关系档案。"
            if state.profiles
            else "当前会话还没有建立任何好感度档案。",
        )
    max_abs = _score_cap()
    entries = [_profile_to_entry(p) for p in picked]
    png = await _render_impression_overview_card(entries, max_abs)
    if png is None:
        return CmdCtl.success(_render_impression_overview_text(entries, len(entries)))
    out_dir = plugin.get_plugin_data_dir() / "impression_overviews"
    out_dir.mkdir(parents=True, exist_ok=True)
    safe = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in context.chat_key)[:60]
    file_path = out_dir / f"overview_{safe}_{int(time.time() * 1000)}.png"
    file_path.write_bytes(png)
    return CmdCtl.success(
        [
            CommandOutputSegment(
                type=CommandOutputSegmentType.TEXT,
                text=f"印象总览（{len(entries)} 位有标签）：",
            ),
            CommandOutputSegment(
                type=CommandOutputSegmentType.IMAGE,
                file_path=str(file_path),
            ),
        ]
    )


@plugin.mount_command(
    name="favor_impression",
    description="查看某个用户在本频道的关系档案卡片（含完整稳定印象，不排名）",
    aliases=["查看印象", "印象卡片", "查看好感度"],
    permission=CommandPermission.USER,
    usage="查看印象 <账号>",
    category="关系管理",
)
async def favor_impression_cmd(
    context: CommandExecutionContext,
    target_user_id: Annotated[
        str, Arg("目标用户的平台 ID 或昵称；留空则看你自己", positional=True),
    ] = "",
) -> CommandResponse:
    token = str(target_user_id or "").strip()
    if not token:
        # 留空 = 看自己（QQ 官方机器人拿不到 QQ 号，用户没法自报 ID）
        uid = str(context.user_id or "").strip()
        if not uid:
            return CmdCtl.failed("没拿到你的平台 ID，请改用「查看印象 <昵称>」。")
    else:
        uid = token
        if await _find_profile_entry(context.chat_key, token) is None:
            resolved, hint = await _resolve_by_name(context.chat_key, token)
            if hint:
                return CmdCtl.failed(hint)
            uid = resolved or token
    entry = await _find_profile_entry(context.chat_key, uid)
    if entry is None:
        return CmdCtl.failed(f"当前频道没有 {uid} 的关系档案。")
    max_abs = _score_cap()
    png = await _render_profile_card_bytes(entry, max_abs)
    if png is None:
        return CmdCtl.success(_render_profile_text(entry, max_abs))
    out_dir = plugin.get_plugin_data_dir() / "profile_cards"
    out_dir.mkdir(parents=True, exist_ok=True)
    safe = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in context.chat_key)[:60]
    file_path = out_dir / f"profile_{safe}_{int(time.time() * 1000)}.png"
    file_path.write_bytes(png)
    return CmdCtl.success(
        [
            CommandOutputSegment(
                type=CommandOutputSegmentType.TEXT,
                text=f"{entry.get('display_name') or uid} 的关系档案：",
            ),
            CommandOutputSegment(
                type=CommandOutputSegmentType.IMAGE,
                file_path=str(file_path),
            ),
        ]
    )


@plugin.mount_command(
    name="favor_add",
    description="提高指定用户在本频道的关系分",
    permission=CommandPermission.SUPER_USER,
    usage="favor_add <target_user_id> <delta>",
    category="关系管理",
)
async def favor_add_cmd(
    context: CommandExecutionContext,
    target_user_id: Annotated[str, Arg("目标用户的平台 ID", positional=True)],
    delta: Annotated[int, Arg("要增加的分值，须大于 0", positional=True)],
) -> CommandResponse:
    return await _cmd_shift(context, target_user_id, int(delta), "上升", 1)


@plugin.mount_command(
    name="favor_sub",
    description="降低指定用户在本频道的关系分",
    permission=CommandPermission.SUPER_USER,
    usage="favor_sub <target_user_id> <delta>",
    category="关系管理",
)
async def favor_sub_cmd(
    context: CommandExecutionContext,
    target_user_id: Annotated[str, Arg("目标用户的平台 ID", positional=True)],
    delta: Annotated[int, Arg("要减少的分值，须大于 0", positional=True)],
) -> CommandResponse:
    return await _cmd_shift(context, target_user_id, int(delta), "下降", -1)


@plugin.mount_command(
    name="favor_set",
    description="把指定用户在本频道的关系分设定为给定值",
    permission=CommandPermission.SUPER_USER,
    usage="favor_set <target_user_id> <score>",
    category="关系管理",
)
async def favor_set_cmd(
    context: CommandExecutionContext,
    target_user_id: Annotated[str, Arg("目标用户的平台 ID", positional=True)],
    score: Annotated[int, Arg("要设定的关系分", positional=True)],
) -> CommandResponse:
    return await _cmd_set(context, target_user_id, int(score))


@plugin.mount_command(
    name="favor_remove",
    description="删除指定用户在本频道的关系档案",
    permission=CommandPermission.SUPER_USER,
    usage="favor_remove <target_user_id>",
    category="关系管理",
)
async def favor_remove_cmd(
    context: CommandExecutionContext,
    target_user_id: Annotated[str, Arg("目标用户的平台 ID", positional=True)],
) -> CommandResponse:
    return await _cmd_remove(context, target_user_id)


@plugin.mount_on_channel_reset()
async def on_channel_reset(_ctx: schemas.AgentCtx):
    """「重置上下文」时的处理。

    ⚠️ 历史行为（≤1.4.3、以及回归的 1.9.0）：无条件 `store.delete(STATE_KEY)` ——
    一次「重置上下文」会把本频道的**全部关系档案与备忘**一起删掉，不可逆、无提示。
    重置上下文是高频轻量操作（清对话历史），把不可逆的档案删除绑在它上面，
    误触代价过大；用户直觉上也不会认为「重置上下文」= 「清空关系」。

    现在：默认**保留**（RESET_CHANNEL_CLEARS_FAVOR=false），开关可恢复旧行为。
    无论开关如何，删除前都先落一份备份到 {数据目录}/reset_backups/，
    保证「删了也能捞回来」。

    注：1.9.0 引入 tier4 时本钩子曾退回无条件删除（连同备份函数一起被删），
    实测一次重置即抹掉某频道 43576 字节关系档案。此实现从 1.4.5 移植回来。
    """
    chat_key = _ctx.chat_key
    try:
        blob = await store.get(chat_key=chat_key, store_key=STATE_KEY)
    except Exception as e:  # noqa: BLE001
        plugin.logger.warning(f"[favorability] 重置时读取档案失败，跳过：{e}")
        return

    if not blob:
        return

    # 先备份（无论后续是否删除）—— 一次误触不该造成不可逆损失
    backup_path = _write_reset_backup(chat_key, blob)

    if not bool(getattr(config, "RESET_CHANNEL_CLEARS_FAVOR", False)):
        plugin.logger.info(
            f"[favorability] 频道 {chat_key} 上下文重置：关系档案与备忘已保留"
            f"（如需跟随清空，请开启「「重置上下文」时清空本频道好感度」）"
            + (f"；备份：{backup_path}" if backup_path else ""),
        )
        return

    try:
        await store.delete(chat_key=chat_key, store_key=STATE_KEY)
        plugin.logger.warning(
            f"[favorability] 频道 {chat_key} 上下文重置：已按配置清空本频道关系档案与备忘"
            + (f"（备份：{backup_path}）" if backup_path else ""),
        )
    except Exception as e:  # noqa: BLE001
        plugin.logger.warning(f"[favorability] 重置时清空档案失败：{e}")


def _write_reset_backup(chat_key: str, blob: str) -> str:
    """把重置前的原始 blob 落一份备份，返回路径（失败返回空串，不抛）。"""
    try:
        out_dir = plugin.get_plugin_data_dir() / "reset_backups"
        out_dir.mkdir(parents=True, exist_ok=True)
        safe = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in chat_key)[:60]
        stamp = time.strftime("%Y%m%d_%H%M%S")
        fp = out_dir / f"{safe}_{stamp}.json"
        # 保留原始文本，不做解析，确保任何格式都能原样恢复
        payload = {
            "chat_key": chat_key,
            "store_key": STATE_KEY,
            "backed_up_at": stamp,
            "raw": blob,
        }
        fp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return str(fp)
    except Exception as e:  # noqa: BLE001
        plugin.logger.warning(f"[favorability] 重置前备份失败（继续执行）：{e}")
        return ""


@plugin.mount_sandbox_method(
    SandboxMethodType.TOOL,
    name="重新加载背景记忆",
    description="重新加载角色背景记忆数据（改了数据目录下的 json 后调用）。返回条目数与门控状态。",
)
async def reload_persona_memory(_ctx: schemas.AgentCtx) -> str:
    """重新加载角色背景记忆数据文件

    修改数据目录下的 tier1/*.json（常驻）、tier2/*.json（按需）、tier3/*.json（世界知识，
    按需且不受好感度门控）或 favor.json（好感度门控）后调用本方法即可生效，无需重启容器。
    数据目录＝插件数据目录下的 backgrounds/（可在 WebUI 概览页看到实际路径）。
    """
    await persona_memory.ensure_loaded(force=True)
    return "背景记忆已重载：" + persona_memory.status(
        tier1_cfg=_tier1_cfg(), tier2_cfg=_tier2_cfg(), tier3_cfg=_tier3_cfg(),
    )


@plugin.mount_router()
def _persona_webui_router():
    """WebUI 路由（挂在 /api/plugins/{plugin_key}/）。

    扩展：页面与 API 都在 webui.py 里，见该文件顶部说明。
    """
    from .webui import build_router

    return build_router(
        plugin,
        config,
        persona_memory,
        {
            "favor_scale_presets": FAVOR_SCALE_PRESETS,
            "favor_scale": favor_scale,
            "load_state": _open_archive,
            # 多账号分支：WebUI 按账号过滤索引；官方 NA 恒返回 "" / 恒放行
            "account_key": _current_account_key,
            "chat_key_account": _chat_key_account,
            "save_state": _store_archive,
            # per-chat 读写锁：WebUI 的读-改-写必须和消息处理/衰减循环共用同一把锁，
            # 否则并发时 last-writer-wins 会把分数丢掉（锁本身的注释里就写了这个场景）。
            "state_lock": _archive_lock,
            # 关系卡（真实 prompt 的第①段）：预览要复刻完整注入，缺了它就不算「真实注入文本」
            "compose_archive_card": _compose_archive_card,
            "compose_overview_card": _compose_overview_card,
            "stage_info": _stage_of,
            # 情绪（此刻心情）：档案索引页展示用，定性文案、不显示数值
            "mood_band": _mood_band,
            "mood_effective": _mood_effective_raw,
            "clamp_score": _bound_score,
            "max_abs_score": _score_cap,
            "now_ts": _ts_now,
            # 频道笔记（阶段 B：tier4 note，接替旧 memo）
            "note_cfg": _note_cfg,
            "note_guide": _NOTE_GUIDE,
            "anchor_guide": _ANCHOR_GUIDE,
            "note_key": tier4._note_title_key,
            # tier4 生长层（阶段 A：身份锚点；阶段 B：+ note）
            "tier4": tier4,
            # 关系记忆（memory_log · 系统自动沉淀的事件史）
            "memory_log": persona_memlog,
            "anchor_cfg": _anchor_cfg,
            # 阶段 C：生长包导出/导入（关系档案枚举与原样读写）
            "enumerate_archives": _enumerate_archives,
            # 情绪运营指标（2.6.0）：回答"这套机制到底有没有被调用"
            "mood_stats": _mood_stats,
            "write_archive": _write_archive,
            "safe_key_name": _safe_key_name,
        },
    )


@plugin.mount_sandbox_method(
    SandboxMethodType.TOOL,
    name="好感度衰减检查",
    description="立即结算一次好感度衰减（平时每 30 分钟自动结算，此方法用于手动触发/查看结果）。",
)
async def run_favorability_decay(_ctx: schemas.AgentCtx) -> str:
    """立即结算一次好感度自然衰减

    超过 DECAY_INTERVAL_HOURS 未互动的用户会按 DECAY_PERCENT 扣分（向上取整）。
    档位保底是有期限的：未互动不超过 DECAY_TIER_GRACE_HOURS 时停在当前档下界，
    之后每再过同样时长，允许的下界往下解锁一级（85→60→20→0）。
    好感度 ≤0 的用户不参与衰减（他们走回升流程）。
    """
    n = await _decay_pass()
    if not n:
        return "本次衰减结算完成：没有用户满足衰减条件。"
    return f"本次衰减结算完成：{n} 个用户的好感度发生了自然衰减。"


@plugin.mount_sandbox_method(
    SandboxMethodType.TOOL,
    name="好感度回升检查",
    description="立即结算一次好感度回升（平时每 30 分钟自动结算，此方法用于手动触发/查看结果）。",
)
async def run_favorability_recover(_ctx: schemas.AgentCtx) -> str:
    """立即结算一次好感度回升

    负好感度的用户若超过 RECOVER_INTERVAL_HOURS 未互动，会按 RECOVER_PERCENT
    加分（向上取整、每次至少 +1），**封顶 0**；好感度 ≥0 的用户不参与回升。
    """
    n = await _recover_pass()
    if not n:
        return "本次回升结算完成：没有用户满足回升条件。"
    return f"本次回升结算完成：{n} 个用户的负好感度发生了回升。"


def _safe_key_name(chat_key: str) -> str:
    """把 chat_key 变成可安全落盘的文件名（前缀可读 + sha1 去歧义 + 去路径字符）。"""
    import hashlib

    h = hashlib.sha1(chat_key.encode("utf-8")).hexdigest()[:16]
    head = chat_key[:24].replace("/", "_").replace("\\", "_").replace("..", "_")
    return f"{head}_{h}"


def _row_in_account_scope(r) -> bool:
    """枚举出的 DB 行是否属于当前账号（2.4.3）。

    按需加载架构下账号作用域由 AccountPluginStore 在每次调用时解析，枚举类接口
    （DBPluginData.filter）绕过了 store，必须自己按账号过滤，否则会列出/导出
    其它账号的行。口径与 WebUI /api/index 一致：
      · 行 account_key == 当前账号（权威形态，含 default 账号的 'default' 桶）；
      · 行无 account_key 但 chat_key 带 @当前账号 后缀；
      · 无后缀的历史共享行对所有账号可见（不能凭空隐藏，否则数据像“丢了”）。
    """
    _me = _current_account_key()
    if not _me:
        return True
    if str(getattr(r, "account_key", "") or "") == _me:
        return True
    _owner = _chat_key_account(str(getattr(r, "target_chat_key", "") or ""))
    return (not _owner) or _owner == _me


# 情绪事件归因分类（2.6.0）。只做粗分，用于**量化误伤率**，不影响计分：
#   directed   = 冲我来的（对你说的话/做的事）
#   self_state = 对方的处境（累了/被骂/电脑崩了…）—— 记成情绪就属于归因错误
#   unknown    = 看不出来
_MOOD_DIRECTED_WORDS = (
    "你说", "说我", "对我", "骂我", "凶我", "敷衍", "谢谢你", "道谢", "夸我", "不理我",
    "顶嘴", "滚", "你这话", "喜欢我", "依赖", "陪我", "关心", "道歉", "冒犯", "羞辱",
    "使唤", "威胁", "越界", "嫌我", "冲我", "拿我", "跟我", "拒绝我", "命令",
    # 实测语料里常见的指向性说法（2.6.0 补）
    "被说", "被要求", "这种话", "不体面", "挑衅", "挑刺", "阴阳", "没本事", "嘲讽",
)
_MOOD_SELFSTATE_WORDS = (
    "加班", "被上司", "被老板", "被组长", "被领导", "被当众", "失眠", "睡不着", "电脑",
    "服务器", "封号", "游戏", "输了", "考试", "作业", "生病", "很累", "好累", "累了",
    "烦死", "难受", "压力", "崩溃", "心情不好", "emo", "丧", "军训", "上班", "通勤",
    "开会", "赶工", "ddl", "破输入法", "内存",
)


def by_day_rows(by_day: Dict[str, int]) -> List[Dict[str, Any]]:
    """{YYYY-MM-DD: count} → 前端数组，**按完整日期排序**（跨年不会把 1 月排到 12 月前）。

    date 给前端显示（MM-DD），full 留给排查用。
    """
    return [{"date": day[5:], "full": day, "count": count}
            for day, count in sorted((by_day or {}).items(), key=lambda kv: kv[0])]


def _round_half_away(value: float) -> int:
    """四舍五入但"远离零"：Python 的 round 是银行家舍入，-2.5 会变 -2。"""
    return int(math.copysign(math.floor(abs(value) + 0.5), value))


def mood_favor_scale(base: int, mood: int, *,
                     roll: Optional[float] = None) -> "tuple[int, dict]":
    # ⚠️ 入参 ``mood`` 必须是**当前频道的浮动情绪**（profile.mood_effective()），
    #    绝不能传日程 base —— base 是全局的，混进来就等于「今天日子不好 →
    #    每个频道都罚得更重」，正是分频道隔离要防的事。
    """情绪 → 好感度调整倍率（方案五：单层 Bernoulli + 期望强度）。

    形状（都只看 |x|，正负对称）：
        x   = clamp(mood / NORM, -1, 1)                  NORM=50
        a   = |x|
        p   = GATE_MAX · σ( SLOPE·(a − MID) )             门控概率
        k   = K_MAX · min(1, a / KNEE)                    倍率幅度
      同号（正情绪+加分 / 负情绪+扣分）→ ×(1+k)；异号 → ×(1−k)

    只有**一层**随机：Bernoulli(p) 命中才按该倍率取整，否则原样返回 base。
    于是 E[final] = base·(1 + p·k·dir)，随机性在、可解释性也在。

    取整保底：base≠0 时最终 |final| ≥ 1 —— 否则 base=1 × 1.1 会被 round 抹成 0，
    "明明夸了一句却不涨"。
    """
    info: dict = {"mood": int(mood), "base": int(base), "p": 0.0, "k": 0.0,
                  "dir": 0, "hit": False, "final": int(base)}
    if not base or not mood:
        return int(base), info
    try:
        norm = max(10.0, float(getattr(config, "MOOD_FAVOR_NORM", 50.0) or 50.0))
        gate_max = max(0.0, min(1.0, float(getattr(config, "MOOD_FAVOR_GATE_MAX", 0.6) or 0.0)))
        k_max = max(0.0, float(getattr(config, "MOOD_FAVOR_K_MAX", 0.6) or 0.0))
        mid = max(0.0, min(1.0, float(getattr(config, "MOOD_FAVOR_MID", 0.25) or 0.0)))
        slope = max(1.0, float(getattr(config, "MOOD_FAVOR_SLOPE", 6.0) or 6.0))
        knee = max(0.2, min(1.0, float(getattr(config, "MOOD_FAVOR_KNEE", 0.8) or 0.8)))
    except (TypeError, ValueError):
        return int(base), info

    x = max(-1.0, min(1.0, float(mood) / norm))
    a = abs(x)
    p = gate_max / (1.0 + math.exp(-slope * (a - mid)))
    k = k_max * min(1.0, a / knee)
    info.update({"x": round(x, 4), "a": round(a, 4), "p": round(p, 4), "k": round(k, 4)})
    if k <= 0 or p <= 0:
        return int(base), info

    dir_ = 1 if (base > 0) == (mood > 0) else -1
    hit = (random.random() if roll is None else float(roll)) < p
    info.update({"dir": dir_, "hit": bool(hit)})
    if not hit:
        return int(base), info

    raw = base * (1.0 + dir_ * k)
    final = _round_half_away(raw)
    if final == 0:
        final = 1 if base > 0 else -1          # 保底：别让"轻微"变成"没有"
    # 倍率只在 ±(1+k_max) 内，符号绝不允许翻转
    if (final > 0) != (base > 0):
        final = base
    info["final"] = int(final)
    return int(final), info


def next_mood_half_life(current: int, delta: int, half_mult: float, base: int) -> int:
    """算下一次该写的 half-life 覆盖值（纯函数，便于单测）。

    - 负向事件：按关系深浅给一个倍数（信任是缓冲，气散得慢）
    - 非负向事件：清零，交回配置默认 —— 高兴的事不该被上一次的余韵拖着走
    """
    if int(delta) < 0:
        return max(3, int(round(max(3, int(base)) * float(half_mult or 1.0))))
    return 0


def _mood_attribution(reason: str) -> str:
    """粗分一条情绪事件的归因：directed / self_state / unknown。

    ⚠️ 这只是**指标口径**，不参与计分 —— 关键词判断必然有误判，别拿它做惩罚依据。
    """
    text = str(reason or "")
    if not text.strip():
        return "unknown"
    if any(w in text for w in _MOOD_DIRECTED_WORDS):
        return "directed"
    if any(w in text for w in _MOOD_SELFSTATE_WORDS):
        return "self_state"
    return "unknown"


async def _mood_stats(days: int = 7) -> Dict[str, object]:
    """情绪机制的运营指标（2.6.0）。

    为什么需要：这套机制最大的风险不是被滥用，而是**模型根本不调** —— 那就整套都是死的。
    在拿到这个数字之前，调 MOOD_TOOL_MAX / MOOD_SHOW_MIN 全靠猜。数据源是档案里已有的
    mood_events（自带 timestamp）与 chat_message 表，不需要新增存储。
    """
    try:
        days = max(1, min(int(days or 7), 90))
    except (TypeError, ValueError):
        days = 7
    now = _ts_now()
    cutoff = now - days * 86400
    events = pos = neg = 0
    directed = self_state = unknown = 0
    neg_self_state = 0
    users = channels = profiles_total = 0
    first_ts = 0
    by_day: Dict[str, int] = {}
    try:
        archives = await _enumerate_archives()
    except Exception as exc:  # noqa: BLE001
        plugin.logger.debug(f"[persona] 情绪统计枚举档案失败: {exc}")
        archives = {}
    for _ck, raw in (archives or {}).items():
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
            profs = (data or {}).get("profiles") or {}
        except Exception:  # noqa: BLE001
            continue
        _chan_hit = False
        for _uid, prof in profs.items():
            profiles_total += 1
            evs = (prof or {}).get("mood_events") or []
            if not isinstance(evs, list) or not evs:
                continue
            _user_hit = False
            for ev in evs:
                if not isinstance(ev, dict):
                    continue
                ts = _int_or(ev.get("timestamp"), 0)
                if ts and (not first_ts or ts < first_ts):
                    first_ts = ts
                if not ts or ts < cutoff:
                    continue
                events += 1
                _user_hit = _chan_hit = True
                delta = _int_or(ev.get("delta"), 0)
                if delta > 0:
                    pos += 1
                elif delta < 0:
                    neg += 1
                _attr = _mood_attribution(str(ev.get("reason") or ""))
                if _attr == "directed":
                    directed += 1
                elif _attr == "self_state":
                    self_state += 1
                    if delta < 0:
                        neg_self_state += 1
                else:
                    unknown += 1
                # ⚠️ 按**完整日期**分桶："MM-DD" 跨年会把 1 月排到 12 月前
                day = time.strftime("%Y-%m-%d", time.localtime(ts))
                by_day[day] = by_day.get(day, 0) + 1
            if _user_hit:
                users += 1
        if _chan_hit:
            channels += 1
    messages = 0
    try:
        from datetime import datetime, timedelta, timezone

        from nekro_agent.models.db_chat_message import DBChatMessage

        # cutoff 与上面事件统计用**同一个**时间点（都是 epoch 推出来的），
        # 避免一处 localtime、一处 now(UTC) 各算一遍导致窗口差几小时
        since = datetime.fromtimestamp(cutoff, tz=timezone.utc)
        messages = await DBChatMessage.filter(create_time__gte=since).exclude(sender_id="-1").count()
    except Exception as exc:  # noqa: BLE001
        plugin.logger.debug(f"[persona] 情绪统计取人类消息数失败: {exc}")
    return {
        "days": days,
        "events": events,
        "users": users,
        "channels": channels,
        "pos": pos,
        "neg": neg,
        "messages": int(messages or 0),
        "per_100_msgs": round(events / messages * 100, 2) if messages else 0,
        "first_event_at": first_ts,
        "first_event_days_ago": (round((now - first_ts) / 86400, 1) if first_ts else None),
        "by_day": by_day_rows(by_day),
        # 归因拆分（2.6.0）：neg_self_state = 负向里「对方只是在讲自己的事」的条数，
        # 这类是**疑似误伤**，越少越好；misattrib_rate 用来盯这个
        "directed": directed,
        "self_state": self_state,
        "unknown": unknown,
        "neg_self_state": neg_self_state,
        "misattrib_rate": (round(neg_self_state / neg * 100, 1) if neg else 0),
        "profiles_total": profiles_total,
        "enabled": bool(getattr(config, "MOOD_ENABLED", True)),
    }


async def _enumerate_archives() -> Dict[str, str]:
    """枚举全部有档案的频道及其**原始 store blob**（供阶段 C 生长包导出）。

    枚举走 `DBPluginData.filter(plugin_key=…)`——它是 store 的后端，天然覆盖所有
    写过档案的频道（比自维护 `_channel_index ∪ DBChatMessage` 更完备，后二者仅作交叉
    校验）。返回 {chat_key: raw_json_str}；无 blob 的频道跳过。
    """
    from nekro_agent.models.db_plugin_data import DBPluginData

    out: Dict[str, str] = {}
    try:
        rows = await DBPluginData.filter(plugin_key=plugin.key).all()
    except Exception as e:  # noqa: BLE001
        plugin.logger.warning(f"[growth] 枚举频道档案失败: {e}")
        return out
    _skipped = 0
    for r in rows:
        ck = str(r.target_chat_key or "")
        if not ck or ck in out:
            continue
        # ⚠️ 账号过滤（2.4.3）：旧实现枚举全部账号的行，却用共享 store.get 读——
        #    账号作用域的行读不出来（导出静默丢数据），别的账号的共享行反而会被
        #    打进导出包（越权导出）。现在按当前账号过滤，并走 _store_get
        #    （账号优先、共享兜底），与 _open_archive 同口径。
        if not _row_in_account_scope(r):
            _skipped += 1
            continue
        try:
            val = await _store_get(ck, STATE_KEY)
        except Exception:  # noqa: BLE001
            continue
        if val:
            out[ck] = val
    if _skipped:
        plugin.logger.info(f"[growth] 导出按账号过滤：跳过 {_skipped} 个非本账号频道行")
    return out


async def _write_archive(chat_key: str, raw: str) -> None:
    """原样写回某频道的档案 blob（阶段 C 生长包导入用，scope 仅在 store 档案键）。

    ⚠️ 账号隔离（2.4.3）：这是唯一不走 _archive_scope_ok 的写路径。多账号部署下
    生长包导入会把 A 账号的档案写进 B 账号 scope——按频道键的 @账号后缀拦一道，
    与 _store_archive 同口径（无后缀/无上下文一律放行，保持单账号行为不变）。
    """
    if not _archive_scope_ok(chat_key):
        plugin.logger.warning(
            f"[存档] 跨账号写入已拦截（生长包导入）: 当前 {_current_account_key()!r} "
            f"试图写 {_chat_key_account(chat_key)!r} 的档案（{chat_key}）")
        return
    # ⚠️ 必须走账号作用域 store（2.4.3）：旧实现写共享 store，导入的档案落在
    #    account_key='' 的共享桶里——任何账号经 _store_get 的共享兜底都能读到，
    #   等于把 A 账号的档案广播给所有账号。_store_for_write 在按需加载架构下
    #    落到「当前上下文账号」，与 _store_archive 完全同路。
    await _store_for_write().set(chat_key=chat_key, store_key=STATE_KEY, value=raw)


async def _migrate_memos_on_load() -> None:
    """阶段 B 一次性迁移：各频道旧 memos → tier4 note（kind=note, scope=chat_key）。

    - 枚举：DBPluginData（衰减/回升同款），覆盖全部有存档的频道（比 _channel_index 全）。
    - 幂等：跳过已 `memos_migrated` 的 blob；note id = `note_{原 memo.id}`，重跑不重复。
    - 可回滚：迁移前把原始 blob 备份到 `backgrounds/_pre_migration/<key>.json`。
    - 失败不丢：tier4 写入失败则不标记、不清空（下次加载重试）；逐频道隔离异常。
    - 审计：写 `backgrounds/_migrations.json` 报告（删了旧子系统后唯一能追溯"迁没迁"的来源）。
    """
    from nekro_agent.models.db_plugin_data import DBPluginData

    if not tier4.tier4_path().parent.is_dir():
        return  # 数据目录都不可用，跳过（下次加载再试）

    doc = await tier4.open_tier4()
    pre_dir = tier4.bg_dir() / "_pre_migration"
    scanned = 0
    memos_by_chat: Dict[str, List[Dict[str, Any]]] = {}
    errors: List[Dict[str, Any]] = []
    seen_keys: set[str] = set()

    try:
        rows = await DBPluginData.filter(plugin_key=plugin.key).all()
    except Exception as e:  # noqa: BLE001
        plugin.logger.warning(f"[persona] memo→note 迁移跳过（枚举失败）: {e}")
        return

    for row in rows:
        ck = str(row.target_chat_key or "")
        if not ck or ck in seen_keys:
            continue
        # ⚠️ 账号过滤 + _store_get（2.4.3）：旧实现枚举全部账号的行却用共享
        #    store.get 直读——账号作用域的旧 memo 读不出来（漏迁移），且会把
        #    其它账号可见的共享 blob 迁进当前账号的数据目录。
        if not _row_in_account_scope(row):
            continue
        seen_keys.add(ck)
        scanned += 1
        async with await _archive_lock(ck):
            raw = await _store_get(ck, STATE_KEY)
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(data, dict):
                continue
            memos = data.get("memos") or []
            if not memos or data.get("memos_migrated"):
                continue
            try:  # 备份原始 blob（迁移失败可回滚）
                pre_dir.mkdir(parents=True, exist_ok=True)
                (pre_dir / f"{_safe_key_name(ck)}.json").write_text(raw, encoding="utf-8")
            except Exception as e:  # noqa: BLE001
                # ⚠️ 备份失败就**跳过**这个频道：迁移完成后会清空原始 memos，
                #    没有备份还继续迁移，等于把「可回滚」的承诺作废。
                errors.append({"chat_key": ck, "error": f"backup:{e}"})
                continue
            memos_by_chat[ck] = [m for m in memos if isinstance(m, dict)]

    if not memos_by_chat:
        return

    plan = tier4.plan_memo_migration(doc, memos_by_chat)
    try:
        added = await tier4.apply_memo_migration(plan)
    except Exception as e:  # noqa: BLE001
        # 写入失败 → 保持原 memos、不打标记，下次加载重试（绝不丢数据）
        plugin.logger.warning(f"[persona] memo→note 迁移写入失败，保留原 memos 待重试: {e}")
        return

    # tier4 已落库 → 标记各频道已迁移并清空 legacy memos（含全为重复的频道，避免反复处理）
    for ck in memos_by_chat.keys():
        async with await _archive_lock(ck):
            raw = await store.get(chat_key=ck, store_key=STATE_KEY)
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(data, dict):
                continue
            data["memos"] = []
            data["memos_migrated"] = True
            try:
                await store.set(chat_key=ck, store_key=STATE_KEY,
                                value=json.dumps(data, ensure_ascii=False))
            except Exception as e:  # noqa: BLE001
                errors.append({"chat_key": ck, "error": f"clear:{e}"})

    report = {
        "schema": 2,
        "ran_at": _ts_now(),
        "channels_scanned": scanned,
        "channels_migrated": len(memos_by_chat),
        "memo_migrated": added,
        "notes_skipped": int(plan.get("skipped", 0)),
        "errors": errors + list(plan.get("errors", [])),
    }
    await tier4.save_migration_report(report)
    plugin.logger.info(
        f"[persona] memo→note 迁移完成：扫描 {scanned} 频道、迁移 {added} 条"
        f"（跳过重复 {report['notes_skipped']}、错误 {len(report['errors'])}）；"
        f"原始 blob 已备份至 backgrounds/_pre_migration/，报告见 backgrounds/_migrations.json",
    )


_MEMLOG_STATE_NAME = "_memlog_state.json"
"""扫描游标与「本账号见过的频道」的状态文件（与 memory_log.json 同目录）。"""


def _memlog_state_fp():
    return plugin.get_plugin_data_dir() / "backgrounds" / _MEMLOG_STATE_NAME


# 扫描状态的 read-modify-write 锁。prompt 热路径（记录频道）与后台扫描循环
#（推进 cursor）会并发改同一份 JSON，无锁时后者读到旧 cursor 再整体写回，
# 就会把刚记进去的频道覆盖掉 / cursor 回退，表现为「某些频道永远轮不到」。
_MEMLOG_STATE_LOCK = threading.Lock()


def _read_memlog_state() -> dict:
    """读取扫描状态。失败一律返回空结构，绝不抛。"""
    try:
        fp = _memlog_state_fp()
        if not fp.exists():
            return {"cursor": 0, "channels": []}
        data = json.loads(fp.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("根节点不是对象")
        return {
            "cursor": int(data.get("cursor") or 0),
            "channels": [str(x) for x in (data.get("channels") or [])][:500],
        }
    except Exception as exc:  # noqa: BLE001
        plugin.logger.debug(f"[memory_log] 状态读取失败（按空处理）: {exc}")
        return {"cursor": 0, "channels": []}


def _write_memlog_state(state: dict) -> None:
    try:
        fp = _memlog_state_fp()
        fp.parent.mkdir(parents=True, exist_ok=True)
        tmp = fp.with_suffix(fp.suffix + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        tmp.replace(fp)
    except Exception as exc:  # noqa: BLE001
        plugin.logger.debug(f"[memory_log] 状态写入失败（忽略）: {exc}")


_memlog_chan_cache: "dict[str, set]" = {}
"""按 backgrounds 目录缓存的「已登记频道」集合。

为什么必须缓存：`_memlog_touch_channel` 在 `persona_prompt` 里每轮都调用，
而 prompt 注入是消息热路径。不加缓存的话每条消息都要读一次状态文件，
在活跃群里（实测 127 条/30 分钟）会造成不必要的磁盘读。
缓存按 backgrounds 路径区分，天然跟随多账号切换。
"""


def _memlog_touch_channel(chat_key: str) -> None:
    """记录「本账号见过这个频道」。

    为什么需要：`exec_code` 是**全局表**，多账号实例下所有账号的会话都在里面，
    而 `chat_channel` / `adapter_instance` 都不带账号归属字段（实测 adapter_instance
    为空、chat_channel 只有 adapter_key），数据库层面无法按账号过滤。
    因此改成运行期采集：只有本账号真的处理过消息的频道才会被记录下来，
    扫描时据此过滤，避免把别的账号的会话串进本账号的记忆库。
    """
    ck = (chat_key or "").strip()
    if not ck:
        return
    try:
        dir_key = str(plugin.get_plugin_data_dir() / "backgrounds")
    except Exception:  # noqa: BLE001
        return

    cached = _memlog_chan_cache.get(dir_key)
    if cached is not None and ck in cached:
        return          # 热路径：命中最常见，直接返回，零 IO

    # 锁内**重读**：这份状态是扫描循环与热路径共用的 read-modify-write，
    # 拿函数开头的旧快照整体写回会把对方刚写的 cursor / channels 抹掉
    #（症状：某些频道永远轮不到扫描，或 cursor 回退导致重复采集）。
    with _MEMLOG_STATE_LOCK:
        state = _read_memlog_state()
        chans = cached if cached is not None else set(state.get("channels") or [])
        chans.add(ck)
        chans |= set(state.get("channels") or [])
        _memlog_chan_cache[dir_key] = chans
        state["channels"] = sorted(chans)[-500:]
        _write_memlog_state(state)


async def _memlog_scan_once() -> int:
    """扫一遍 exec_code 里比游标新的行，抽素材推进攒批桶。返回新增素材数。

    为什么从 exec_code 抽而不是在 adjust_favorability 里挂钩：
      · 覆盖面更广 —— 除 reason 外还能抓到 send_voice_clone 的语音文本（**多源**）
      · **被规则拒绝的调用同样有素材** —— code_text 是模型写的调用源码，
        reason 在参数里，不管这次调用最后成功、被最小间隔拒、还是被每日上限拒，
        源码都一样留痕。所以严格模式下调用变少的影响被大幅抵消。
    """
    from nekro_agent.models.db_exec_code import DBExecCode

    with _MEMLOG_STATE_LOCK:
        state = _read_memlog_state()
        cursor = int(state.get("cursor") or 0)
        known = set(state.get("channels") or [])

    if not known:
        # 还没见过任何频道：把游标推到当前最大 id，避免把历史一次性灌进来
        try:
            latest = await DBExecCode.all().order_by("-id").first()
            if latest is not None and int(cursor) < int(latest.id):
                with _MEMLOG_STATE_LOCK:
                    _st = _read_memlog_state()
                    _st["cursor"] = max(int(_st.get("cursor") or 0), int(latest.id))
                    _write_memlog_state(_st)
        except Exception:  # noqa: BLE001
            pass
        return 0

    try:
        rows = await DBExecCode.filter(id__gt=cursor).order_by("id").limit(200)
    except Exception as exc:  # noqa: BLE001
        plugin.logger.debug(f"[memory_log] 扫描 exec_code 失败: {exc}")
        return 0
    if not rows:
        return 0

    added = 0
    max_id = cursor
    for row in rows:
        max_id = max(max_id, int(row.id))
        ck = (row.chat_key or "").strip()
        if ck not in known:
            continue          # 别的账号的会话，跳过
        created = 0
        try:
            created = int(row.create_time.timestamp())
        except Exception:  # noqa: BLE001
            created = 0
        mats = persona_consolidator.extract_materials(
            row.code_text or "", created_at=created, msg_id=str(row.id))
        if mats:
            # 注意：push_materials 返回的是「桶内累计条数」而非本次增量，
            # 直接累加会把 1+3+5+… 全部相加，日志严重虚高（实测把 15 条报成 50 条）。
            # 这里用 len(mats) 才是真正的「本次新采集数」。
            # 同一段对话可能吐出重复 reason（多轮重试、同一句被多次判定）：入桶前按
            # 归一化文本去重（桶是 500 条上限，重复素材会白占额度）。dedup_materials
            # 之前一直只有定义没有调用 —— 顺手接进正式路径。
            _mats = persona_consolidator.dedup_materials(mats)
            persona_consolidator.push_materials(ck, _mats)
            added += len(_mats)

    if max_id > cursor:
        with _MEMLOG_STATE_LOCK:
            fresh = _read_memlog_state()
            fresh["cursor"] = max(int(fresh.get("cursor") or 0), int(max_id))
            # 保留扫描期间热路径新登记的频道（不能用扫描开始时的快照覆盖）
            fresh["channels"] = sorted(set(fresh.get("channels") or []) | known)[-500:]
            _write_memlog_state(fresh)
    return added


async def _memlog_loop() -> None:
    """关系记忆归纳循环。

    每 60 秒扫一次攒批桶，对「达到条数阈值」或「超时」的频道做一次归纳。

    设计约束：
      · 归纳失败**不丢素材** —— 把整批放回桶头，按正常节奏等下一轮重试
      · 模型返回空（判断无值得记的事）**不回填** —— 否则同一批会被反复喂进模型
      · 单频道独立，一个频道失败不影响其它频道
      · 全程只捕异常、不向上抛，绝不打断消息处理
    """
    await asyncio.sleep(120)   # 启动后等 2 分钟，避开启动高峰
    _memlog_last_pending = -1
    while True:
        try:
            if not bool(getattr(config, "MEMLOG_ENABLED", True)):
                await asyncio.sleep(60)
                continue

            # 先把新素材扫进桶，再看有没有该归纳的频道
            try:
                scanned = await _memlog_scan_once()
                if scanned:
                    plugin.logger.info(f"[memory_log] 新采集素材 {scanned} 条")
            except Exception as exc:  # noqa: BLE001
                plugin.logger.warning(f"[memory_log] 素材扫描异常（已隔离）: {exc}")

            # 顺手清过期笔记：TTL 到期的 note 以前没有任何清理入口，
            # 只会越堆越多（每条都在注入候选里被过滤，但文件无限增长）。
            # 每轮问一次，内部有「没有过期条目就秒返回」的快路径。
            try:
                _cleared = await tier4.clear_expired_notes()
                if _cleared:
                    plugin.logger.info(f"[memory_log] 顺带清理过期笔记 {_cleared} 条")
            except Exception as exc:  # noqa: BLE001
                plugin.logger.debug(f"[memory_log] 过期笔记清理跳过: {exc}")

            now = time.time()
            ready = persona_consolidator.buckets_ready(now)
            if not ready:
                _stats = persona_consolidator.bucket_stats()
                if _stats.get("pending"):
                    # 有素材但还没到阈值：记一条，便于判断「是不是阈值定太高」
                    _pend = sum(_stats["pending"].values())
                    if _pend != _memlog_last_pending:
                        _memlog_last_pending = _pend
                        plugin.logger.info(
                            f"[memory_log] 攒批中：{_pend} 条待归纳"
                            f"（阈值 {_stats['min_items']} 条 / 超时 "
                            f"{_stats['max_age_hours']} 小时）")
                await asyncio.sleep(60)
                continue

            # 把配置的容量上限同步给存储层（未配置时沿用 memory_log 的默认值）
            try:
                _cap = int(getattr(config, "MEMLOG_MAX_PER_SCOPE", 0) or 0)
                if _cap > 0:
                    persona_memlog.MAX_ENTRIES_PER_SCOPE = _cap
            except Exception:  # noqa: BLE001
                pass

            model_group = str(getattr(config, "MEMLOG_MODEL_GROUP", "") or "")
            for chat_key in ready:
                batch = persona_consolidator.take_batch(chat_key)
                if not batch:
                    continue
                try:
                    memories = await persona_consolidator.consolidate_with_llm(
                        batch, model_group_name=model_group,
                    )
                    # 归纳结果过一道世界观过滤：宁可少记一条，也不让"下班/组长"进事件史
                    memories = persona_consolidator.filter_memories(memories)
                except Exception as exc:  # noqa: BLE001
                    plugin.logger.warning(
                        f"[memory_log] 归纳异常，素材回填: {chat_key}: {exc}")
                    persona_consolidator.pushes_back(chat_key, batch)
                    continue

                if not memories:
                    # 走到这里只剩一种可能：响应合法但模型认为没什么可记的。
                    # 真正的失败（网络/超时/坏 JSON）现在会抛异常走上面的回填分支。
                    plugin.logger.info(
                        f"[memory_log] {chat_key}：{len(batch)} 条素材未产出记忆"
                        "（响应合法但模型判断无可记内容，不回填）")
                    continue

                try:
                    res = await persona_memlog.add_entries(
                        memories, scope=chat_key, source="auto")
                    if res.get("corrupt"):
                        # 文件损坏时 add_entries 拒绝落盘（避免清空既有事件记忆），
                        # 素材回填等修复后重试
                        plugin.logger.error(
                            f"[memory_log] {chat_key}：记忆文件处于损坏保护状态"
                            f"（{res['corrupt']}），本轮 {len(batch)} 条素材已回填待重试")
                        persona_consolidator.pushes_back(chat_key, batch)
                        continue
                    plugin.logger.info(
                        f"[memory_log] {chat_key}：{len(batch)} 条素材 → "
                        f"{res['added']} 条新入库 / {res.get('updated', 0)} 条同标题更新"
                        f"（跳过 {res['skipped']}，淘汰 {res['evicted']}）")
                except Exception as exc:  # noqa: BLE001
                    plugin.logger.warning(
                        f"[memory_log] 写入失败，素材回填: {chat_key}: {exc}")
                    persona_consolidator.pushes_back(chat_key, batch)
        except Exception as exc:  # noqa: BLE001
            plugin.logger.warning(f"[memory_log] 归纳循环异常（已隔离）: {exc}")
        await asyncio.sleep(60)


@plugin.mount_init_method()
async def _start_decay_loop() -> None:
    """插件加载时：先跑一次 memo→note 迁移（阶段 B），再启动好感度结算后台任务。"""
    # 阶段 B 一次性迁移（幂等；异常已隔离，绝不阻断插件加载）
    try:
        await _migrate_memos_on_load()
    except Exception as e:  # noqa: BLE001
        plugin.logger.warning(f"[persona] 首载 memo→note 迁移异常（已隔离）: {e}")

    global _decay_task
    if _decay_task is not None and not _decay_task.done():
        return
    _decay_task = asyncio.create_task(_decay_loop())

    # 关系记忆攒批参数：consolidator 里是模块常量，必须在这里按配置注入，
    # 否则 MEMLOG_BATCH_MIN_ITEMS / MEMLOG_BATCH_MAX_AGE_HOURS 两个配置项
    # 只会在启动日志里被打印，实际行为仍按常量走（改配置静默无效）。
    try:
        persona_consolidator.BATCH_MIN_ITEMS = max(1, int(config.MEMLOG_BATCH_MIN_ITEMS))
        persona_consolidator.BATCH_MAX_AGE_HOURS = max(
            0.0, float(config.MEMLOG_BATCH_MAX_AGE_HOURS))
        # 攒批队列持久化：不注入就只能纯内存，重启即丢（素材还没进 memory_log，无副本）
        persona_consolidator.configure_state_path(
            lambda: plugin.get_plugin_data_dir() / "backgrounds")
        plugin.logger.info(
            f"[memory_log] 攒批参数已按配置注入：{persona_consolidator.BATCH_MIN_ITEMS} 条 / "
            f"{persona_consolidator.BATCH_MAX_AGE_HOURS} 小时（队列持久化已启用）")
    except Exception as exc:  # noqa: BLE001
        plugin.logger.warning(f"[memory_log] 攒批参数注入失败，沿用模块默认值: {exc}")

    # 关系记忆归纳任务（与好感度结算独立）
    global _memlog_task
    if not (_memlog_task is not None and not _memlog_task.done()):
        _memlog_task = asyncio.create_task(_memlog_loop())
        plugin.logger.info(
            f"[memory_log] 关系记忆归纳任务已启动：攒批 {config.MEMLOG_BATCH_MIN_ITEMS} 条"
            f" / {config.MEMLOG_BATCH_MAX_AGE_HOURS} 小时，"
            f"注入 {'开' if config.MEMLOG_INJECT_ENABLED else '关'}"
        )
    _decay_state = "启用" if config.DECAY_ENABLED else "关闭（运行期可经配置开启）"
    _recover_state = "启用" if config.RECOVER_ENABLED else "关闭（运行期可经配置开启）"
    plugin.logger.info(
        f"[favorability] 好感度结算任务已启动（每 30 分钟检查一次）："
        f"衰减={_decay_state}，每 {config.DECAY_INTERVAL_HOURS} 小时 -{config.DECAY_PERCENT}%"
        f"（保底={config.DECAY_KEEP_TIER}/{config.DECAY_TIER_GRACE_HOURS}h 逐级解锁）；"
        f"回升={_recover_state}，每 {config.RECOVER_INTERVAL_HOURS} 小时 +{config.RECOVER_PERCENT}%（封顶 0）"
    )


@plugin.mount_cleanup_method()
async def clean_up():
    """停掉插件自己的后台任务。"""
    global _decay_task, _memlog_task
    # A4：落盘去抖残留的命中统计，避免丢最后几次强化
    try:
        persona_memory.flush_hit_stats()
    except Exception:  # noqa: BLE001
        plugin.logger.debug("[persona] 命中统计落盘失败（忽略）")
    ml = _memlog_task
    if ml is not None and not ml.done():
        ml.cancel()
        try:
            await ml
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            pass
        plugin.logger.info("[memory_log] 关系记忆归纳任务已停止")

    pending = _decay_task
    if pending is not None and not pending.done():
        pending.cancel()
        # 与上面的 memlog 任务一致：不 await 就会留下「Task was destroyed but it is
        # pending」告警，且卸载期间任务可能仍在写盘（衰减结算落库）。
        try:
            await pending
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            pass
        plugin.logger.info("[favorability] 好感度衰减任务已停止")
