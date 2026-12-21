#!/usr/bin/env python3
"""
sync_obsidian_blog.py — Opt-in Obsidian Daily Notes -> csinhache.log `posts.json` publisher.

Scans `/home/carlossinhache/Documents/VeryPoggersVault/Daily Notes/*.md` and publishes
ONLY notes explicitly opted-in via:
  - YAML frontmatter: `publish: true` (or `public: true`, or `tags` containing `public`)
  - Inline Obsidian tag: `#public`

Everything else stays strictly private on local disk.

Title resolution order:
  1. `title:` in YAML frontmatter
  2. First `# Heading` in the note (removed from body to avoid duplication)
  3. Formatted date (e.g. `Dec 21, 2026`)
"""

from __future__ import annotations

import html
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

NOTES_DIR = Path(
    os.getenv(
        "OBSIDIAN_DAILY_NOTES_DIR",
        "/home/carlossinhache/Documents/VeryPoggersVault/Daily Notes",
    )
)
OUT_PATH = Path(
    os.getenv(
        "CSINHACHE_LOG_POSTS_PATH",
        "/home/carlossinhache/Projects/csinhache.log/posts.json",
    )
)
VPS_POSTS_TARGET = os.getenv(
    "VPS_POSTS_TARGET",
    "vps:/var/www/csinhache.log/posts.json",
)

TAG_PUBLIC_RE = re.compile(r"(?:^|(?<=\s))#public\b", re.IGNORECASE)


def parse_frontmatter(text: str) -> Tuple[Dict[str, str], List[str], str]:
    """Extract simple YAML frontmatter key/values and tags list, returning (fm, tags, body)."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, [], text

    end_idx = None
    for i in range(1, min(len(lines), 80)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        return {}, [], text

    fm: Dict[str, str] = {}
    tags: List[str] = []
    in_tags = False
    for raw in lines[1:end_idx]:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if in_tags and stripped.startswith("- "):
            tags.append(stripped[2:].strip().strip("\"'").lstrip("#").lower())
            continue
        in_tags = False
        if ":" in raw:
            key, val = raw.split(":", 1)
            k = key.strip().lower()
            v = val.strip().strip("\"'")
            if k == "tags":
                if v.startswith("[") and v.endswith("]"):
                    for item in v[1:-1].split(","):
                        t = item.strip().strip("\"'").lstrip("#").lower()
                        if t:
                            tags.append(t)
                elif v:
                    for item in re.split(r"[,\s]+", v):
                        t = item.strip().strip("\"'").lstrip("#").lower()
                        if t:
                            tags.append(t)
                else:
                    in_tags = True
            else:
                fm[k] = v

    body = "\n".join(lines[end_idx + 1 :]).lstrip("\n")
    return fm, tags, body


def is_opted_in(fm: Dict[str, str], tags: List[str], body: str) -> bool:
    for key in ("publish", "public"):
        if key in fm:
            val = fm[key].strip().lower()
            if val in ("false", "no", "0"):
                return False
            if val in ("true", "yes", "1"):
                return True
    if "public" in tags:
        return True
    if TAG_PUBLIC_RE.search(body):
        return True
    return False


def parse_note_date(path: Path, fm: Dict[str, str]) -> datetime:
    candidates = []
    if fm.get("date"):
        candidates.append(fm["date"].strip())
    candidates.append(path.stem.strip())

    formats = (
        "%Y-%m-%d",
        "%b %d, %y",
        "%B %d, %y",
        "%b %d, %Y",
        "%B %d, %Y",
        "%Y/%m/%d",
    )
    for raw in candidates:
        for fmt in formats:
            try:
                return datetime.strptime(raw, fmt)
            except ValueError:
                continue

    return datetime.fromtimestamp(path.stat().st_mtime)


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "post"


def render_inline(text: str) -> str:
    """Escape HTML and apply safe inline Markdown (code, links, wikilinks, bold, italic)."""
    # Protect inline code spans first
    code_tokens: List[str] = []

    def stash_code(m: re.Match) -> str:
        idx = len(code_tokens)
        code_tokens.append(f"<code>{html.escape(m.group(1))}</code>")
        return f"\x00CODE{idx}\x00"

    s = re.sub(r"`([^`]+)`", stash_code, text)

    # Convert Obsidian [[Target|Alias]] / [[Target]] wikilinks to plain readable text
    s = re.sub(r"\[\[([^|\]]+)\|([^\]]+)\]\]", r"\2", s)
    s = re.sub(r"\[\[([^\]]+)\]\]", r"\1", s)

    # Escape HTML before formatting
    s = html.escape(s)

    # Markdown links [label](https://...)
    def link_repl(m: re.Match) -> str:
        label, url = m.group(1), m.group(2)
        if re.match(r"^https?://", url):
            return f'<a href="{url}" target="_blank" rel="noopener noreferrer">{label}</a>'
        return label

    s = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", link_repl, s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<em>\1</em>", s)

    for idx, token in enumerate(code_tokens):
        s = s.replace(f"\x00CODE{idx}\x00", token)
    return s


def markdown_to_html(md: str) -> str:
    """Convert clean Markdown subset into safe semantic HTML."""
    lines = md.splitlines()
    out: List[str] = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            i += 1
            continue

        # Fenced code block
        if stripped.startswith("```"):
            code_lines: List[str] = []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            i += 1  # skip closing ```
            out.append(f"<pre><code>{html.escape(chr(10).join(code_lines))}</code></pre>")
            continue

        # Headings
        hm = re.match(r"^(#{1,4})\s+(.+)$", stripped)
        if hm:
            lvl = min(4, max(2, len(hm.group(1)) + 1))
            out.append(f"<h{lvl}>{render_inline(hm.group(2).strip())}</h{lvl}>")
            i += 1
            continue

        # Blockquote
        if stripped.startswith(">"):
            bq_lines: List[str] = []
            while i < n and lines[i].strip().startswith(">"):
                bq_lines.append(lines[i].strip().lstrip(">").strip())
                i += 1
            out.append(f"<blockquote><p>{'<br />'.join(render_inline(x) for x in bq_lines)}</p></blockquote>")
            continue

        # Unordered list
        if re.match(r"^[-*+]\s+", stripped):
            items: List[str] = []
            while i < n and re.match(r"^[-*+]\s+", lines[i].strip()):
                item_text = re.sub(r"^[-*+]\s+", "", lines[i].strip())
                items.append(f"<li>{render_inline(item_text)}</li>")
                i += 1
            out.append(f"<ul>{''.join(items)}</ul>")
            continue

        # Ordered list
        if re.match(r"^\d+\.\s+", stripped):
            items = []
            while i < n and re.match(r"^\d+\.\s+", lines[i].strip()):
                item_text = re.sub(r"^\d+\.\s+", "", lines[i].strip())
                items.append(f"<li>{render_inline(item_text)}</li>")
                i += 1
            out.append(f"<ol>{''.join(items)}</ol>")
            continue

        # Paragraph (collect consecutive plain lines)
        para_lines: List[str] = []
        while i < n:
            cur = lines[i].strip()
            if (
                not cur
                or cur.startswith("```")
                or cur.startswith(">")
                or re.match(r"^#{1,4}\s+", cur)
                or re.match(r"^[-*+]\s+", cur)
                or re.match(r"^\d+\.\s+", cur)
            ):
                break
            para_lines.append(cur)
            i += 1
        out.append(f"<p>{'<br />'.join(render_inline(x) for x in para_lines)}</p>")

    return "\n".join(out)


def extract_title_and_clean_body(body: str, fm: Dict[str, str], date_label: str) -> Tuple[str, str]:
    # Strip standalone `#public` tag cleanly from body
    cleaned = TAG_PUBLIC_RE.sub("", body)
    lines = cleaned.splitlines()

    title = fm.get("title", "").strip()
    if not title:
        for idx, ln in enumerate(lines):
            s = ln.strip()
            if not s:
                continue
            m = re.match(r"^#\s+(.+)$", s)
            if m:
                title = m.group(1).strip()
                lines.pop(idx)
            break

    if not title:
        title = date_label

    clean_body = "\n".join(lines).strip()
    return title, clean_body


ES_MONTHS = (
    "", "ene", "feb", "mar", "abr", "may", "jun",
    "jul", "ago", "sep", "oct", "nov", "dic",
)


def format_es_date(dt: datetime) -> str:
    return f"{dt.day} {ES_MONTHS[dt.month]} {dt.year}"


def collect_posts() -> List[dict]:
    if not NOTES_DIR.exists():
        print(f"[sync_obsidian_blog] Notes dir not found: {NOTES_DIR}", file=sys.stderr)
        return []

    posts: List[Tuple[datetime, dict]] = []
    for md_file in sorted(NOTES_DIR.glob("*.md")):
        try:
            raw = md_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not raw.strip():
            continue

        fm, tags, body = parse_frontmatter(raw)
        if not is_opted_in(fm, tags, body):
            continue

        dt = parse_note_date(md_file, fm)
        date_label = format_es_date(dt)
        title, clean_body = extract_title_and_clean_body(body, fm, date_label)
        if not clean_body and title == date_label:
            continue

        posts.append(
            (
                dt,
                {
                    "slug": f"{dt.strftime('%Y-%m-%d')}-{slugify(title)}",
                    "date": date_label,
                    "iso_date": dt.strftime("%Y-%m-%d"),
                    "title": title,
                    "html": markdown_to_html(clean_body),
                },
            )
        )

    posts.sort(key=lambda pair: pair[0], reverse=True)
    return [p for _, p in posts]


def main() -> int:
    posts = collect_posts()
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": "obsidian-daily-notes",
        "filter": "opt-in (publish: true or #public)",
        "count": len(posts),
        "posts": posts,
    }

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = OUT_PATH.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp_path, OUT_PATH)

    synced = False
    if VPS_POSTS_TARGET:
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
                    VPS_POSTS_TARGET,
                ],
                capture_output=True,
                text=True,
                timeout=12,
            )
            if res.returncode == 0:
                synced = True
            else:
                print(f"[sync_obsidian_blog] VPS sync skipped ({res.stderr.strip()})", file=sys.stderr)
        except Exception as e:
            print(f"[sync_obsidian_blog] VPS sync error: {e}", file=sys.stderr)

    print(f"[sync_obsidian_blog] Wrote {OUT_PATH} (posts={len(posts)}, vps_sync={synced})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
