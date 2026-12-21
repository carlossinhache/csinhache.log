# csinhache.log

Personal site featuring three sections — **Blog**, **Logger** (default), and **Portfolio** — styled with a sprite-extracted violet/gold palette (`nerd.gif`, `salut.gif`, `sitting.gif`) and wired to live local & public telemetry.

## Live Data Sources
- **ActivityWatch + `aw-awatcher` (KDE Plasma Wayland):** Active window categories & AFK/idle streaks.
- **Wayland `evdev` Input Watcher (`tracker/aw_watcher_input_evdev.py`):** Privacy-safe numeric counters only (Euclidean mouse distance, L/R/M clicks, scroll, keystrokes, backspaces — never logs key text).
- **Sonora Now Playing:** `https://carlossinhache.lol/api/now-playing/csinhache`
- **ListenBrainz (`csinhache`):** Lifetime scrobble count, recent play history, and weekly/monthly top artists.

## Hosting & Sync
- Served as static files by Nginx at `log.carlossinhache.lol` (`/var/www/csinhache.log`) — ~0 MB extra RAM on the VPS.
- `tracker/aw_export_stats.py` runs on a 1-minute `systemd --user` timer (`csinhache-log-export.timer`), strips all raw window titles, writes local `stats.json`, and atomically syncs it to `vps:/var/www/csinhache.log/stats.json`.
