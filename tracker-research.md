# Personal Activity & Telemetry Tracker Research

Research on available tools, APIs, and self-hosted pipelines to power a personal site displaying quirky computer telemetry (mouse movement distance, idle/AFK time, words/keystrokes typed, gaming hours, and music listening).

---

## 1. Mouse Distance, Keystrokes, Words Typed & Idle Time

### ActivityWatch (Recommended Core — Open Source, Local-First)
- **URL:** https://activitywatch.net/
- **License:** MPL-2.0 (free, open-source, runs locally on Linux, macOS, Windows, Android)
- **What it tracks natively:**
  - Active app & window title (`aw-watcher-window`)
  - Idle / AFK time (`aw-watcher-afk`) — detects when keyboard/mouse stop moving
  - Browser tab activity (`aw-watcher-web`)
- **Quirky input extension (`aw-watcher-input`):**
  - Tracks **mouse cursor distance (pixels/meters)**, **mouse clicks**, **scroll distance**, and **keystroke counts** (privacy-safe: counts presses, does *not* store what you typed).
  - Words typed can be estimated cleanly as `keystrokes / 5` (standard WPM word unit) or counted via spacebar press events.
- **Why it's great for a website:** Built-in local REST API (`http://localhost:5600/api/0/`) and Python client (`aw-client`), making it easy to run a cron/daemon every 5–15 minutes that aggregates **sanitized totals only** (never raw window titles) and pushes a tiny `stats.json` to your website (Cloudflare KV, GitHub Gist, Supabase, or a tiny VPS).

### InputScope (Open-Source WhatPulse Alternative)
- **URL:** https://github.com/suurjaak/InputScope
- **License:** MIT (Python, cross-platform: Windows, Linux, macOS)
- **What it tracks:** Exact mouse movement distance, clicks, scroll wheel, keystrokes, keyboard/mouse heatmaps, and per-app input totals stored in local SQLite.
- **Best for:** Deep input stats and generating visual mouse/keyboard heatmaps without any cloud dependency.

### WhatPulse (Turnkey Freemium Option)
- **URL:** https://whatpulse.org/
- **Platforms:** Windows, macOS, Linux
- **What it tracks:** Keystrokes, clicks, mouse distance (km/miles), mouse heatmaps, uptime, per-app/game APM, and network bandwidth.
- **API:** Provides a public Web API (`https://api.whatpulse.org/user.php?user=...&format=json`) so your portfolio can fetch lifetime/recent input counts directly without self-hosting a collector.
- **Trade-off:** Closed-source freemium SaaS (free tier covers core counters + API; deeper analytics/history require subscription).

### KeyStats (Lightweight Open-Source Menu-Bar Tracker)
- **URL:** https://github.com/debugtheworldbot/keyStats
- **Platforms:** Windows & macOS
- **What it tracks:** Daily mouse travel distance, scroll distance, clicks, and keystroke counts with lightweight tray UI and optional encrypted sync.

> **OS Permission Note:** On macOS (Input Monitoring / Accessibility) and Linux Wayland (compositor permissions or `evdev` group membership), low-level input counters require explicit permission. On Linux Wayland specifically, reading `/dev/input/event*` via a tiny custom Rust/Python `evdev` daemon is often the cleanest way to count pixels/clicks/keys reliably.

---

## 2. Music Listening & Live Status

### ListenBrainz (Open-Source Music Scrobbling — Configured for `csinhache`)
- **Profile:** https://listenbrainz.org/user/csinhache/
- **Status:** Active (`114,336+` scrobbles, submitting natively from Sonora + Last.fm history import).
- **Verified public CORS `*` endpoints wired into `index.html`:**
  - `GET https://api.listenbrainz.org/1/user/csinhache/listen-count` (lifetime total)
  - `GET https://api.listenbrainz.org/1/user/csinhache/listens?count=8` (recent play history)
  - `GET https://api.listenbrainz.org/1/user/csinhache/playing-now` (fallback live track)
  - `GET https://api.listenbrainz.org/1/stats/user/csinhache/artists?range=month&count=5` and `range=week` (top artists; note `this_week` / `year` / `all_time` can return `204 No Content` until computed)

### Sonora Live Now Playing (Already Deployed on Your Desktop + VPS)
- **Live JSON Endpoint (CORS `*`, `no-store`):** `GET https://carlossinhache.lol/api/now-playing/csinhache`
- **How it works:** Desktop `minetwitch-now-playing.service` polls `org.mpris.MediaPlayer2.sonora` every 2s and pushes live track + heartbeat (`isPlaying`, `title`, `artist`, `album`, `url`, `artUrl`, `startedAt`, `updatedAt`). Automatically flips `isPlaying: false` after 3 min idle for a clean "Last Played" state.

### Last.fm (Classic Scrobbling Standard)
- **URL:** https://www.last.fm/api
- **What it tracks:** Massive ecosystem of scrobblers for Spotify, Tidal, Apple Music, local players, and vinyl trackers.
- **API:** Simple JSON endpoints (`user.getrecenttracks`, `user.gettopartists`) — proxy via a serverless route to keep your API key private.

### Lanyard (Real-Time Discord + Spotify + Game Presence)
- **URL:** https://github.com/Phineas/lanyard
- **How it works:** Join the Lanyard Discord server once, and it exposes your live Discord presence (online/idle/dnd, currently playing Spotify track with album art + timestamps, and active game or VS Code/Neovim Rich Presence) via REST (`api.lanyard.rest/v1/users/{id}`) and WebSocket (`wss://api.lanyard.rest/socket`).
- **Best for:** Instant zero-latency "Right Now" badge on your site's hero.

---

## 3. Gaming & Coding Telemetry

- **Steam Web API:** `IPlayerService/GetRecentlyPlayedGames` and `GetOwnedGames` for total hours, 2-week playtime, and game banners (call from a backend/edge function to protect your Steam API key).
- **RetroAchievements / Playnite / Exophase:** Great if you also play non-Steam, console, or emulator games.
- **WakaTime / Wakapi (Self-Hosted):** Tracks coding hours, languages, and editors (`Neovim`, `VS Code`, etc.). [Wakapi](https://github.com/muety/wakapi) is a lightweight Go open-source drop-in replacement for WakaTime with JSON stats endpoints.

---

## 4. Recommended Architecture for Your Personal Site

```text
[ Your Machine ]
  ├── ActivityWatch (aw-watcher-window + aw-watcher-afk + aw-watcher-input)
  └── Tiny sync script (every 10 min) ──► Aggregates ONLY safe counters (km, clicks, words, idle mins)
                                               │
                                               ▼
[ Public Edge Store / JSON Endpoint ]  (Cloudflare Worker + KV, or static JSON updated via API)
                                               │
[ Your Portfolio Frontend ] ◄──────────────────┼── Lanyard WebSocket (live status / Spotify / active game)
                                               ├── ListenBrainz or Last.fm API (music history & top tracks)
                                               └── Steam Web API (cached via edge function for gaming hours)
```

### Privacy Rule of Thumb
Never expose raw ActivityWatch buckets publicly (they contain exact window titles, URLs, and private file names). Always run a small local aggregator that exports only rolled-up numbers and safe categories (`coding`, `gaming`, `browsing`, `idle`, `cursor_meters`, `keystrokes`, `clicks`, `scroll_meters`).
