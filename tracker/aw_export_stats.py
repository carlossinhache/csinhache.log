#!/usr/bin/env python3
"""
aw_export_stats.py — Privacy-safe ActivityWatch -> csinhache.log `stats.json` exporter.

Reads buckets from local ActivityWatch (http://127.0.0.1:5600/api/0/), strips ALL raw
window titles and URLs, writes rolled-up numeric counters + sanitized categories to
`/home/carlossinhache/Projects/csinhache.log/stats.json`, and atomically syncs the
6 KB file to the VPS static directory via rsync over SSH.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

AW_API = os.getenv("AW_API_BASE", "http://127.0.0.1:5600/api/0")
OUT_PATH = Path(os.getenv("CSINHACHE_LOG_STATS_PATH", "/home/carlossinhache/Projects/csinhache.log/stats.json"))
VPS_STATS_TARGET = os.getenv("VPS_STATS_TARGET", "vps:/var/www/csinhache.log/stats.json")
# Standard 96 DPI screen-cursor calibration (~3780 px per meter; override with AW_COUNTS_PER_METER)
COUNTS_PER_METER = float(os.getenv("AW_COUNTS_PER_METER", "3780.0"))
SCROLL_METERS_PER_NOTCH = 0.015  # ~1.5 cm scrolled per wheel notch

CODING_KEYWORDS = (
    "code", "vscode", "codium", "cursor", "zed", "nvim", "neovim", "vim",
    "kitty", "alacritty", "konsole", "ghostty", "wezterm", "foot", "tilix",
    "t3", "jetbrains", "pycharm", "idea", "rustrover", "clion", "goland",
    "emacs", "helix", "sublime", "github desktop", "gitkraken", "postman",
)
GAMING_KEYWORDS = (
    "steam_app_", "gamescope", "lutris", "heroic", "minecraft", "prism",
    "balatro", "factorio", "hades", "celeste", "terraria", "stardew",
    "hollow knight", "elden ring", "cyberpunk", "valorant", "cs2", "dota",
    "wine", "proton", "retroarch", "dolphin-emu", "pcsx2", "rpcs3", "ryujinx",
    "osu!", "overwatch", "league", "genshin",
)
MEDIA_KEYWORDS = (
    "sonora", "spotify", "mpv", "vlc", "celluloid", "haruna", "strawberry",
    "clementine", "elisa", "audacious", "plex", "jellyfin", "kodi", "obs",
    "davinci", "resolve",
)
BROWSING_KEYWORDS = (
    "firefox", "zen", "helium", "chromium", "chrome", "brave", "vivaldi", "librewolf",
    "floorp", "waterfox", "falkon", "epiphany", "opera", "edge",
)
CHAT_KEYWORDS = (
    "discord", "vesktop", "armcord", "telegram", "signal", "element", "slack",
    "chatterino", "thunderbird",
)


def api_get(path: str, params: Dict[str, Any] | None = None) -> Any:
    url = f"{AW_API}{path}"
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    with urllib.request.urlopen(url, timeout=6.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def parse_ts(ts: str) -> datetime:
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    return datetime.fromisoformat(ts)


def classify_app(app_name: str) -> Tuple[str, str]:
    """Return (category, sanitized_public_label). Never exposes raw window titles."""
    raw = (app_name or "").strip()
    low = raw.lower()
    if not low or low == "unknown":
        return "other", "Escritorio"

    if any(k in low for k in GAMING_KEYWORDS):
        return "gaming", "Jugando"
    if any(k in low for k in CODING_KEYWORDS):
        if "nvim" in low or "neovim" in low:
            return "coding", "Neovim"
        if "code" in low or "codium" in low:
            return "coding", "VS Code"
        if "t3" in low:
            return "coding", "T3 Code"
        if any(t in low for t in ("konsole", "kitty", "alacritty", "ghostty", "wezterm")):
            return "coding", "Terminal"
        return "coding", "Programando"
    if any(k in low for k in MEDIA_KEYWORDS):
        if "sonora" in low:
            return "media", "Sonora"
        if "resolve" in low or "davinci" in low:
            return "coding", "DaVinci Resolve"
        return "media", "Multimedia"
    if any(k in low for k in BROWSING_KEYWORDS):
        return "browsing", "Navegador"
    if any(k in low for k in CHAT_KEYWORDS):
        return "other", "Chat"
    return "other", "Escritorio"


def fetch_events(bucket_id: str | None, start: datetime, end: datetime, limit: int = 100000) -> List[dict]:
    if not bucket_id:
        return []
    try:
        return api_get(
            f"/buckets/{urllib.parse.quote(bucket_id, safe='')}/events",
            {
                "start": start.isoformat(),
                "end": end.isoformat(),
                "limit": limit,
            },
        )
    except Exception:
        return []


def summarize_range(
    win_events: List[dict],
    afk_events: List[dict],
    inp_events: List[dict],
    local_tz,
) -> dict:
    cat_sec = {"coding": 0.0, "gaming": 0.0, "browsing": 0.0, "media": 0.0, "other": 0.0}
    hourly = [[0.0, 0.0, 0.0, 0.0] for _ in range(24)]  # [code, game, media, idle]

    for ev in win_events:
        dur = float(ev.get("duration") or 0.0)
        if dur <= 0:
            continue
        app = (ev.get("data") or {}).get("app", "")
        cat, _ = classify_app(app)
        cat_sec[cat] += dur

        try:
            hr = parse_ts(ev["timestamp"]).astimezone(local_tz).hour
            if cat == "coding":
                hourly[hr][0] += dur
            elif cat == "gaming":
                hourly[hr][1] += dur
            elif cat == "media":
                hourly[hr][2] += dur
        except Exception:
            pass

    active_sec = 0.0
    idle_sec = 0.0
    longest_idle_sec = 0.0
    for ev in afk_events:
        dur = float(ev.get("duration") or 0.0)
        if dur <= 0:
            continue
        status = (ev.get("data") or {}).get("status", "")
        if status == "afk":
            idle_sec += dur
            if dur > longest_idle_sec:
                longest_idle_sec = dur
            try:
                hr = parse_ts(ev["timestamp"]).astimezone(local_tz).hour
                hourly[hr][3] += dur
            except Exception:
                pass
        elif status == "not-afk":
            active_sec += dur

    # Normalize hourly buckets into 0..100 percentages for the 24h stacked bar chart
    hours_24 = []
    max_hr_total = max((sum(h) for h in hourly), default=1.0)
    scale_base = max(max_hr_total, 1800.0)  # At least 30m full-scale so short sessions stay proportional
    for code_s, game_s, media_s, idle_s in hourly:
        hours_24.append([
            round(min(100.0, (code_s / scale_base) * 100.0)),
            round(min(100.0, (game_s / scale_base) * 100.0)),
            round(min(100.0, (media_s / scale_base) * 100.0)),
            round(min(100.0, (idle_s / scale_base) * 100.0)),
        ])

    presses = 0
    backspaces = 0
    spaces = 0
    clicks_left = 0
    clicks_right = 0
    clicks_middle = 0
    clicks_other = 0
    distance_px = 0.0
    scroll_v = 0.0
    scroll_h = 0.0

    for ev in inp_events:
        d = ev.get("data") or {}
        presses += int(d.get("presses") or 0)
        backspaces += int(d.get("backspaces") or 0)
        spaces += int(d.get("spaces") or 0)
        clicks_left += int(d.get("clicks_left") or 0)
        clicks_right += int(d.get("clicks_right") or 0)
        clicks_middle += int(d.get("clicks_middle") or 0)
        clicks_other += int(d.get("clicks_other") or 0)
        # Fallback if events came from stock aw-watcher-input
        if "clicks_left" not in d and "clicks" in d:
            clicks_left += int(d.get("clicks") or 0)
        distance_px += float(d.get("distance_px") or 0.0)
        scroll_v += float(d.get("scroll_v") or 0.0)
        scroll_h += float(d.get("scroll_h") or 0.0)

    clicks_total = clicks_left + clicks_right + clicks_middle + clicks_other
    cursor_meters = round(distance_px / COUNTS_PER_METER, 2)
    scroll_meters = round((scroll_v + scroll_h) * SCROLL_METERS_PER_NOTCH, 2)
    words_est = round(presses / 5.0)
    backspace_ratio = round((backspaces / presses) * 100.0, 1) if presses > 0 else 0.0

    return {
        "cursor_meters": cursor_meters,
        "cursor_km": round(cursor_meters / 1000.0, 3),
        "clicks_total": clicks_total,
        "clicks_left": clicks_left,
        "clicks_right": clicks_right,
        "clicks_middle": clicks_middle,
        "clicks_other": clicks_other,
        "keystrokes": presses,
        "backspaces": backspaces,
        "spaces": spaces,
        "words_est": words_est,
        "backspace_ratio_pct": backspace_ratio,
        "scroll_meters": scroll_meters,
        "active_seconds": round(active_sec),
        "idle_seconds": round(idle_sec),
        "longest_idle_seconds": round(longest_idle_sec),
        "categories_seconds": {k: round(v) for k, v in cat_sec.items()},
        "hours_24": hours_24,
    }


def detect_right_now(win_bucket: str | None, afk_bucket: str | None, now_utc: datetime) -> dict:
    status = "offline"
    category = "other"
    app_label = "Escritorio"
    updated_at = now_utc.isoformat()

    recent_afk = fetch_events(afk_bucket, now_utc - timedelta(minutes=15), now_utc, limit=1)
    if recent_afk:
        ev = recent_afk[0]
        ts = parse_ts(ev["timestamp"]) + timedelta(seconds=float(ev.get("duration") or 0.0))
        updated_at = ts.isoformat()
        age = (now_utc - ts).total_seconds()
        if age <= 240:
            aw_status = (ev.get("data") or {}).get("status", "")
            status = "afk" if aw_status == "afk" else "online"

    if status == "online":
        recent_win = fetch_events(win_bucket, now_utc - timedelta(minutes=15), now_utc, limit=1)
        if recent_win:
            app = (recent_win[0].get("data") or {}).get("app", "")
            category, app_label = classify_app(app)
    elif status == "afk":
        category = "afk"
        app_label = "Inactivo / AFK"

    return {
        "status": status,
        "category": category,
        "app_label": app_label,
        "updated_at": updated_at,
    }


def extract_mouse_trail(inp_events: List[dict], max_points: int = 180) -> List[List[Any]]:
    """Collect the most recent normalized desktop cursor trail points in chronological order."""
    # ActivityWatch returns newest events first; reverse to chronological order
    points: List[List[Any]] = []
    for ev in reversed(inp_events):
        trail = (ev.get("data") or {}).get("trail")
        if isinstance(trail, list):
            for pt in trail:
                if isinstance(pt, list) and len(pt) >= 3:
                    points.append([float(pt[0]), float(pt[1]), int(pt[2])])
    if len(points) > max_points:
        points = points[-max_points:]
    return points


def extract_week_heatmap(
    inp_events: List[dict],
    week_start_utc: datetime,
    week_start_label: str,
    cols: int = 64,
    rows: int = 18,
) -> dict:
    """Aggregate current calendar week's desktop cursor/click points into a compact 64x18 heatmap."""
    grid: Dict[Tuple[int, int], float] = {}
    clicks = 0
    samples = 0

    for ev in inp_events:
        try:
            if parse_ts(ev["timestamp"]) < week_start_utc:
                continue
        except Exception:
            continue
        trail = (ev.get("data") or {}).get("trail")
        if not isinstance(trail, list):
            continue
        for pt in trail:
            if not (isinstance(pt, list) and len(pt) >= 3):
                continue
            x = float(pt[0])
            y = float(pt[1])
            is_click = int(pt[2]) == 1
            col = min(cols - 1, max(0, int(x * cols)))
            row = min(rows - 1, max(0, int(y * rows)))
            samples += 1
            if is_click:
                clicks += 1
                grid[(col, row)] = grid.get((col, row), 0.0) + 1.0
            else:
                grid[(col, row)] = grid.get((col, row), 0.0) + 0.08

    if not grid:
        return {
            "week_start": week_start_label,
            "cols": cols,
            "rows": rows,
            "clicks": 0,
            "samples": 0,
            "cells": [],
        }

    # Log-scale normalization so peak hotspots don't wash out secondary zones
    logged = {k: math.log1p(v) for k, v in grid.items()}
    max_val = max(logged.values()) or 1.0
    cells = [
        [col, row, max(1, min(100, round((val / max_val) * 100)))]
        for (col, row), val in sorted(logged.items())
    ]

    return {
        "week_start": week_start_label,
        "cols": cols,
        "rows": rows,
        "clicks": clicks,
        "samples": samples,
        "cells": cells,
    }


def read_system_uptime_seconds() -> int:
    try:
        raw = Path("/proc/uptime").read_text(encoding="utf-8").split()[0]
        return int(float(raw))
    except Exception:
        return 0


def main() -> int:
    try:
        buckets = api_get("/buckets/")
    except Exception as e:
        print(f"[aw_export_stats] ActivityWatch not reachable at {AW_API}: {e}", file=sys.stderr)
        return 1

    win_bucket = next((b for b in buckets if b.startswith("aw-watcher-window")), None)
    afk_bucket = next((b for b in buckets if b.startswith("aw-watcher-afk")), None)
    inp_bucket = next(
        (b for b in buckets if b.startswith("aw-watcher-input-evdev")),
        next((b for b in buckets if b.startswith("aw-watcher-input")), None),
    )

    now_local = datetime.now().astimezone()
    local_tz = now_local.tzinfo
    now_utc = now_local.astimezone(timezone.utc)
    start_today = now_local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    start_week = (now_local - timedelta(days=7)).astimezone(timezone.utc)
    start_current_week_local = (now_local - timedelta(days=now_local.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    start_current_week = start_current_week_local.astimezone(timezone.utc)
    start_all = datetime(2020, 1, 1, tzinfo=timezone.utc)

    today_inp = fetch_events(inp_bucket, start_today, now_utc)
    week_inp = fetch_events(inp_bucket, start_week, now_utc)
    today_stats = summarize_range(
        fetch_events(win_bucket, start_today, now_utc),
        fetch_events(afk_bucket, start_today, now_utc),
        today_inp,
        local_tz,
    )
    mouse_trail = extract_mouse_trail(today_inp, max_points=180)
    if not mouse_trail:
        mouse_trail = extract_mouse_trail(week_inp[:100], max_points=180)
    week_heatmap = extract_week_heatmap(
        week_inp,
        start_current_week,
        start_current_week_local.strftime("%Y-%m-%d"),
    )
    week_stats = summarize_range(
        fetch_events(win_bucket, start_week, now_utc),
        fetch_events(afk_bucket, start_week, now_utc),
        week_inp,
        local_tz,
    )
    all_stats = summarize_range(
        fetch_events(win_bucket, start_all, now_utc),
        fetch_events(afk_bucket, start_all, now_utc),
        fetch_events(inp_bucket, start_all, now_utc),
        local_tz,
    )

    payload = {
        "generated_at": now_utc.isoformat(),
        "source": "activitywatch-local",
        "buckets_detected": {
            "window": bool(win_bucket),
            "afk": bool(afk_bucket),
            "input": bool(inp_bucket),
        },
        "right_now": detect_right_now(win_bucket, afk_bucket, now_utc),
        "system_uptime_seconds": read_system_uptime_seconds(),
        "mouse_trail": mouse_trail,
        "week_heatmap": week_heatmap,
        "today": today_stats,
        "week": week_stats,
        "all": all_stats,
    }

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = OUT_PATH.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, OUT_PATH)

    synced = False
    if VPS_STATS_TARGET:
        try:
            res = subprocess.run(
                [
                    "rsync",
                    "-q",
                    "--timeout=8",
                    "--chmod=F644",
                    "-e",
                    "ssh -o BatchMode=yes -o ConnectTimeout=6",
                    str(OUT_PATH),
                    VPS_STATS_TARGET,
                ],
                capture_output=True,
                text=True,
                timeout=12,
            )
            if res.returncode == 0:
                synced = True
            else:
                print(f"[aw_export_stats] VPS sync skipped ({res.stderr.strip()})", file=sys.stderr)
        except Exception as e:
            print(f"[aw_export_stats] VPS sync error: {e}", file=sys.stderr)

    print(
        f"[aw_export_stats] Wrote {OUT_PATH} "
        f"(buckets={payload['buckets_detected']}, status={payload['right_now']['status']}, vps_sync={synced})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
