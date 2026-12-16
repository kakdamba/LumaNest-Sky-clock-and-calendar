"""LumaNest OTA Sky Schedule Sync (GitHub Actions / Local).

Runs daily at 2:00 AM IST (20:30 UTC) and every 30 minutes on pre-TS Wednesdays
until the upcoming Traveling Spirit is found and seeded in events_seed.json.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def _us_pacific_dst_offset(dt_naive: datetime) -> timedelta:
    """US Pacific DST: 2nd Sunday in March 02:00 -> 1st Sunday in November 02:00."""
    y = dt_naive.year
    mar1 = datetime(y, 3, 1)
    dst_start = mar1 + timedelta(days=(6 - mar1.weekday()) % 7 + 7, hours=2)
    nov1 = datetime(y, 11, 1)
    dst_end = nov1 + timedelta(days=(6 - nov1.weekday()) % 7, hours=2)
    if dst_start <= dt_naive < dst_end:
        return timedelta(hours=-7)
    return timedelta(hours=-8)


class _PacificFallback(tzinfo):
    def utcoffset(self, dt):
        return _us_pacific_dst_offset(dt.replace(tzinfo=None))

    def dst(self, dt):
        off = _us_pacific_dst_offset(dt.replace(tzinfo=None))
        return timedelta(hours=1) if off == timedelta(hours=-7) else timedelta(0)

    def tzname(self, dt):
        return "PDT" if self.dst(dt) else "PST"


def _load_zone(key: str, fallback: tzinfo) -> tzinfo:
    try:
        return ZoneInfo(key)
    except ZoneInfoNotFoundError:
        return fallback


PT_ZONE = _load_zone("America/Los_Angeles", _PacificFallback())
IST_ZONE = _load_zone("Asia/Kolkata", timezone(timedelta(hours=5, minutes=30), name="IST"))

# Matches SkyEventEngine.kt TS_VISIT_ANCHOR (2026-10-08 00:00 PT, 14-day cadence)
TS_ANCHOR_PT = datetime(2026, 10, 8, 0, 0, 0, tzinfo=PT_ZONE)

SEED_PATHS = [
    Path("app/src/main/assets/events_seed.json"),
    Path("desktop/src/main/resources/events_seed.json"),
]

WIKI_API_URL = (
    "https://sky-children-of-the-light.fandom.com/api.php"
    "?action=parse&page=Traveling_Spirits&prop=wikitext&format=json"
)
TGC_NEWS_URL = "https://www.thatskygame.com/news"

USER_AGENT = "LumaNest-OTA-Sync/1.0 (+https://github.com/kakdamba/LumaNest-Sky-clock-and-calendar)"


def next_ts_window(now_utc: datetime) -> tuple[datetime, datetime]:
    """Return (start_utc, end_utc) for the current or next bi-weekly TS visit."""
    now_pt = now_utc.astimezone(PT_ZONE)
    days_between = (now_pt - TS_ANCHOR_PT).days
    cycles = days_between // 14 if days_between >= 0 else (days_between // 14) - 1
    candidate_start = TS_ANCHOR_PT + timedelta(days=cycles * 14)
    candidate_end = candidate_start + timedelta(days=4)

    if candidate_end.astimezone(timezone.utc) <= now_utc:
        candidate_start += timedelta(days=14)
        candidate_end = candidate_start + timedelta(days=4)

    return candidate_start.astimezone(timezone.utc), candidate_end.astimezone(timezone.utc)


def parse_iso(iso_str: str) -> datetime:
    return datetime.fromisoformat(iso_str.replace("Z", "+00:00"))


def has_ts_for_window(events: list[dict], start_utc: datetime, end_utc: datetime) -> bool:
    for ev in events:
        if ev.get("category") != "TRAVELING_SPIRIT":
            continue
        try:
            s = parse_iso(ev["startIso"])
            e = parse_iso(ev["endIso"])
            if s <= end_utc and e >= start_utc:
                return True
        except Exception:
            continue
    return False


def fetch_text(url: str, timeout: int = 15) -> str | None:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                return resp.read().decode("utf-8", errors="replace")
    except Exception as exc:
        print(f"[warn] fetch failed for {url}: {exc}")
    return None


def extract_ts_from_wikitext(wikitext: str, start_pt: datetime) -> str | None:
    """Find a confirmed Traveling Spirit name matching the expected arrival date."""
    month_full = start_pt.strftime("%B")
    month_abbr = start_pt.strftime("%b")
    day = str(start_pt.day)
    year = str(start_pt.year)

    date_patterns = [
        rf"{month_full}\s+{day},?\s*{year}",
        rf"{month_abbr}\s+{day},?\s*{year}",
    ]

    for line in wikitext.splitlines():
        if not any(re.search(pat, line, re.IGNORECASE) for pat in date_patterns):
            continue
        # Wiki tables typically link spirit names as [[Spirit Name]] or {{Spirit|Spirit Name}}
        for match in re.finditer(r"\[\[([^|\]]+?)(?:\|[^\]]+)?\]\]", line):
            candidate = match.group(1).strip()
            if any(
                skip in candidate.lower()
                for skip in ("season of", "file:", "category:", "traveling spirit", "hidden forest", "daylight prairie", "isle of dawn", "golden wasteland", "valley of triumph", "vault of knowledge")
            ):
                continue
            if 3 <= len(candidate) <= 45 and not candidate[0].isdigit():
                return candidate

        for match in re.finditer(r"\{\{Spirit\|([^|}]+)", line, re.IGNORECASE):
            candidate = match.group(1).strip()
            if 3 <= len(candidate) <= 45:
                return candidate

    return None


def check_tgc_news() -> str | None:
    html_text = fetch_text(TGC_NEWS_URL)
    if not html_text:
        return None
    m = re.search(r"this-month-in-sky-([a-z]+-\d{4})-edition", html_text, re.IGNORECASE)
    return m.group(0) if m else None


def make_slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def main() -> int:
    now_utc = datetime.now(timezone.utc)
    now_ist = now_utc.astimezone(IST_ZONE)
    start_utc, end_utc = next_ts_window(now_utc)
    start_pt = start_utc.astimezone(PT_ZONE)
    end_pt = (end_utc - timedelta(seconds=1)).astimezone(PT_ZONE)

    primary_seed = SEED_PATHS[0]
    if not primary_seed.exists():
        print(f"[error] Missing {primary_seed}")
        return 1

    meta = json.loads(primary_seed.read_text(encoding="utf-8"))
    events = meta.get("events", [])
    already_seeded = has_ts_for_window(events, start_utc, end_utc)

    event_name = os.environ.get("GITHUB_EVENT_NAME", "manual")
    is_daily_2am_ist = now_ist.hour == 2 and now_ist.minute < 30
    is_pre_ts_wednesday = now_ist.weekday() == 2 and (start_utc - now_utc) <= timedelta(hours=36)

    print(
        f"[info] IST={now_ist.strftime('%Y-%m-%d %H:%M %Z')} | "
        f"Next TS PT={start_pt.strftime('%Y-%m-%d')} | "
        f"already_seeded={already_seeded} | event={event_name}"
    )

    if already_seeded and not is_daily_2am_ist and event_name != "workflow_dispatch":
        print("[skip] Upcoming TS already seeded; skipping Wednesday retry.")
        return 0

    latest_news = check_tgc_news()
    if latest_news:
        print(f"[info] Latest TGC 'This Month in Sky' slug detected: {latest_news}")

    if already_seeded:
        print("[ok] Upcoming TS is already present in events_seed.json.")
        return 0

    if not is_pre_ts_wednesday and not is_daily_2am_ist and event_name != "workflow_dispatch":
        print("[skip] Not pre-TS Wednesday or 2:00 AM IST window.")
        return 0

    raw_wiki = fetch_text(WIKI_API_URL)
    if not raw_wiki:
        print("[warn] Could not fetch Sky Wiki API; will retry later.")
        return 0

    try:
        wiki_json = json.loads(raw_wiki)
        wikitext = wiki_json.get("parse", {}).get("wikitext", {}).get("*", "")
    except Exception as exc:
        print(f"[warn] Invalid Sky Wiki JSON: {exc}")
        return 0

    spirit_name = extract_ts_from_wikitext(wikitext, start_pt)
    if not spirit_name:
        print("[info] TS name not yet published for this window. Will retry on next slot.")
        return 0

    print(f"[found] Verified Traveling Spirit: {spirit_name}")

    new_version = now_ist.strftime("%Y.%m.%d")
    if meta.get("version", "") >= new_version:
        # Ensure strictly increasing version string if multiple updates happen same day
        new_version = f"{new_version}.{now_ist.strftime('%H%M')}"

    new_event = {
        "id": f"traveling_spirit_{make_slug(spirit_name)}_{start_pt.year}",
        "name": f"Traveling Spirit: {spirit_name}",
        "description": (
            f"Visiting spirit ({start_pt.strftime('%b %d')} – {end_pt.strftime('%b %d')} PST) "
            "with limited-time cosmetics and Wing Buff."
        ),
        "category": "TRAVELING_SPIRIT",
        "startIso": start_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "endIso": (end_utc - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "timezone": "America/Los_Angeles",
        "status": "CONFIRMED_TGC",
        "source": "Thatgamecompany / Sky Wiki",
        "sourceUrl": "https://www.thatskygame.com/",
        "lastVerified": now_ist.strftime("%Y-%m-%d"),
        "isFavorite": True,
    }

    meta["version"] = new_version
    meta["generatedAt"] = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    meta["events"] = [new_event] + events

    formatted = json.dumps(meta, indent=2, ensure_ascii=False) + "\n"
    for path in SEED_PATHS:
        if path.parent.exists():
            path.write_text(formatted, encoding="utf-8")
            print(f"[updated] {path} -> version {new_version}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
