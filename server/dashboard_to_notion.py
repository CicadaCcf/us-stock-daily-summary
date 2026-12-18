#!/usr/bin/env python3
"""Mirror a day's classified macro / theme into the "Daily Summary" Notion page.

Reads the dashboard's own src/data/{date}/macro.json and themes.json and writes
them under that date's toggle on the Daily Summary page:
    macro  -> "宏观日览" sub-toggle
    theme  -> "Theme"   sub-toggle   (Mon-Wed only)
Text only -- no images (same convention as the Slack ingest, user 2026-12-17).

Why this exists: macro/theme now come from Slack straight into the dashboard
JSON, bypassing Notion, so the Daily Summary page's 宏观日览 toggle was left
empty (user 2026-12-18). This re-populates it from the classified JSON, which is
richer than the old raw paste and reproducible each day from the same file.

Safe to re-run: the target sub-toggle is cleared and rewritten (idempotent).
It is a pure archive -- 宏观日览 is no longer read by any job (events-pull runs
notion_to_dashboard --kind events only; the macro ingest path is retired), so it
never feeds back into the dashboard.

Date/label convention matches alphapai_to_notion (NY/market date, YYYY/M/D), so
macro/theme land under the SAME date toggle alphapai + events-pull already use.
Reuses alphapai_to_notion's Notion tree helpers. Honors HTTPS_PROXY/HTTP_PROXY
from .env.local for mainland connectivity (alphapai's notion_req reads the
environment, so we export them before calling).

Usage:
    python3 server/dashboard_to_notion.py --date 2026-12-17              # both
    python3 server/dashboard_to_notion.py --date 2026-12-17 --kind macro
    python3 server/dashboard_to_notion.py --date 2026-12-17 --dry-run
"""
from __future__ import annotations
import argparse
import datetime
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))

from alphapai_to_notion import (  # noqa: E402  (reuse the Notion tree helpers)
    load_env, list_children, text_of, find_or_create_date_toggle,
    find_or_create_subtoggle, clear_block_children, append_blocks,
    md_to_rich_text, fmt_date_label, NOTION_PAGE_ID,
)

MACRO_TOGGLE = "宏观日览"
THEME_TOGGLE = "Theme"


def _para(text: str) -> dict:
    return {"object": "block", "type": "paragraph",
            "paragraph": {"rich_text": md_to_rich_text(text)}}


def _heading(text: str) -> dict:
    return {"object": "block", "type": "heading_3",
            "heading_3": {"rich_text": md_to_rich_text(text)}}


def _bullet(text: str, bold: bool = False, children: list | None = None) -> dict:
    rt = md_to_rich_text(text)
    if bold:
        for r in rt:
            r.setdefault("annotations", {})["bold"] = True
    block = {"object": "block", "type": "bulleted_list_item",
             "bulleted_list_item": {"rich_text": rt}}
    if children:
        block["bulleted_list_item"]["children"] = children
    return block


def macro_blocks(topics: list[dict]) -> list[dict]:
    """One classified macro topic -> heading + summary + bullets (+ details as a
    nested paragraph) + tickers."""
    blocks: list[dict] = []
    for t in topics:
        title = t.get("title") or t.get("topic") or "(untitled)"
        blocks.append(_heading(title))
        if t.get("summary"):
            blocks.append(_para(t["summary"]))
        for b in t.get("bullets", []):
            txt = b.get("text") or ""
            if not txt:
                continue
            kids = None
            if b.get("details"):
                kids = [_para(b["details"])]
            blocks.append(_bullet(txt, bold=bool(b.get("important")), children=kids))
        tb = _ticker_bullet(t.get("tickers", []))
        if tb:
            blocks.append(tb)
    return blocks


def _ticker_bullet(tickers: list) -> dict | None:
    """Tickers are a list of symbol strings (occasionally {symbol,name,note}
    dicts). Render one bullet: `关注:` then each symbol as inline code."""
    runs: list[dict] = [{"type": "text", "text": {"content": "关注: "}}]
    any_sym = False
    for tk in tickers:
        if isinstance(tk, dict):
            sym = tk.get("symbol") or tk.get("ticker") or ""
        else:
            sym = str(tk)
        sym = sym.strip()
        if not sym:
            continue
        if any_sym:
            runs.append({"type": "text", "text": {"content": "  "}})
        runs.append({"type": "text", "text": {"content": sym},
                     "annotations": {"code": True}})
        any_sym = True
    if not any_sym:
        return None
    return {"object": "block", "type": "bulleted_list_item",
            "bulleted_list_item": {"rich_text": runs}}


def theme_blocks(themes: list[dict]) -> list[dict]:
    """One theme -> heading + summary + per-group (bold label + point bullets)."""
    blocks: list[dict] = []
    for th in themes:
        blocks.append(_heading(th.get("title") or th.get("theme") or "(theme)"))
        if th.get("summary"):
            blocks.append(_para(th["summary"]))
        tb = _ticker_bullet(th.get("tickers", []))
        if tb:
            blocks.append(tb)
        for g in th.get("groups", []):
            label = g.get("label") or ""
            if label:
                blocks.append(_para(f"**{label}**"))
            for e in g.get("entries", []):
                src = e.get("source") or ""
                for pt in e.get("points", []):
                    if not pt:
                        continue
                    txt = f"[{src}] {pt}" if src else pt
                    blocks.append(_bullet(txt, bold=bool(e.get("important"))))
    return blocks


def push(date: str, kinds: set[str], dry_run: bool = False) -> int:
    env = load_env()
    token = env.get("NOTION_TOKEN")
    if not token:
        print("NOTION_TOKEN missing from .env.local", file=sys.stderr)
        return 2
    # alphapai's notion_req uses a plain opener, so surface the proxy via env.
    for k in ("HTTPS_PROXY", "HTTP_PROXY"):
        if env.get(k):
            os.environ[k] = env[k]

    data_dir = ROOT / "src" / "data" / date
    weekday = datetime.date.fromisoformat(date).weekday()  # Mon=0 .. Sun=6

    plan: list[tuple[str, str, list[dict]]] = []  # (kind, toggle_name, blocks)
    if "macro" in kinds:
        f = data_dir / "macro.json"
        if f.exists():
            topics = json.loads(f.read_text()).get("topics", [])
            if topics:
                plan.append(("macro", MACRO_TOGGLE, macro_blocks(topics)))
            else:
                print(f"  macro: {f} has no topics — skip")
        else:
            print(f"  macro: {f} missing — skip")
    if "themes" in kinds:
        if weekday > 2:
            wd = datetime.date.fromisoformat(date).strftime("%A")
            print(f"  theme {date} ({wd}): Mon–Wed only — skip")
        else:
            f = data_dir / "themes.json"
            if f.exists():
                themes = json.loads(f.read_text()).get("themes", [])
                if themes:
                    plan.append(("themes", THEME_TOGGLE, theme_blocks(themes)))
                else:
                    print(f"  theme: {f} has no themes — skip")
            else:
                print(f"  theme: {f} missing — skip")

    if not plan:
        print("  nothing to write")
        return 0

    if dry_run:
        for kind, toggle, blocks in plan:
            print(f"  [dry-run] {kind} → {fmt_date_label(date)}/{toggle}: "
                  f"{len(blocks)} blocks")
        return 0

    date_toggle = find_or_create_date_toggle(NOTION_PAGE_ID, date, token)
    for kind, toggle, blocks in plan:
        sub = find_or_create_subtoggle(date_toggle, toggle, token)
        removed = clear_block_children(sub, token)
        append_blocks(sub, blocks, token)
        print(f"  {kind} → {fmt_date_label(date)}/{toggle}: "
              f"cleared {removed}, wrote {len(blocks)} blocks")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True, help="YYYY-MM-DD (NY/market date)")
    ap.add_argument("--kind", choices=["macro", "themes", "both"], default="both")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    kinds = {"macro", "themes"} if args.kind == "both" else {args.kind}
    return push(args.date, kinds, dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
