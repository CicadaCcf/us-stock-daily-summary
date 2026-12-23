#!/usr/bin/env python3
"""
Scrape the company Slack #summary channel (READ-ONLY) and feed its macro /
theme posts into the dashboard's existing classify pipeline.

WHY
  macro (text + chart images) and theme write-ups are posted every workday in
  the company Slack #summary channel — macro by Shichong Cai, theme by Yijie He.
  Until now they were copy-pasted by hand into the Admin drawer. This automates
  that, mirroring the alphapai→events scraper: drive the already-logged-in
  :9222 debug Chrome over CDP, read the posts, download their image attachments,
  and replay the SAME three Admin requests (/api/upload → /api/ingest →
  /api/save) so the output is byte-for-byte what the manual flow produces.

HARD RULE — SLACK IS READ-ONLY
  This script NEVER writes to Slack: no messages, replies, reactions, edits,
  typing into any box. It only opens the channel, scrolls to load, reads the
  DOM, and downloads image files through the logged-in session. (Opening a
  channel does make Slack passively mark it read — a view side-effect, not a
  content write.) See memory slack-read-only.

ROUTING (by sender — more robust than the <...> tag, which is a secondary check)
  Yijie He      → theme  → src/data/{date}/themes.json   (Mon–Wed)
  Shichong Cai  → macro  → src/data/{date}/macro.json     (Mon big + Tue–Fri)
  anyone else   → ignored

DATE
  Each post is filed under the NY trading date it covers. We take that from the
  post's `<... MM/DD>` tag when present (last date wins for a Mon weekend range),
  else fall back to --date, else the latest NY weekday.

IMAGES
  Downloaded via the logged-in session and POSTed to /api/upload, which stores
  them at public/uploads/{date}/{hash}.ext — the same per-date archive the
  dashboard already serves and git-commits. NOT pushed to Notion.

USAGE
  python3 server/slack_summary_scrape.py                 # both kinds, auto date
  python3 server/slack_summary_scrape.py --kind macro    # only macro
  python3 server/slack_summary_scrape.py --date 2026-12-16
  python3 server/slack_summary_scrape.py --dry-run       # read + print, no write
"""

import argparse
import asyncio
import datetime
import json
import re
import sys
import urllib.request
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    from backports.zoneinfo import ZoneInfo  # type: ignore

ROOT = Path(__file__).resolve().parent.parent

DEFAULT_CDP = "http://localhost:9222"
DEFAULT_BASE = "http://localhost:5180"          # the vite dev server (ingest API)
CHANNEL_ID = "C08BDT42TGV"                        # #summary (Panoramic Hills)

# Sender display name → kind. Matched case-insensitively as a substring so a
# trailing "(He/Him)" etc. still routes correctly.
SENDER_KIND = {
    "yijie he": "themes",
    "shichong cai": "macro",
}

# Marker dir for idempotency (one publish per kind per NY date).
MARKER_DIR = ROOT / "data_archive" / "slack_summary"


def log(*a):
    print(f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}]", *a, flush=True)


def latest_market_folder() -> str:
    """The folder macro/theme must land in: the most recent src/data/{date}
    that has market.json.

    This is the authoritative anchor — NOT the post's <...> tag. The frontend
    derives its date list from market.json (src/data/index.js), so the day the
    dashboard shows as "current" is exactly the newest market-bearing folder,
    and that is where the manual process always filed macro (macro has always
    coexisted with market in the same folder). A tag-derived date does NOT work:
    Shichong Cai's tag lag is inconsistent (seen both tag == folder and
    tag == folder − 1), so a `tag + 1` rule put 2026-12-18's macro on a folder
    with no market, where the dashboard couldn't show it (the bug the user hit
    2026-12-18). daily_update runs ~05:30 BJT, before this job, so the newest
    market folder is fresh each morning. Falls back to the newest data folder,
    then today."""
    data = ROOT / "src" / "data"
    folders = [p.name for p in data.glob("20*-*-*")
               if re.fullmatch(r"\d{4}-\d{2}-\d{2}", p.name)]
    with_market = sorted(f for f in folders if (data / f / "market.json").exists())
    if with_market:
        return with_market[-1]
    return sorted(folders)[-1] if folders else datetime.date.today().isoformat()


def latest_themes_on_or_before(date: str) -> Path | None:
    """The most recent src/data/{d}/themes.json with d <= `date`. Used to carry
    the weekly theme forward to a Mon–Wed day Slack didn't surface it on."""
    data = ROOT / "src" / "data"
    cands = sorted(
        p for p in data.glob("20*-*-*")
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", p.name)
        and p.name <= date and (p / "themes.json").exists()
    )
    return (cands[-1] / "themes.json") if cands else None


def covered_tag(text: str):
    """The post's `<... MM/DD>` tag (the session it discusses), for a sanity log
    only — never to choose the folder (see latest_market_folder)."""
    m = re.search(r"<([^>]*)>", text or "")
    if not m:
        return None
    md = re.findall(r"(\d{1,2})\s*/\s*(\d{1,2})", m.group(1))
    return "/".join(md[-1]) if md else None


# --------------------------------------------------------------------------
# Slack reading (READ-ONLY)
# --------------------------------------------------------------------------

# Returns every currently-rendered message block. Slack only shows the sender
# name on the FIRST message of a consecutive same-sender group, so a block may
# have sender="" — the caller carries the last seen sender forward.
JS_EXTRACT = r"""() => {
  const out = [];
  const blocks = document.querySelectorAll('[data-qa="message_container"]');
  blocks.forEach(n => {
    const sender = (n.querySelector('[data-qa="message_sender_name"]')?.innerText || '').trim();
    const ts = n.querySelector('.c-timestamp')?.getAttribute('data-ts') || '';
    const textEl = n.querySelector('[data-qa="message-text"], .p-rich_text_section');
    const text = textEl ? textEl.innerText : '';
    const imgs = [];
    n.querySelectorAll('img').forEach(img => {
      const s = img.src || '';
      if (!s || !(s.includes('files.slack.com') || s.includes('/files-tmb/'))) return;
      // Prefer the full-file anchor the thumbnail sits inside, if any.
      let full = null;
      let a = img.closest('a');
      if (a && a.href && a.href.includes('files.slack.com')) full = a.href;
      imgs.push({ thumb: s, full });
    });
    out.push({ sender, ts, text, imgs });
  });
  return out;
}"""


async def find_summary_page(browser):
    """Locate the already-open #summary tab in the shared debug Chrome."""
    for ctx in browser.contexts:
        for pg in ctx.pages:
            if CHANNEL_ID in pg.url:
                return pg
    log(f"ERROR: no open Slack tab on #summary ({CHANNEL_ID}). "
        "Open it once in the :9222 Chrome and keep it open.")
    sys.exit(4)


async def read_rows(page, scrolls, verbose=False):
    """Scroll to load and return a de-duplicated, sender-carried-forward list of
    message dicts. READ-ONLY: only navigation/scroll/DOM reads happen here.
    The caller owns the playwright context so `page` stays alive afterward for
    image downloads."""
    log(f"reading {page.url}")
    await asyncio.sleep(1.0)

    # The user's tab keeps its last scroll position, so the NEWEST posts may not
    # be loaded. Jump to the bottom first (read-only) so we never miss today's
    # post, then collect from the bottom upward.
    for _ in range(4):
        await page.evaluate(
            """() => {
                const sc = document.querySelector(
                  '.c-scrollbar__hider, [data-qa="slack_kit_list"], .p-workspace__primary_view_body');
                if (sc) sc.scrollTop = sc.scrollHeight;
            }"""
        )
        await asyncio.sleep(0.5)

    # Collect from the bottom (newest) upward. Scrolling the message list up
    # loads older virtualized rows. Merge across passes, de-duped.
    merged = {}

    def merge(rows):
        for r in rows:
            key = (r["ts"], (r["text"] or "")[:60])
            if key not in merged:
                merged[key] = r

    merge(await page.evaluate(JS_EXTRACT))
    for i in range(scrolls):
        try:
            await page.evaluate(
                """() => {
                    const sc = document.querySelector(
                      '.c-scrollbar__hider, [data-qa="slack_kit_list"], .p-workspace__primary_view_body');
                    if (sc) sc.scrollBy(0, -1200);
                }"""
            )
            await asyncio.sleep(0.6)
            merge(await page.evaluate(JS_EXTRACT))
        except Exception as e:
            if verbose:
                log(f"  scroll {i} warn: {e}")
            break

    # Keep DOM order (top→bottom) by ts so sender carry-forward is correct.
    rows = sorted(merged.values(), key=lambda r: float(r["ts"] or 0))
    last_sender = ""
    for r in rows:
        if r["sender"]:
            last_sender = r["sender"]
        else:
            r["sender"] = last_sender
    return rows


async def download_images(page, imgs):
    """Download each image through the page's logged-in session. Returns a list
    of (bytes, ext). Prefers the full-file anchor; upgrades a thumbnail to a
    larger size. READ-ONLY (GET only)."""
    out = []
    req = page.context.request
    for im in imgs:
        url = im.get("full")
        if not url:
            # Upgrade thumbnail size when we only have the _NNN.png thumb.
            url = re.sub(r"_(\d{2,4})\.(png|jpg|jpeg)(\?|$)", r"_1024.\2\3",
                         im["thumb"])
        try:
            resp = await req.get(url)
            if not resp.ok:
                # Fall back to the raw thumbnail if the upgrade 404s.
                resp = await req.get(im["thumb"])
            if not resp.ok:
                log(f"  [warn] image GET {resp.status}: {url[:80]}")
                continue
            body = await resp.body()
            ctype = (resp.headers or {}).get("content-type", "")
            ext = "png" if "png" in ctype else ("jpg" if ("jpeg" in ctype or "jpg" in ctype) else None)
            if ext is None:
                ext = "png" if url.lower().split("?")[0].endswith(".png") else "jpg"
            out.append((body, ext))
        except Exception as e:
            log(f"  [warn] image download failed ({e}): {url[:80]}")
    return out


# --------------------------------------------------------------------------
# Dashboard API replay (same 3 requests the Admin drawer makes)
# --------------------------------------------------------------------------

def _post_json(base, path, payload, timeout=600):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        base + path, data=data,
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _b64(data: bytes) -> str:
    import base64
    return base64.b64encode(data).decode("ascii")


def ingest_and_save(base, kind, date, text, images, dry_run=False):
    """images: list of (bytes, ext). Replays /api/upload (each), /api/ingest,
    /api/save. Returns the saved path, or None on dry-run/empty."""
    # 1. upload each image → persistent /uploads/{date}/{hash}.ext URL
    image_urls, b64s = [], []
    for body, ext in images:
        b = _b64(body)
        b64s.append(b)
        if dry_run:
            image_urls.append(f"(dry-run {len(body)}B .{ext})")
            continue
        up = _post_json(base, "/api/upload",
                        {"date": date, "b64": b, "filename": f"slack.{ext}"})
        if not up.get("ok"):
            raise RuntimeError(f"/api/upload failed: {up.get('error')}")
        image_urls.append(up["url"])

    log(f"  {kind}: text={len(text)} chars, images={len(images)} -> {date}")
    if dry_run:
        log(f"  [dry-run] would /api/ingest + /api/save ({kind})")
        return None

    # 2. classify (text + images). Server resolves image_indexes → image_urls.
    ing = _post_json(base, "/api/ingest", {
        "kind": kind, "date": date,
        "text": text or None,
        "images": b64s or None,
        "image_urls": image_urls or None,
    })
    if not ing.get("ok") or "data" not in ing:
        raise RuntimeError(f"/api/ingest failed: {ing.get('error') or ing}")

    # 3. persist
    sv = _post_json(base, "/api/save",
                    {"kind": kind, "date": date, "data": ing["data"]})
    if not sv.get("ok"):
        raise RuntimeError(f"/api/save failed: {sv.get('error')}")
    return sv.get("path")


# --------------------------------------------------------------------------

def pick_latest_per_kind(rows, want_kinds):
    """From all read messages, pick the single most-recent post for each wanted
    kind (by sender). Returns {kind: row}."""
    chosen = {}
    for r in rows:  # rows are ascending by ts; later overwrites → latest wins
        kind = SENDER_KIND.get((r["sender"] or "").strip().lower())
        if kind and kind in want_kinds and (r["text"] or r["imgs"]):
            chosen[kind] = r
    return chosen


async def main_async(args):
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        log("ERROR: playwright not installed for this python")
        return 2

    want = {"macro", "themes"} if args.kind == "both" else {args.kind}
    target_date = args.date or latest_market_folder()

    # One playwright scope owns the whole flow so `page` stays alive for the
    # image downloads that follow the read.
    async with async_playwright() as p:
        try:
            browser = await p.chromium.connect_over_cdp(args.cdp)
        except Exception as e:
            log(f"ERROR: cannot connect to Chrome at {args.cdp}: {e}")
            log("  Is the :9222 debug Chrome up and logged into Slack? "
                "(scripts/ensure_debug_chrome.sh)")
            return 3

        page = await find_summary_page(browser)
        rows = await read_rows(page, args.scrolls, args.verbose)
        log(f"read {len(rows)} message block(s); "
            f"senders: {sorted({r['sender'] for r in rows if r['sender']})}")

        chosen = pick_latest_per_kind(rows, want)
        if not chosen:
            log(f"no posts found for {sorted(want)} — nothing to do")
            return 0

        MARKER_DIR.mkdir(parents=True, exist_ok=True)
        rc = 0
        mirrored: list[tuple[str, str]] = []  # (kind, date) saved → mirror to Notion
        for kind, row in chosen.items():
            date = target_date  # anchored to the latest market folder, not the tag
            # Theme (主题追踪) only belongs in the Mon–Wed report (user 2026-12-18:
            # "sync 只在周一到周三的周报体现，其他的不用"). The report's weekday is
            # the market/NY date shown in the title, so gate on target_date's
            # weekday: Mon=0, Tue=1, Wed=2; Thu/Fri/weekend → skip theme entirely.
            if kind == "themes" and datetime.date.fromisoformat(date).weekday() > 2:
                wd = datetime.date.fromisoformat(date).strftime("%A")
                log(f"  themes {date} ({wd}): theme is Mon–Wed only — skip")
                continue
            tag = covered_tag(row["text"])
            if tag:
                log(f"  ({kind} tag says {tag}; filing to market folder {date})")
            marker = MARKER_DIR / f".published_{kind}_{date}"
            if marker.exists() and not args.force and not args.dry_run:
                log(f"  {kind} {date}: marker exists, skip (use --force)")
                continue
            log(f"=== {kind} from {row['sender']} → {date} "
                f"(ts {row['ts']}, {len(row['imgs'])} img) ===")
            images = await download_images(page, row["imgs"])
            if len(images) < len(row["imgs"]):
                log(f"  [warn] got {len(images)}/{len(row['imgs'])} images")
            try:
                saved = ingest_and_save(args.base, kind, date, row["text"], images,
                                        dry_run=args.dry_run)
                if saved:
                    marker.touch()
                    log(f"  wrote {saved} (marker written)")
                    mirrored.append((kind, date))
            except Exception as e:
                log(f"  ERROR ({kind} {date}): {e}")
                rc = 1

        # Theme carry-forward (user 2026-12-23: "周一到周三都需要theme…直接用存的").
        # The theme is a weekly/sticky section (same content all week) and
        # Yijie He's post routinely scrolls out of the Slack load window, so it
        # often isn't in `chosen`. On a Mon–Wed market day, if target_date still
        # has no themes.json (not found in Slack this run), carry the most recent
        # existing theme forward — the same content already archived in Notion —
        # so every Mon–Wed report shows the current theme. A fresh Slack theme,
        # when found, wins (its file already exists, so this is skipped).
        if ("themes" in want and not args.dry_run
                and datetime.date.fromisoformat(target_date).weekday() <= 2):
            tgt = ROOT / "src" / "data" / target_date / "themes.json"
            if tgt.exists():
                pass  # a theme was written this run (or already present)
            else:
                prev = latest_themes_on_or_before(target_date)
                if prev:
                    data = json.loads(prev.read_text())
                    for t in data.get("themes", []):
                        t["date"] = target_date
                    tgt.parent.mkdir(parents=True, exist_ok=True)
                    tgt.write_text(json.dumps(data, ensure_ascii=False, indent=2))
                    (MARKER_DIR / f".published_themes_{target_date}").touch()
                    log(f"  theme {target_date}: carried forward from "
                        f"{prev.parent.name} ({len(data.get('themes', []))} theme(s))")
                    mirrored.append(("themes", target_date))
                else:
                    log(f"  theme {target_date}: no prior themes.json to carry forward")

        # Mirror the classified macro/theme into the "Daily Summary" Notion page
        # (宏观日览 / Theme sub-toggles, text only). Done AFTER the loop so the
        # proxy env it sets for api.notion.com never routes the localhost ingest
        # calls above. A Notion failure is logged but never fails the dashboard
        # write (the archive is secondary). --no-notion skips it.
        if mirrored and not args.dry_run and not args.no_notion:
            try:
                from dashboard_to_notion import push as notion_push
                for kind, date in mirrored:
                    try:
                        notion_push(date, {kind})
                    except Exception as ne:
                        log(f"  [warn] Notion mirror failed ({kind} {date}): {ne}")
            except Exception as ie:
                log(f"  [warn] Notion mirror unavailable: {ie}")
        return rc


def main():
    ap = argparse.ArgumentParser(description="Read-only Slack #summary → macro/theme ingest")
    ap.add_argument("--kind", choices=["macro", "themes", "both"], default="both")
    ap.add_argument("--date", default=None, help="Force NY date YYYY-MM-DD for all posts")
    ap.add_argument("--cdp", default=DEFAULT_CDP)
    ap.add_argument("--base", default=DEFAULT_BASE, help="vite dev server (ingest API)")
    ap.add_argument("--scrolls", type=int, default=6, help="viewport scroll-ups to load history")
    ap.add_argument("--force", action="store_true", help="ignore today's marker")
    ap.add_argument("--no-notion", action="store_true",
                    help="skip mirroring macro/theme into the Daily Summary Notion page")
    ap.add_argument("--dry-run", action="store_true", help="read + print, write nothing")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()
    sys.exit(asyncio.run(main_async(args)))


if __name__ == "__main__":
    main()
