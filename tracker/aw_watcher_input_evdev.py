#!/usr/bin/env python3
"""
aw_watcher_input_evdev.py — Wayland-native, privacy-safe ActivityWatch input watcher.

Reads Linux /dev/input/event* devices via python-evdev (works natively on KDE Plasma
Wayland, Hyprland, Sway, etc. — no X11/pynput required).

PRIVACY GUARANTEE:
  This script NEVER logs, stores, prints, or transmits which letter/character keys
  were pressed. It tracks ONLY numeric aggregates:
    - keystroke count, backspace count, spacebar count
    - left / right / middle / extra mouse click counts
    - Euclidean cursor travel distance (batched per EV_SYN frame)
    - vertical & horizontal scroll ticks (hi-res aware, zero double-counting)

Requires membership in the `input` group:
  sudo usermod -aG input $USER   (then log out & back in)
"""

from __future__ import annotations

import json
import logging
import math
import os
import selectors
import signal
import socket
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Set

import evdev
from evdev import ecodes

logging.basicConfig(
    level=os.getenv("AW_INPUT_LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [aw-watcher-input-evdev] %(levelname)s: %(message)s",
)
log = logging.getLogger("aw_watcher_input_evdev")

AW_HOST = os.getenv("AW_HOST", "127.0.0.1")
AW_PORT = int(os.getenv("AW_PORT", "5600"))
FLUSH_INTERVAL = float(os.getenv("AW_INPUT_FLUSH_SECONDS", "5.0"))
RESCAN_INTERVAL = float(os.getenv("AW_INPUT_RESCAN_SECONDS", "15.0"))
HOSTNAME = socket.gethostname()
BUCKET_ID = f"aw-watcher-input-evdev_{HOSTNAME}"
API_BASE = f"http://{AW_HOST}:{AW_PORT}/api/0"

# Keyboard key codes (standard evdev range, excluding mouse BTN_* >= 0x110)
KEY_MAX_KEYBOARD = 248
KEY_BACKSPACE = ecodes.KEY_BACKSPACE  # 14
KEY_SPACE = ecodes.KEY_SPACE          # 57

MOUSE_BUTTONS = {
    ecodes.BTN_LEFT: "left",
    ecodes.BTN_RIGHT: "right",
    ecodes.BTN_MIDDLE: "middle",
    ecodes.BTN_SIDE: "other",
    ecodes.BTN_EXTRA: "other",
    ecodes.BTN_FORWARD: "other",
    ecodes.BTN_BACK: "other",
    ecodes.BTN_TASK: "other",
}


# Dual-monitor desktop span (3840x1080) used to normalize relative mouse deltas into [0..1]
VIRTUAL_WIDTH = float(os.getenv("AW_VIRTUAL_WIDTH", "3840.0"))
VIRTUAL_HEIGHT = float(os.getenv("AW_VIRTUAL_HEIGHT", "1080.0"))
TRAIL_SAMPLE_PX = float(os.getenv("AW_TRAIL_SAMPLE_PX", "45.0"))
TRAIL_MAX_POINTS_PER_FLUSH = 28


class InputAccumulator:
    def __init__(self) -> None:
        # Persistent virtual cursor across flush windows (relative-only, privacy-safe)
        self.vx = 0.5
        self.vy = 0.5
        self._since_sample_px = 0.0
        self.reset()

    def reset(self) -> None:
        self.window_start = time.time()
        self.presses = 0
        self.backspaces = 0
        self.spaces = 0
        self.clicks_left = 0
        self.clicks_right = 0
        self.clicks_middle = 0
        self.clicks_other = 0
        self.delta_x = 0.0
        self.delta_y = 0.0
        self.distance_px = 0.0
        self.scroll_v = 0.0
        self.scroll_h = 0.0
        self.trail: list[list[float | int]] = []
        # Per-device pending REL_X / REL_Y within a single EV_SYN frame
        self._frame_dx: Dict[int, float] = {}
        self._frame_dy: Dict[int, float] = {}

    def _push_trail_point(self, is_click: int = 0) -> None:
        if len(self.trail) >= TRAIL_MAX_POINTS_PER_FLUSH:
            if not is_click:
                return
            # Preserve clicks by replacing the oldest non-click point if full
            for i, pt in enumerate(self.trail):
                if pt[2] == 0:
                    self.trail.pop(i)
                    break
            else:
                return
        self.trail.append([round(self.vx, 3), round(self.vy, 3), is_click])

    def on_key(self, code: int, value: int) -> None:
        # Only count initial key/button press (value == 1), ignore hold repeat (2) & release (0)
        if value != 1:
            return
        if code in MOUSE_BUTTONS:
            kind = MOUSE_BUTTONS[code]
            if kind == "left":
                self.clicks_left += 1
            elif kind == "right":
                self.clicks_right += 1
            elif kind == "middle":
                self.clicks_middle += 1
            else:
                self.clicks_other += 1
            self._push_trail_point(is_click=1)
        elif 1 <= code <= KEY_MAX_KEYBOARD:
            self.presses += 1
            if code == KEY_BACKSPACE:
                self.backspaces += 1
            elif code == KEY_SPACE:
                self.spaces += 1

    def on_rel(self, fd: int, code: int, value: int, has_hires_v: bool, has_hires_h: bool) -> None:
        if code == ecodes.REL_X:
            self._frame_dx[fd] = self._frame_dx.get(fd, 0.0) + value
            self.delta_x += abs(value)
        elif code == ecodes.REL_Y:
            self._frame_dy[fd] = self._frame_dy.get(fd, 0.0) + value
            self.delta_y += abs(value)
        elif code == ecodes.REL_WHEEL_HI_RES:
            self.scroll_v += abs(value) / 120.0
        elif code == ecodes.REL_WHEEL and not has_hires_v:
            self.scroll_v += abs(value)
        elif code == ecodes.REL_HWHEEL_HI_RES:
            self.scroll_h += abs(value) / 120.0
        elif code == ecodes.REL_HWHEEL and not has_hires_h:
            self.scroll_h += abs(value)

    def on_syn(self, fd: int) -> None:
        dx = self._frame_dx.pop(fd, 0.0)
        dy = self._frame_dy.pop(fd, 0.0)
        if dx or dy:
            step = math.hypot(dx, dy)
            self.distance_px += step
            # Update relative virtual position (clamped cleanly inside viewport margins)
            self.vx = min(0.96, max(0.04, self.vx + (dx / VIRTUAL_WIDTH)))
            self.vy = min(0.92, max(0.08, self.vy + (dy / VIRTUAL_HEIGHT)))
            self._since_sample_px += step
            if self._since_sample_px >= TRAIL_SAMPLE_PX:
                self._push_trail_point(is_click=0)
                self._since_sample_px = 0.0

    def has_activity(self) -> bool:
        return (
            self.presses > 0
            or self.clicks_left > 0
            or self.clicks_right > 0
            or self.clicks_middle > 0
            or self.clicks_other > 0
            or self.distance_px > 0.0
            or self.scroll_v > 0.0
            or self.scroll_h > 0.0
        )

    def to_event(self, now: float) -> dict:
        # Flush any trailing un-syn'd deltas
        for fd in list(set(self._frame_dx) | set(self._frame_dy)):
            self.on_syn(fd)
        clicks_total = self.clicks_left + self.clicks_right + self.clicks_middle + self.clicks_other
        ts = datetime.fromtimestamp(self.window_start, tz=timezone.utc).isoformat()
        duration = round(max(0.0, now - self.window_start), 3)
        return {
            "timestamp": ts,
            "duration": duration,
            "data": {
                "presses": self.presses,
                "backspaces": self.backspaces,
                "spaces": self.spaces,
                "clicks": clicks_total,
                "clicks_left": self.clicks_left,
                "clicks_right": self.clicks_right,
                "clicks_middle": self.clicks_middle,
                "clicks_other": self.clicks_other,
                "deltaX": round(self.delta_x, 1),
                "deltaY": round(self.delta_y, 1),
                "distance_px": round(self.distance_px, 1),
                "scroll_v": round(self.scroll_v, 2),
                "scroll_h": round(self.scroll_h, 2),
                "trail": self.trail,
            },
        }


def aw_request(method: str, path: str, payload: dict | list | None = None) -> int:
    url = f"{API_BASE}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=4.0) as resp:
        return resp.status


def ensure_bucket() -> bool:
    payload = {
        "client": "aw-watcher-input-evdev",
        "type": "os.hid.input",
        "hostname": HOSTNAME,
    }
    try:
        aw_request("POST", f"/buckets/{BUCKET_ID}", payload)
        log.info("ActivityWatch bucket ready: %s", BUCKET_ID)
        return True
    except urllib.error.HTTPError as e:
        if e.code in (200, 201, 304):
            log.info("ActivityWatch bucket already exists: %s", BUCKET_ID)
            return True
        log.warning("Bucket creation HTTP %s: %s", e.code, e.reason)
        return False
    except Exception as e:
        log.warning("ActivityWatch server not reachable yet (%s)", e)
        return False


def post_event(event: dict) -> bool:
    try:
        aw_request("POST", f"/buckets/{BUCKET_ID}/events", [event])
        return True
    except urllib.error.HTTPError as e:
        if e.code == 404:
            if ensure_bucket():
                try:
                    aw_request("POST", f"/buckets/{BUCKET_ID}/events", [event])
                    return True
                except Exception:
                    return False
        log.warning("Failed to post event (HTTP %s)", e.code)
        return False
    except Exception as e:
        log.debug("Post event failed: %s", e)
        return False


def is_interesting_device(dev: evdev.InputDevice) -> bool:
    caps = dev.capabilities(verbose=False)
    rel_codes = set(caps.get(ecodes.EV_REL, []))
    key_codes = set(caps.get(ecodes.EV_KEY, []))

    has_mouse = (
        ecodes.REL_X in rel_codes
        and ecodes.REL_Y in rel_codes
        and ecodes.BTN_LEFT in key_codes
    )
    has_keyboard = (
        ecodes.KEY_A in key_codes
        and ecodes.KEY_Z in key_codes
        and ecodes.KEY_SPACE in key_codes
    )
    return has_mouse or has_keyboard


def discover_devices(
    selector: selectors.DefaultSelector,
    open_paths: Dict[str, evdev.InputDevice],
    hires_flags: Dict[int, tuple[bool, bool]],
) -> tuple[int, bool]:
    """Attach any newly available keyboard/mouse evdev nodes. Returns (count_added, had_perm_error)."""
    added = 0
    perm_denied = False
    event_nodes = sorted(Path("/dev/input").glob("event*"))
    for node in event_nodes:
        path = str(node)
        if path in open_paths:
            continue
        try:
            dev = evdev.InputDevice(path)
        except PermissionError:
            perm_denied = True
            continue
        except OSError:
            continue

        if not is_interesting_device(dev):
            dev.close()
            continue

        caps = dev.capabilities(verbose=False)
        rel_codes = set(caps.get(ecodes.EV_REL, []))
        has_hires_v = ecodes.REL_WHEEL_HI_RES in rel_codes
        has_hires_h = ecodes.REL_HWHEEL_HI_RES in rel_codes

        open_paths[path] = dev
        hires_flags[dev.fd] = (has_hires_v, has_hires_h)
        selector.register(dev, selectors.EVENT_READ, data=path)
        log.info("Watching %s (%s)", path, dev.name)
        added += 1

    return added, perm_denied


def main() -> int:
    running = True

    def handle_stop(signum, _frame):
        nonlocal running
        log.info("Received signal %s, shutting down cleanly...", signum)
        running = False

    signal.signal(signal.SIGINT, handle_stop)
    signal.signal(signal.SIGTERM, handle_stop)

    bucket_ready = ensure_bucket()
    selector = selectors.DefaultSelector()
    open_paths: Dict[str, evdev.InputDevice] = {}
    hires_flags: Dict[int, tuple[bool, bool]] = {}
    acc = InputAccumulator()

    warned_perm = False
    last_scan = 0.0
    last_flush = time.time()

    try:
        while running:
            now = time.time()

            if now - last_scan >= RESCAN_INTERVAL:
                _, perm_denied = discover_devices(selector, open_paths, hires_flags)
                last_scan = now
                if not open_paths and perm_denied and not warned_perm:
                    log.error(
                        "Cannot open /dev/input/event* (Permission denied). "
                        "Run `sudo usermod -aG input %s` and log out/in for group changes to apply.",
                        os.getenv("USER", "carlossinhache"),
                    )
                    warned_perm = True
                elif open_paths:
                    warned_perm = False

            if not open_paths:
                time.sleep(2.0)
                continue

            events = selector.select(timeout=1.0)
            for key, _mask in events:
                dev: evdev.InputDevice = key.fileobj  # type: ignore[assignment]
                path: str = key.data
                has_hires_v, has_hires_h = hires_flags.get(dev.fd, (False, False))
                try:
                    for ev in dev.read():
                        if ev.type == ecodes.EV_KEY:
                            acc.on_key(ev.code, ev.value)
                        elif ev.type == ecodes.EV_REL:
                            acc.on_rel(dev.fd, ev.code, ev.value, has_hires_v, has_hires_h)
                        elif ev.type == ecodes.EV_SYN and ev.code == ecodes.SYN_REPORT:
                            acc.on_syn(dev.fd)
                except (OSError, IOError):
                    log.info("Device disconnected: %s", path)
                    try:
                        selector.unregister(dev)
                    except Exception:
                        pass
                    hires_flags.pop(dev.fd, None)
                    open_paths.pop(path, None)
                    try:
                        dev.close()
                    except Exception:
                        pass

            now = time.time()
            if now - last_flush >= FLUSH_INTERVAL:
                if acc.has_activity():
                    if not bucket_ready:
                        bucket_ready = ensure_bucket()
                    if bucket_ready:
                        event_payload = acc.to_event(now)
                        if post_event(event_payload):
                            acc.reset()
                        else:
                            # Keep accumulating briefly if server hiccups
                            if now - acc.window_start > 120:
                                acc.reset()
                else:
                    acc.window_start = now
                last_flush = now
    finally:
        if acc.has_activity() and bucket_ready:
            post_event(acc.to_event(time.time()))
        for dev in list(open_paths.values()):
            try:
                selector.unregister(dev)
            except Exception:
                pass
            try:
                dev.close()
            except Exception:
                pass
        selector.close()

    return 0


if __name__ == "__main__":
    sys.exit(main())
