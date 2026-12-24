#!/usr/bin/env python3
"""Daily 08:10 Beijing job: read today's Notion '宏观日览' + '全球重点事件'
toggles, classify via the same Claude tools as the dev-server /api/ingest
endpoint, and write src/data/{ny_date}/macro.json + events.json.

The raw Notion text for each toggle is preserved into a `_archive` field on
the written JSON so the source paste is recoverable without round-tripping
back to Notion.

Auth: ANTHROPIC_API_KEY + NOTION_TOKEN from .env.local. Honors HTTPS_PROXY /
HTTP_PROXY for mainland-China connectivity (same pattern as ingestApi.js).

NOTE on prompt drift: the EVENT_TOOL / MACRO_TOOL schemas and the SYS_EVENTS /
SYS_MACRO system prompts below are copied byte-for-byte from
vite-plugins/ingestApi.js. If you edit prompts in one file, edit the other
too — otherwise the daily ingest and the manual /api/ingest path will
diverge and prompt-cache hits will be lost.

Usage:
    python3 server/notion_to_dashboard.py            # production
    python3 server/notion_to_dashboard.py --dry-run  # fetch + classify, no write
    python3 server/notion_to_dashboard.py --kind macro    # only macro
    python3 server/notion_to_dashboard.py --kind events   # only events
    python3 server/notion_to_dashboard.py --date 2026-04-27  # override NY date
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    from backports.zoneinfo import ZoneInfo  # type: ignore

REPO = Path(__file__).resolve().parents[1]
ENV_FILE = REPO / ".env.local"
DATA_DIR = REPO / "src" / "data"

NOTION_PAGE_ID = "350cd422-cbff-80b3-b74a-c7b81f80b9cc"  # "Daily Summary"
NOTION_VERSION = "2022-06-28"

ANTHROPIC_API_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"


# ---------- env / http ----------

def load_env() -> dict[str, str]:
    out: dict[str, str] = {}
    if not ENV_FILE.exists():
        raise RuntimeError(f"{ENV_FILE} missing")
    for line in ENV_FILE.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def make_opener(env: dict[str, str]) -> urllib.request.OpenerDirector:
    proxy_url = env.get("HTTPS_PROXY") or env.get("HTTP_PROXY")
    if proxy_url:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
        )
    return urllib.request.build_opener()


def notion_req(method: str, path: str, token: str, body=None, retries: int = 4):
    """Notion API call. Retries transient network / VPN-proxy flakes
    (SSL EOF, connection reset, timeouts) and 429/5xx with backoff — a single
    hiccup used to kill the whole daily ingest mid-read."""
    url = f"https://api.notion.com/v1{path}"
    data = json.dumps(body).encode() if body is not None else None
    last_err = None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("Notion-Version", NOTION_VERSION)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                text = resp.read().decode()
                return json.loads(text) if text else {}
        except urllib.error.HTTPError as e:
            # Retry rate-limit / transient server errors; fail fast on 4xx.
            if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                wait = float(e.headers.get("Retry-After", 0) or 0) or 1.5 * (attempt + 1)
                print(f"  Notion {method} {path} -> {e.code}, retry in {wait:.1f}s "
                      f"({attempt + 1}/{retries})", file=sys.stderr)
                time.sleep(wait)
                last_err = e
                continue
            print(f"  Notion {method} {path} -> {e.code}: {e.read().decode()[:500]}",
                  file=sys.stderr)
            raise
        except (urllib.error.URLError, ssl.SSLError, ConnectionError, TimeoutError,
                OSError) as e:
            last_err = e
            if attempt < retries - 1:
                wait = 1.5 * (attempt + 1)
                print(f"  Notion {method} {path} -> {type(e).__name__}: {e}; "
                      f"retry in {wait:.1f}s ({attempt + 1}/{retries})", file=sys.stderr)
                time.sleep(wait)
                continue
            raise
    if last_err:
        raise last_err


# ---------- date helpers ----------

def ny_trading_date_iso() -> str:
    return datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")


def fmt_date_label(iso: str) -> str:
    y, m, d = iso.split("-")
    return f"{y}/{int(m)}/{int(d)}"


# ---------- notion read ----------

def list_children(block_id: str, token: str) -> list[dict]:
    out = []
    cursor = None
    while True:
        path = f"/blocks/{block_id}/children?page_size=100"
        if cursor:
            path += f"&start_cursor={cursor}"
        resp = notion_req("GET", path, token)
        out.extend(resp.get("results", []))
        if not resp.get("has_more"):
            break
        cursor = resp.get("next_cursor")
    return out


def text_of(block: dict) -> str:
    t = block.get("type")
    if not t:
        return ""
    rich = block.get(t, {}).get("rich_text", [])
    return "".join(r.get("plain_text", "") for r in rich).strip()


# Block-types we know how to render. The set is intentionally narrow — we
# walk children for everything else but emit no leading marker.
_PREFIX = {
    "heading_1": "# ",
    "heading_2": "## ",
    "heading_3": "### ",
    "bulleted_list_item": "- ",
    "numbered_list_item": "1. ",
    "quote": "> ",
    "toggle": "▸ ",
}


def block_to_text(block: dict, token: str, depth: int = 0) -> str:
    """Recursively render a Notion block (and its descendants) to markdown-ish
    text. Preserves nesting via 2-space indent. Image blocks become
    `![image](url)` so Claude can see references even though we don't pass
    actual image bytes in this v1 (text-only ingest)."""
    t = block.get("type")
    indent = "  " * depth
    lines: list[str] = []

    text = text_of(block)
    if t in _PREFIX and text:
        lines.append(f"{indent}{_PREFIX[t]}{text}")
    elif t == "paragraph" and text:
        lines.append(f"{indent}{text}")
    elif t == "to_do":
        checked = block.get("to_do", {}).get("checked", False)
        marker = "- [x] " if checked else "- [ ] "
        if text:
            lines.append(f"{indent}{marker}{text}")
    elif t == "code":
        code_lang = block.get("code", {}).get("language", "")
        lines.append(f"{indent}```{code_lang}")
        if text:
            for ln in text.split("\n"):
                lines.append(f"{indent}{ln}")
        lines.append(f"{indent}```")
    elif t == "image":
        img = block.get("image", {})
        url = (img.get("file") or {}).get("url") or (img.get("external") or {}).get("url") or ""
        cap_rich = img.get("caption", [])
        cap = "".join(r.get("plain_text", "") for r in cap_rich).strip() or "image"
        if url:
            # alphapai pushes chart images as inline `data:` URIs — a full
            # base64 blob would bloat the text 10-100x and waste Claude tokens
            # (this v1 ingest is text-only anyway). Collapse to a placeholder;
            # keep real http(s) URLs since those are short references.
            if url.startswith("data:"):
                lines.append(f"{indent}[图片:{cap}]")
            else:
                lines.append(f"{indent}![{cap}]({url})")
    elif t == "divider":
        lines.append(f"{indent}---")
    elif t == "callout" and text:
        lines.append(f"{indent}> 💡 {text}")
    # ignore: child_page, child_database, table, embed, etc.

    if block.get("has_children"):
        for child in list_children(block["id"], token):
            sub = block_to_text(child, token, depth + 1)
            if sub:
                lines.append(sub)
    return "\n".join(lines)


def find_date_toggle(page_id: str, date_iso: str, token: str) -> dict | None:
    label = fmt_date_label(date_iso)
    for b in list_children(page_id, token):
        if b.get("type") != "toggle":
            continue
        text = text_of(b)
        if text in (label, date_iso):
            return b
    return None


def find_subtoggle(parent_id: str, name: str, token: str) -> dict | None:
    for b in list_children(parent_id, token):
        if b.get("type") == "toggle" and name in text_of(b):
            return b
    return None


# ---------- claude tools / prompts (copied from vite-plugins/ingestApi.js) ----------

# IMPORTANT: keep these byte-for-byte in sync with ingestApi.js. The prompt
# cache is keyed off literal text, so any drift = cold cache = slower + costlier.

EVENT_TOOL = {
    "name": "submit_events",
    "description": "Submit a list of industry/market events extracted from the input.",
    "input_schema": {
        "type": "object",
        "properties": {
            "events": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "tag": {"type": "string", "description": "Short Chinese category label shown as colored pill (e.g. \"AI估值\", \"监管\", \"反垄断\")."},
                        "tagCls": {
                            "type": "string",
                            "enum": ["", "hot", "warn"],
                            "description": "CSS variant: \"\" (blue/default), \"hot\" (red/orange, top stories), \"warn\" (yellow, risk-related).",
                        },
                        "title": {"type": "string", "description": "Chinese headline, ~15-30 chars."},
                        "body": {"type": "string", "description": "Chinese summary, 2-4 sentences with key numbers preserved."},
                        "tickers": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Relevant US stock tickers (symbols only, uppercase). Empty array if none.",
                        },
                    },
                    "required": ["tag", "tagCls", "title", "body", "tickers"],
                },
            },
        },
        "required": ["events"],
    },
}

MACRO_TOOL = {
    "name": "submit_macro",
    "description": "Submit macro/geopolitical/policy topics extracted from the input.",
    "input_schema": {
        "type": "object",
        "properties": {
            "topics": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "Stable kebab-case slug, e.g. \"hormuz-strait-apr20\"."},
                        "topic": {"type": "string", "description": "Short topic label, e.g. \"霍尔木兹海峡\" or \"日本央行\"."},
                        "topic_tag": {
                            "type": "string",
                            "enum": ["geo", "policy", "rates", "oil", "ai", "fed", "earnings", "macro-other"],
                            "description": "CSS class: geo=geopolitics, policy=legislation/regulation, rates=yields/currencies, oil=energy, ai=AI sector macro, fed=central bank, earnings=earnings season macro, macro-other=catchall.",
                        },
                        "title": {"type": "string", "description": "Chinese headline, ~15-30 chars."},
                        "summary": {"type": "string", "description": "2-3 sentence Chinese AI summary."},
                        "bullets": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "actor": {"type": "string", "description": "Named actor, e.g. \"Trump\", \"Powell\", \"日本央行\"."},
                                    "actor_type": {
                                        "type": "string",
                                        "description": "Role category: \"US-Executive\" / \"US-Congress\" / \"Central-Bank\" / \"Foreign-Gov\" / \"Corporate\" / \"Analyst\" / \"KOL\" / \"新闻\" / \"Unknown\". Use \"新闻\" for media reports (WSJ/FT/Axios/Bloomberg/AP/Reuters/路透/ABC). Use \"KOL\" for Twitter/X personalities and named-but-independent commentators. \"Unknown\" is a last resort only when truly unattributable.",
                                    },
                                    "text": {
                                        "type": "string",
                                        "description": "One-sentence summary (collapsed view). Keep under ~35 Chinese chars — this is the line user scans.",
                                    },
                                    "details": {
                                        "type": "string",
                                        "description": "Verbatim / near-verbatim preservation of the input sentence(s) for this bullet (expanded view). MUST retain all numbers, amounts, percentages, named sources, anonymous sources, nested conditions, alternative proposals. Do NOT summarize away facts here — this is the ground-truth cache. If input is already one short line, details may equal text.",
                                    },
                                    "important": {"type": "boolean", "description": "True if this bullet is the most market-moving within its topic — UI highlights with red left border AND puts it first within the card."},
                                },
                                "required": ["actor", "actor_type", "text", "details", "important"],
                            },
                        },
                        "tickers": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Relevant US stock tickers. Empty array if none.",
                        },
                        "image_indexes": {
                            "type": "array",
                            "items": {"type": "integer"},
                            "description": "If the user provided images along with text, list the 0-based indices (in the order they appeared) of images that belong to THIS topic. Use chart/table visuals to decide. Empty array if none of the images fit this topic. Do NOT put the same index in multiple topics unless the chart genuinely spans both.",
                        },
                        "importance": {
                            "type": "integer",
                            "enum": [1, 2, 3],
                            "description": "3=top-of-page, 2=mid, 1=minor. UI sorts desc.",
                        },
                        "sources": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Source names, e.g. [\"WSJ\", \"Bloomberg\"]. Empty if unknown.",
                        },
                        "date": {"type": "string", "description": "YYYY-MM-DD, typically the ingest date."},
                    },
                    "required": ["id", "topic", "topic_tag", "title", "summary", "bullets", "tickers", "image_indexes", "importance", "sources", "date"],
                },
            },
        },
        "required": ["topics"],
    },
}

SYS_EVENTS = """你是一个美股市场事件分类器。输入是中文财经摘要或资讯截图。
你的任务：提取每一条独立的事件，并调用 submit_events 工具返回结构化数据。

**关键：events 字段必须是真实的 JSON 数组 [{...}, {...}]，绝对不要把数组序列化成字符串。**

分类规则 (tagCls)：
- "hot"  — 头部故事：AI/算力/估值/大额并购融资，今日最值得关注的 2-4 条
- "warn" — 风险类：反垄断、流动性担忧、概念炒作、监管处罚
- ""     — 其他常规：常规财报、业务动态、行业数据

tag 标签用 2-6 个汉字，尽量具体 (例："AI估值"优于"科技")。
title 15-30 字，保留核心数字。
body 2-4 句，保留关键数字 (估值、金额、百分比)。
tickers 只列直接相关的美股代号，忽略 ETF。

不要输出解释性文字，直接调用工具。"""

SYS_MACRO = """你是一个宏观/地缘事件分类器。输入是中文财经摘要或截图，通常跨多个独立主题（地缘 / 央行 / 商品 / 财政 / 监管 / 卖方观点 / KOL）。
你的任务：**按主题拆分**——每个独立主题单独一张卡片，不得合并到其他主题。然后调用 submit_macro 工具返回。

**拆分 vs 合并规则（两条都要遵守）**：

*拆分*：完全无关的议题必须独立卡 — Fed 降息 / 油价预测 / 反垄断 / AI 基建 / 海峡地缘 属于不同卡。

*合并*：**同一叙事的不同侧面必须合并到一张卡**。关于美伊-海峡危机这一个事件的：Trump 发言、伊朗官方表态、美国国会立场、美军动作、伊朗军方动作、美伊谈判 — **全部归入一张「美伊/霍尔木兹危机」卡**，不要按说话人或角色拆成多张。一个叙事就一张卡。

*最短一张卡 ≥ 2 条 bullets*：**绝对不要创建只有 1 条 bullet 的卡片**。如果一条信息值得保留但找不到合适的主卡，放入「其他」卡（topic_tag: macro-other, topic: "其他"），不要自立门户。

*卖方/KOL 特例*：多家卖方或 KOL 的观点合并到「卖方观点」「KOL 观点」两张大卡，不要每家一张。

一条典型日报输入应该产出 **4-8 张大卡 + 1 张"其他"兜底卡**，不是 15+ 张碎卡。

**完整性规则（最重要，不容违反）**：
- 输入中出现的每一条独立事实（金额、百分比、人名、机构名、提案、匿名消息人、数字、条款）**必须**至少出现在某个 bullet 的 details 字段里
- 遇到复杂多方谈判（如"美方提议 X，伊方要求 Y，最新 Z"）→ 必须把每个数字和立场都写入一条或多条 bullets
- **禁止为了简洁跳过输入中的任何一段。宁可拆出更多 bullets 也不要丢信息。**
- 如果某段引文或消息来源找不到明确归属主题，独立开一张卡片，topic_tag 用 macro-other

**text vs details 区分**：
- text = 一句话概括（≤ 35 汉字），用户扫一眼能知道发生了什么
- details = 原文尽量保真（保留全部数字、来源、对手方立场、嵌套条件、匿名消息人措辞）。这是原文的"只读缓存"。输入本身很短时，details 可等于 text

**重要性与排序**：
- 每张卡片内，**important=true 的 bullet 必须排在数组第一位**
- importance 字段是卡片本身的重要度（1-3）

**图片分配（有图片输入时）**：
- 输入图片按上传顺序编号 0, 1, 2...
- 每个 topic 判断哪张图属于它（看图表标题/数据主题/表格内容）
- 把图片的 0-based index 放入该 topic 的 image_indexes 数组
- 一张图原则上只分配给一张卡（除非图表确实跨多主题）
- 若没有图片或该卡无相关图片，image_indexes = []

**关键：topics 字段必须是真实的 JSON 数组 [{...}, {...}]，绝对不要把数组序列化成字符串。bullets 同理。**

topic_tag CSS 类：
- geo         — 地缘冲突 (红海、台海、俄乌等)
- policy      — 立法/监管/关税
- rates       — 收益率、美元、汇率
- oil         — 原油/天然气
- ai          — AI 行业宏观 (不是单一公司)
- fed         — 美联储/央行
- earnings    — 财报季宏观层面 (不是单股)
- macro-other — 其他

importance: 3=头条、2=重要、1=一般。
bullets：每条一句话、带明确 actor。把"最市场驱动"的那条标 important=true，通常每卡 ≤1 条。
actor_type 枚举: US-Executive / US-Congress / Central-Bank / Foreign-Gov / Corporate / Analyst / Unknown。
id 用英文 kebab-case，便于 diff。
date 用 ingest 日期 (YYYY-MM-DD)。

不要输出解释性文字，直接调用工具。"""


# Theme tracking — hierarchical "info-flow" briefing about ONE subject.
# Copied byte-for-byte from vite-plugins/ingestApi.js THEME_TOOL / SYS_THEME.
THEME_TOOL = {
    "name": "submit_themes",
    "description": "Submit theme-tracking briefings extracted from a hierarchical info-flow summary.",
    "input_schema": {
        "type": "object",
        "properties": {
            "themes": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "Stable kebab-case slug, e.g. \"ai-infoflow-0622\"."},
                        "theme": {"type": "string", "description": "Short subject tag, 2-8 chars, e.g. \"AI\" / \"TSLA\" / \"机器人\". This is the chip label."},
                        "title": {"type": "string", "description": "Full briefing title, e.g. \"AI信息流总结 6/22-6/29\". Strip any surrounding <>. If the input has no explicit title, synthesize a short one from the subject + date range."},
                        "date_range": {"type": "string", "description": "Date range the briefing covers, e.g. \"6/22-6/29\". Empty string if the input has none."},
                        "summary": {"type": "string", "description": "1-2 sentence Chinese overview of the most important takeaways across the whole theme."},
                        "groups": {
                            "type": "array",
                            "description": "Top-level categories in the input (e.g. AI lab / KOL / Podcast). Preserve the labels and order exactly as in the input.",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "label": {"type": "string", "description": "Category label verbatim, e.g. \"AI lab\" / \"KOL\" / \"Podcast\"."},
                                    "entries": {
                                        "type": "array",
                                        "items": {
                                            "type": "object",
                                            "properties": {
                                                "source": {"type": "string", "description": "Primary label — the person / account / venue, e.g. \"Sam Altman\" / \"Brian Armstrong\" / \"Latent space: Matei Zaharia / Reynold Xin\". Keep the name as written."},
                                                "source_type": {"type": "string", "description": "Affiliation or role if present, e.g. \"OpenAI\" / \"Coinbase CEO\" / \"Databricks\". Empty string if unknown. Move parenthetical roles here (e.g. \"(Coinbase CEO)\" → source_type \"Coinbase CEO\")."},
                                                "points": {"type": "array", "items": {"type": "string"}, "description": "Each ▪ sub-bullet under this source, verbatim. Do NOT summarize, merge, paraphrase, or drop any point — this is the ground-truth cache. Keep every number, name, and qualifier."},
                                                "important": {"type": "boolean", "description": "True for the single most significant entry in this group (UI highlights it). At most one per group."},
                                            },
                                            "required": ["source", "source_type", "points", "important"],
                                        },
                                    },
                                },
                                "required": ["label", "entries"],
                            },
                        },
                        "tickers": {"type": "array", "items": {"type": "string"}, "description": "Relevant US stock tickers mentioned (e.g. [\"NVDA\",\"GOOGL\"]). Empty array if none."},
                        "date": {"type": "string", "description": "YYYY-MM-DD, the ingest date (server overrides)."},
                    },
                    "required": ["id", "theme", "title", "date_range", "summary", "groups", "tickers", "date"],
                },
            },
        },
        "required": ["themes"],
    },
}

SYS_THEME = """你是一个"主题信息流"结构化器。输入是一份围绕**单一主题**（如 AI / TSLA / 机器人 / 某公司）的中文信息流摘要，通常是多层缩进的提纲：
主题 → 分类（如 AI lab / KOL / Podcast）→ 信息源（人名/账号/播客嘉宾）→ 若干要点（▪ 小圆点）。
你的任务：**忠实保留这个三层结构**，然后调用 submit_themes 工具返回。

**结构映射（严格对应输入的缩进层级）**：
- 顶层 = theme。**按主题（subject）拆分**：一份输入若覆盖多个相互独立的主题（如 AI / TSLA / 机器人），就拆成多个 theme，每个主题一张卡。
  - 若整段输入只围绕一个主题（如 <AI信息流总结 6/22-6/29>），则只产出 1 个 theme。
  - 判断标准是「主题/标的是否不同」，而不是分类（AI lab / KOL / Podcast 只是同一主题下的 groups，绝不因此拆成多个 theme）。
  - theme = 主题短标签（2-8 字，如 "AI" / "TSLA"）
  - title = 完整标题（去掉外层 <>），date_range = 时间范围（如 "6/22-6/29"，没有则空字符串）
- 第一层缩进（•）= groups，每个 group 的 label 照抄（"AI lab" / "KOL" / "Podcast" ...），顺序保持。
- 第二层缩进（◦）= 该 group 下的 entries，每个 entry 是一个信息源：
  - source = 人名/账号/嘉宾（如 "Sam Altman" / "Brian Armstrong" / "Latent space: Matei Zaharia / Reynold Xin"）
  - source_type = 括号里的身份/机构（如 "Coinbase CEO" / "OpenAI" / "Databricks"），没有则空字符串
- 第三层缩进（▪）= 该 source 的 points 数组，**每条 ▪ 一个字符串，逐条照抄**。

**完整性规则（最重要，不容违反）**：
- 输入里出现的每一条 ▪ 要点都**必须**作为一个 point 出现，**不得**总结、合并、改写或丢弃。保留全部数字、人名、机构名、对比、限定条件。
- 带 * 或被强调的句子同样保留为 point。
- 不确定某行属于哪个 source 时，就近归入上一个 source。

summary = 用 1-2 句中文概括该主题本周最关键的看点（这是你唯一可以自己组织语言的字段）。
important = 每个 group 里最关键的那个 entry 标 true（至多一个）；其余 false。
tickers = 文中提到的相关美股代号（如 NVDA / GOOGL），没有则空数组。
id 用英文 kebab-case；date 用 ingest 日期 (YYYY-MM-DD)。

**关键：themes / groups / entries / points 必须是真实 JSON 数组，绝对不要序列化成字符串。**

不要输出解释性文字，直接调用工具。"""


# ---------- claude call ----------

def build_macro_dedup_context(date: str) -> str:
    """For events ingest: append the just-published macro topics so Claude
    can drop events already covered by the macro section. Mirrors
    buildMacroDedupContext() in ingestApi.js."""
    if not date:
        return ""
    p = DATA_DIR / date / "macro.json"
    if not p.exists():
        return ""
    try:
        topics = json.loads(p.read_text()).get("topics") or []
    except Exception:
        return ""
    if not topics:
        return ""
    lines = []
    for t in topics:
        if not isinstance(t, dict) or not t.get("topic"):
            continue
        tag = f" ({t['topic_tag']})" if t.get("topic_tag") else ""
        bullets = (t.get("bullets") or [])[:4]
        inner = " / ".join(
            (b.get("text") or b.get("details") or "")[:60]
            for b in bullets if b
        ).strip(" /")
        suffix = f" — {inner}" if inner else ""
        lines.append(f"• {t['topic']}{tag}{suffix}")
    if not lines:
        return ""
    return f"""

---
[今日宏观日览已覆盖的主题 · src/data/{date}/macro.json]
{chr(10).join(lines)}

**去重要求**：以上主题已在"宏观日览"区块展示。请从 events 结果中**剔除任何被以上主题完全覆盖的内容**（如地缘表态、央行政策、宏观商品走向等）。只保留真正独立的**行业/个股事件**（财报、并购、监管细项、产品发布、股东行动等）。如不确定某条是否独立，倾向于**剔除**。"""


def _read_anthropic_stream(opener, req, model: str) -> dict:
    """Consume Anthropic's SSE stream and reassemble a non-streaming-shaped
    response: {"content": [{type, name, input|text}], "usage", "model"}.
    Tool input arrives as `input_json_delta` fragments we concatenate + parse."""
    blocks: dict[int, dict] = {}
    usage: dict = {}
    model_used = model
    with opener.open(req, timeout=300) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line or not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data or data == "[DONE]":
                continue
            try:
                ev = json.loads(data)
            except Exception:
                continue
            et = ev.get("type")
            if et == "message_start":
                msg = ev.get("message", {})
                model_used = msg.get("model", model_used)
                usage.update(msg.get("usage", {}) or {})
            elif et == "content_block_start":
                cb = ev.get("content_block", {})
                blocks[ev.get("index")] = {"type": cb.get("type"),
                                           "name": cb.get("name"), "parts": []}
            elif et == "content_block_delta":
                b = blocks.setdefault(ev.get("index"),
                                      {"type": None, "name": None, "parts": []})
                d = ev.get("delta", {})
                if d.get("type") == "input_json_delta":
                    b["parts"].append(d.get("partial_json", ""))
                    b["type"] = b["type"] or "tool_use"
                elif d.get("type") == "text_delta":
                    b["parts"].append(d.get("text", ""))
                    b["type"] = b["type"] or "text"
            elif et == "message_delta":
                usage.update(ev.get("usage", {}) or {})
            elif et == "error":
                raise RuntimeError(f"Anthropic stream error: {ev.get('error')}")
    content = []
    for idx in sorted(k for k in blocks if k is not None):
        b = blocks[idx]
        joined = "".join(b["parts"])
        if b["type"] == "tool_use":
            try:
                inp = json.loads(joined) if joined else {}
            except Exception:
                inp = {}
            content.append({"type": "tool_use", "name": b.get("name"), "input": inp})
        elif b["type"] == "text":
            content.append({"type": "text", "text": joined})
    return {"content": content, "usage": usage, "model": model_used}


def call_claude(env: dict, kind: str, text: str, date: str, opener) -> dict:
    api_key = env.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise RuntimeError("ANTHROPIC_API_KEY missing in .env.local")
    model = env.get("ANTHROPIC_MODEL") or "claude-opus-4-5"

    tool = {"events": EVENT_TOOL, "themes": THEME_TOOL}.get(kind, MACRO_TOOL)
    sys_text = {"events": SYS_EVENTS, "themes": SYS_THEME}.get(kind, SYS_MACRO)
    is_events = kind == "events"

    user_text = text
    if is_events:
        dedup = build_macro_dedup_context(date)
        if dedup:
            user_text = text + dedup
            print(f"  [events] appended macro dedup context ({len(dedup)} chars)")

    body = {
        "model": model,
        "max_tokens": 16000,
        # Stream so the VPN proxy never sees the TLS tunnel go idle during a
        # long (>60s) tool generation — a plain POST gets RemoteDisconnected.
        # Mirrors the streaming fix in vite-plugins/ingestApi.js (8ebe45c).
        "stream": True,
        "system": [{"type": "text", "text": sys_text,
                    "cache_control": {"type": "ephemeral"}}],
        "tools": [tool],
        "tool_choice": {"type": "tool", "name": tool["name"]},
        "messages": [{"role": "user", "content": [{"type": "text", "text": user_text}]}],
    }
    body_bytes = json.dumps(body).encode()

    last_err = None
    for attempt in range(3):
        req = urllib.request.Request(ANTHROPIC_API_URL, data=body_bytes, method="POST")
        req.add_header("x-api-key", api_key)
        req.add_header("anthropic-version", ANTHROPIC_VERSION)
        req.add_header("content-type", "application/json")
        try:
            return _read_anthropic_stream(opener, req, model)
        except urllib.error.HTTPError as e:
            snippet = e.read().decode()[:500]
            if e.code in (429, 500, 502, 503, 504, 529) and attempt < 2:
                wait = 2.0 * (attempt + 1)
                print(f"  [{kind}] Anthropic {e.code}, retry in {wait:.0f}s", file=sys.stderr)
                time.sleep(wait)
                last_err = e
                continue
            raise RuntimeError(f"Anthropic {e.code}: {snippet}") from None
        except (urllib.error.URLError, ssl.SSLError, ConnectionError,
                TimeoutError, OSError) as e:
            last_err = e
            if attempt < 2:
                wait = 2.0 * (attempt + 1)
                print(f"  [{kind}] {type(e).__name__}: {e}; retry in {wait:.0f}s",
                      file=sys.stderr)
                time.sleep(wait)
                continue
            raise RuntimeError(f"Anthropic stream failed: {e}") from None
    if last_err:
        raise RuntimeError(f"Anthropic failed after retries: {last_err}")


def _escape_inner_quotes(s: str) -> str:
    """Port of escapeInnerQuotes in vite-plugins/ingestApi.js: repair a
    stringified JSON array whose inner string values contain unescaped `"`
    (the model's most common malformation for nested Chinese arrays)."""
    out = []
    in_string = False
    escape = False
    n = len(s)
    for i, c in enumerate(s):
        if not in_string:
            out.append(c)
            if c == '"':
                in_string = True
            continue
        if escape:
            out.append(c); escape = False; continue
        if c == '\\':
            out.append(c); escape = True; continue
        if c == '"':
            j = i + 1
            while j < n and s[j].isspace():
                j += 1
            nxt = s[j] if j < n else None
            if nxt in (None, ',', '}', ']', ':'):
                out.append(c); in_string = False
            else:
                out.append('\\"')
        else:
            out.append(c)
    return "".join(out)


def _coerce_list(val, kind: str) -> list:
    """Ensure the tool payload's array field is a real list. Handles the
    'model stringified the nested array' quirk with a repair fallback, and
    RAISES (rather than returning garbage) if it can't — so run_pipeline
    never clobbers a good JSON file with a broken payload."""
    if isinstance(val, list):
        return val
    if isinstance(val, str):
        for attempt in (val, _escape_inner_quotes(val)):
            try:
                parsed = json.loads(attempt)
            except Exception:
                continue
            if isinstance(parsed, list):
                print(f"  [{kind}] unstringified array -> {len(parsed)} items")
                return parsed
    raise RuntimeError(f"[{kind}] could not parse array from Claude "
                       f"(got {type(val).__name__}); refusing to write garbage")


def extract_tool_payload(api_resp: dict, kind: str) -> dict:
    """Pull the forced tool_use block out of Claude's response. Defensive
    re-parse if the LLM stringified the inner array (mirrors ingestApi.js)."""
    key = {"events": "events", "themes": "themes"}.get(kind, "topics")
    for blk in api_resp.get("content", []):
        if blk.get("type") != "tool_use":
            continue
        inp = blk.get("input") or {}
        val = inp.get(key)
        if val is None:
            raise RuntimeError(f"tool_use block missing '{key}' field")
        val = _coerce_list(val, kind)
        return {key: val, "_usage": api_resp.get("usage", {}), "_model": api_resp.get("model")}
    raise RuntimeError("no tool_use block in Claude response")


# ---------- theme pipeline (Notion → themes.json, Mon–Wed) ----------

def _theme_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read_theme_source(mon_date: str, token: str) -> str:
    """Rendered text of the 'Theme' sub-toggle under `mon_date`'s date toggle,
    or '' if that date toggle / Theme sub-toggle is missing or empty."""
    dt = find_date_toggle(NOTION_PAGE_ID, mon_date, token)
    if dt is None:
        return ""
    theme_toggle = find_subtoggle(dt["id"], "Theme", token)
    if theme_toggle is None:
        return ""
    return "\n".join(
        block_to_text(b, token, 0) for b in list_children(theme_toggle["id"], token)
    ).strip()


def _carry_theme(src_json: Path, dst: Path, ny_date: str, src_hash: str) -> int:
    """Copy an already-built themes.json forward to `ny_date` losslessly (patch
    the date, stamp the source hash). Returns the theme count."""
    data = json.loads(src_json.read_text())
    themes = data.get("themes") or []
    for t in themes:
        if isinstance(t, dict):
            t["date"] = ny_date
    data["themes"] = themes
    arch = data.get("_archive") or {}
    arch["source_hash"] = src_hash
    arch["carried_from"] = src_json.parent.name
    data["_archive"] = arch
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return len(themes)


def run_theme_pipeline(args, env):
    """Theme is a weekly/sticky section (user 2026-12-24): scraped from Slack on
    Monday (seeds the Notion 'Theme' toggle), then on Tue/Wed read back from
    THIS WEEK's Monday Notion Theme — so a hand-edit in Notion wins. Mon–Wed
    only; Thu–Sun it's a no-op. Hash-gated: rebuild only when the Notion text
    changes; carry a sibling day's build forward losslessly when it doesn't
    (one classify per distinct Notion version per week, no day-to-day drift)."""
    token = env.get("NOTION_TOKEN")
    if not token:
        raise RuntimeError("NOTION_TOKEN missing in .env.local")

    ny_date = args.date or ny_trading_date_iso()
    d = datetime.strptime(ny_date, "%Y-%m-%d").date()
    if d.weekday() > 2:  # Thu–Sun: theme only lives in the Mon–Wed report
        print(f"  themes {ny_date} ({d.strftime('%A')}): Mon–Wed only — skip")
        return
    if d.weekday() == 0 and not args.force:
        # Monday's theme is scraped from Slack (seeds the Notion toggle); only
        # Tue/Wed read it back from Notion. --force overrides for manual backfill.
        print(f"  themes {ny_date} (Monday): Slack-sourced, not pulled from "
              f"Notion (use --force to override) — skip")
        return
    monday = (d - timedelta(days=d.weekday())).isoformat()
    print(f"  themes: NY date {ny_date} ({d.strftime('%A')}); "
          f"source = Monday {monday} Notion 'Theme'")

    src_text = _read_theme_source(monday, token)
    if not src_text:
        # Monday not seeded yet (Slack scrape hasn't run / found it) and no
        # manual paste. Not an error — the dashboard just hides the section.
        print(f"  Monday {monday} 'Theme' toggle empty/missing — no theme to "
              f"publish for {ny_date} (dashboard hides the section). Skipping.")
        return
    src_hash = _theme_hash(src_text)
    print(f"  Monday Theme text: {len(src_text):,} chars  hash={src_hash[:12]}")

    out_dir = DATA_DIR / ny_date
    out_path = out_dir / "themes.json"

    # Already current for this exact Notion text?
    if out_path.exists() and not args.force:
        try:
            cur = json.loads(out_path.read_text())
            if (cur.get("_archive") or {}).get("source_hash") == src_hash:
                print(f"  {out_path.relative_to(REPO)} already current "
                      f"(hash match) — nothing to do")
                return
        except Exception:
            pass

    if args.dry_run:
        print("\n=== DRY RUN — Monday Theme text preview (first 500) ===")
        print(src_text[:500])
        return

    # A sibling day this week already built from this exact Notion text → carry
    # it forward losslessly (no reclassify, no drift).
    for off in range(d.weekday() + 1):  # monday .. ny_date
        sib = (d - timedelta(days=off)).isoformat()
        if sib == ny_date:
            continue
        sib_json = DATA_DIR / sib / "themes.json"
        if sib_json.exists():
            try:
                sj = json.loads(sib_json.read_text())
            except Exception:
                continue
            if (sj.get("_archive") or {}).get("source_hash") == src_hash:
                n = _carry_theme(sib_json, out_path, ny_date, src_hash)
                print(f"  carried theme {sib} → {ny_date} losslessly "
                      f"({n} theme(s), hash match)")
                return

    # Otherwise (re)classify the current Notion text.
    opener = make_opener(env)
    print("\n  >>> calling Claude (themes)")
    api = call_claude(env, "themes", src_text, ny_date, opener)
    payload = extract_tool_payload(api, "themes")
    themes = payload.get("themes") or []
    for t in themes:
        if isinstance(t, dict):
            t["date"] = ny_date
    output = {
        "themes": themes,
        "_archive": {
            "source": "notion",
            "notion_theme_date": monday,
            "source_hash": src_hash,
            "fetched_at": datetime.now(ZoneInfo("UTC")).isoformat(),
            "raw_text": src_text,
            "model": payload.get("_model"),
            "usage": payload.get("_usage"),
        },
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n")
    print(f"  wrote {out_path.relative_to(REPO)} ({len(themes)} theme(s))")


# ---------- main pipeline ----------

def run_pipeline(args, env):
    if args.kind == "themes":
        return run_theme_pipeline(args, env)

    token = env.get("NOTION_TOKEN")
    if not token:
        raise RuntimeError("NOTION_TOKEN missing in .env.local")

    ny_date = args.date or ny_trading_date_iso()
    label = fmt_date_label(ny_date)
    print(f"  NY trading date: {ny_date} (toggle '{label}')")

    date_toggle = find_date_toggle(NOTION_PAGE_ID, ny_date, token)
    if date_toggle is None:
        raise RuntimeError(f"no toggle '{label}' on Notion page — has it been "
                           f"created yet? (alphapai_to_notion.py creates it "
                           f"automatically on first run for that date)")
    print(f"  date toggle: {date_toggle['id']}")

    macro_toggle = find_subtoggle(date_toggle["id"], "宏观日览", token)
    events_toggle = find_subtoggle(date_toggle["id"], "全球重点事件", token)
    # Only require the sub-toggle(s) for the kind(s) we're actually ingesting,
    # so `--kind events` still works on a day where 宏观日览 wasn't added.
    need_macro = args.kind in ("both", "macro")
    need_events = args.kind in ("both", "events")
    if need_macro and not macro_toggle:
        raise RuntimeError("no '宏观日览' sub-toggle found")
    if need_events and not events_toggle:
        raise RuntimeError("no '全球重点事件' sub-toggle found")

    # Render to text (only the toggles we need).
    macro_text = "\n".join(
        block_to_text(b, token, 0)
        for b in list_children(macro_toggle["id"], token)
    ).strip() if macro_toggle else ""
    events_text = "\n".join(
        block_to_text(b, token, 0)
        for b in list_children(events_toggle["id"], token)
    ).strip() if events_toggle else ""

    print(f"  宏观日览  text: {len(macro_text):,} chars")
    print(f"  全球重点事件 text: {len(events_text):,} chars")

    if args.dry_run:
        print("\n=== DRY RUN — macro_text preview (first 500) ===")
        print(macro_text[:500] or "(empty)")
        print("\n=== DRY RUN — events_text preview (first 500) ===")
        print(events_text[:500] or "(empty)")
        return

    opener = make_opener(env)
    out_dir = DATA_DIR / ny_date
    out_dir.mkdir(parents=True, exist_ok=True)

    wrote_macro = False
    wrote_events = False

    # Run macro FIRST so events ingest can dedup against it. Skip if user
    # passed --kind events and macro doesn't exist (warn but don't fail).
    if args.kind in ("both", "macro"):
        if not macro_text:
            print("  WARNING: 宏观日览 toggle is empty — skipping macro ingest")
        else:
            print("\n  >>> calling Claude (macro)")
            api = call_claude(env, "macro", macro_text, ny_date, opener)
            payload = extract_tool_payload(api, "macro")
            # Inject canonical date on each topic (defensive — same as ingestApi.js)
            topics = payload.get("topics") or []
            for t in topics:
                if isinstance(t, dict):
                    t["date"] = ny_date
            output = {
                "topics": topics,
                "_archive": {
                    "source": "notion",
                    "fetched_at": datetime.now(ZoneInfo("UTC")).isoformat(),
                    "raw_text": macro_text,
                    "model": payload.get("_model"),
                    "usage": payload.get("_usage"),
                },
            }
            macro_path = out_dir / "macro.json"
            macro_path.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n")
            print(f"  wrote {macro_path.relative_to(REPO)} ({len(topics)} topic(s))")
            wrote_macro = True

    if args.kind in ("both", "events"):
        if not events_text:
            print("  WARNING: 全球重点事件 toggle is empty — skipping events ingest")
        else:
            print("\n  >>> calling Claude (events)")
            api = call_claude(env, "events", events_text, ny_date, opener)
            payload = extract_tool_payload(api, "events")
            events = payload.get("events") or []
            output = {
                "events": events,
                "_archive": {
                    "source": "notion",
                    "fetched_at": datetime.now(ZoneInfo("UTC")).isoformat(),
                    "raw_text": events_text,
                    "model": payload.get("_model"),
                    "usage": payload.get("_usage"),
                },
            }
            events_path = out_dir / "events.json"
            events_path.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n")
            print(f"  wrote {events_path.relative_to(REPO)} ({len(events)} event(s))")
            wrote_events = True

    # If the requested kind(s) produced nothing (toggle empty / not populated
    # yet), exit non-zero so a scheduled wrapper knows to RETRY later. The
    # 08:05 pull commonly hits this if alphapai hasn't finished — 08:10 catches.
    requested = []
    if args.kind in ("both", "macro"):
        requested.append(wrote_macro)
    if args.kind in ("both", "events"):
        requested.append(wrote_events)
    if requested and not any(requested):
        raise RuntimeError(f"nothing ingested for --kind {args.kind} "
                           f"(toggle empty / not ready yet) — exiting non-zero for retry")

    print("\n  done.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="fetch + render text but don't call Claude or write files")
    parser.add_argument("--kind", choices=["both", "macro", "events", "themes"],
                        default="both",
                        help="which side to ingest (default: both = macro+events; "
                             "'themes' reads this week's Monday Notion 'Theme')")
    parser.add_argument("--date", default=None,
                        help="override NY trading date (YYYY-MM-DD); default = today NY")
    parser.add_argument("--force", action="store_true",
                        help="themes: rebuild even if the Notion text is unchanged")
    args = parser.parse_args()

    env = load_env()
    # Also export proxy env vars so urllib's default opener picks them up too
    # if our explicit opener path is missed somewhere.
    for k in ("HTTPS_PROXY", "HTTP_PROXY"):
        if env.get(k):
            os.environ.setdefault(k, env[k])
    run_pipeline(args, env)


if __name__ == "__main__":
    main()
