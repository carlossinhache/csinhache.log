#!/usr/bin/env python3
"""
sync_obsidian_blog.py — Opt-in Obsidian Daily Notes -> csinhache.log `posts.json` + `blog/media/` publisher.

Scans `/home/carlossinhache/Documents/VeryPoggersVault/Daily Notes/*.md` and publishes
ONLY notes explicitly opted-in via:
  - YAML frontmatter: `publish: true` (or `public: true`, or `tags` containing `public`)
  - Inline Obsidian tag: `#public`

Everything else (private notes and unreferenced vault images) stays strictly private on local disk.

Features:
  - Full CommonMark + GFM Markdown via `markdown-it-py` (headings, HR, lists, tables,
    strikethrough, fenced code blocks, blockquotes, line breaks matching Obsidian).
  - Obsidian extras:
      * Image embeds: `![[img.png]]`, `![[img.png|147]]`, `![[img.png|300x200]]`,
        `![[img.png|alt|300]]`, and standard `![alt](path)` / `![alt|300](path)`.
      * Live privacy-safe media sync: only images referenced in opted-in public notes are
        copied to `blog/media/` and rsynced (`--delete`) to the VPS.
      * Callouts: `> [!note] Title`, `> [!tip]`, `> [!warning]`, foldable `> [!info]-` / `+`.
      * Task lists: `- [ ]` / `- [x]`.
      * Highlights: `==text==` -> `<mark>text</mark>`.
      * Comments: `%%...%%` stripped like Obsidian Reading View.
      * Wikilinks: `[[Note|Alias]]` / `[[Note]]` (links to `#slug` if target is also published).
      * Auto-linked bare `https://...` URLs.

Title resolution order:
  1. `title:` in YAML frontmatter
  2. First `# Heading` in the note (removed from body to avoid duplication)
  3. Formatted date in Spanish (e.g. `21 dic 2026`)
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import unquote

try:
    from markdown_it import MarkdownIt
except ImportError:
    MarkdownIt = None  # type: ignore

NOTES_DIR = Path(
    os.getenv(
        "OBSIDIAN_DAILY_NOTES_DIR",
        "/home/carlossinhache/Documents/VeryPoggersVault/Daily Notes",
    )
)
VAULT_DIR = Path(
    os.getenv(
        "OBSIDIAN_VAULT_DIR",
        str(NOTES_DIR.parent),
    )
)
OUT_PATH = Path(
    os.getenv(
        "CSINHACHE_LOG_POSTS_PATH",
        "/home/carlossinhache/Projects/csinhache.log/posts.json",
    )
)
BLOG_DIR = Path(
    os.getenv(
        "CSINHACHE_LOG_BLOG_DIR",
        "/home/carlossinhache/Projects/csinhache.log/blog",
    )
)
MEDIA_DIR = Path(
    os.getenv(
        "CSINHACHE_LOG_MEDIA_DIR",
        str(BLOG_DIR / "media"),
    )
)
SITE_ORIGIN = os.getenv(
    "CSINHACHE_SITE_ORIGIN",
    "https://log.carlossinhache.lol",
).rstrip("/")
VPS_POSTS_TARGET = os.getenv(
    "VPS_POSTS_TARGET",
    "vps:/var/www/csinhache.log/posts.json",
)
VPS_BLOG_TARGET = os.getenv(
    "VPS_BLOG_TARGET",
    "vps:/var/www/csinhache.log/blog/",
)
VPS_MEDIA_TARGET = os.getenv(
    "VPS_MEDIA_TARGET",
    "vps:/var/www/csinhache.log/blog/media/",
)
GENERATED_MARKER = ".csinhache-generated"

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".avif", ".bmp"}
SKIP_VAULT_DIRS = {".obsidian", ".trash", ".git"}

TAG_PUBLIC_RE = re.compile(r"(?:^|(?<=\s))#public\b", re.IGNORECASE)
DIM_RE = re.compile(r"^(\d+)(?:x(\d+))?$", re.IGNORECASE)

CALLOUT_LABELS = {
    "note": "Nota",
    "abstract": "Resumen",
    "summary": "Resumen",
    "tldr": "TL;DR",
    "info": "Info",
    "todo": "Pendiente",
    "tip": "Tip",
    "hint": "Pista",
    "important": "Importante",
    "success": "Hecho",
    "check": "Hecho",
    "done": "Hecho",
    "question": "Pregunta",
    "help": "Ayuda",
    "faq": "FAQ",
    "warning": "Aviso",
    "caution": "Precaución",
    "attention": "Atención",
    "failure": "Fallo",
    "fail": "Fallo",
    "missing": "Faltante",
    "danger": "Peligro",
    "error": "Error",
    "bug": "Bug",
    "example": "Ejemplo",
    "quote": "Cita",
    "cite": "Cita",
}

CALLOUT_KIND_MAP = {
    "note": "note",
    "info": "note",
    "todo": "note",
    "abstract": "info",
    "summary": "info",
    "tldr": "info",
    "tip": "tip",
    "hint": "tip",
    "important": "tip",
    "success": "success",
    "check": "success",
    "done": "success",
    "question": "warning",
    "help": "warning",
    "faq": "warning",
    "warning": "warning",
    "caution": "warning",
    "attention": "warning",
    "failure": "danger",
    "fail": "danger",
    "missing": "danger",
    "danger": "danger",
    "error": "danger",
    "bug": "danger",
    "example": "example",
    "quote": "quote",
    "cite": "quote",
}


def slugify(text: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")
    return slug or "post"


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


class VaultMediaResolver:
    """Resolves Obsidian vault images (shortest-path or relative) and stages ONLY public-note media."""

    def __init__(self, vault_dir: Path, media_dir: Path) -> None:
        self.vault_dir = vault_dir.resolve()
        self.media_dir = media_dir
        self._indexed = False
        self._by_rel_lower: Dict[str, Path] = {}
        self._by_name_exact: Dict[str, Path] = {}
        self._by_name_lower: Dict[str, Path] = {}
        self.staged: Dict[str, Path] = {}  # dest filename -> source vault Path

    def _build_index(self) -> None:
        if self._indexed:
            return
        self._indexed = True
        if not self.vault_dir.exists():
            return
        for root, dirs, files in os.walk(self.vault_dir):
            dirs[:] = [d for d in dirs if d not in SKIP_VAULT_DIRS and not d.startswith(".")]
            for fn in files:
                p = Path(root) / fn
                if p.suffix.lower() not in IMAGE_EXTS:
                    continue
                try:
                    rel = p.relative_to(self.vault_dir).as_posix()
                except ValueError:
                    continue
                self._by_rel_lower.setdefault(rel.lower(), p)
                self._by_name_exact.setdefault(fn, p)
                self._by_name_lower.setdefault(fn.lower(), p)

    def _is_safe_vault_image(self, candidate: Path) -> bool:
        try:
            resolved = candidate.resolve()
        except OSError:
            return False
        if not resolved.is_relative_to(self.vault_dir):
            return False
        return resolved.is_file() and resolved.suffix.lower() in IMAGE_EXTS

    def resolve(self, raw_target: str, note_dir: Path) -> Optional[Path]:
        target = unquote(raw_target.strip())
        # Strip optional Obsidian heading/block fragment
        if "#" in target:
            target = target.split("#", 1)[0].strip()
        if not target:
            return None

        cleaned = target.lstrip("/")
        if cleaned.startswith("./"):
            cleaned = cleaned[2:]

        # 1. Relative to note folder
        cand = note_dir / cleaned
        if self._is_safe_vault_image(cand):
            return cand.resolve()

        # 2. Relative to vault root
        cand = self.vault_dir / cleaned
        if self._is_safe_vault_image(cand):
            return cand.resolve()

        # 3. Vault-wide lookup (Obsidian shortest-path resolution)
        self._build_index()
        low = cleaned.lower()
        if low in self._by_rel_lower:
            return self._by_rel_lower[low]

        # Suffix match for partial subpaths like `imgs/foo.png`
        for rel_l, path in self._by_rel_lower.items():
            if rel_l.endswith("/" + low):
                return path

        base = Path(cleaned).name
        if base in self._by_name_exact:
            return self._by_name_exact[base]
        if base.lower() in self._by_name_lower:
            return self._by_name_lower[base.lower()]

        return None

    def stage(self, src_path: Path) -> str:
        """Register image for publishing and return its public URL relative to /blog/."""
        data = src_path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()[:10]
        ext = src_path.suffix.lower()
        safe_stem = slugify(src_path.stem)[:60]
        filename = f"{digest}-{safe_stem}{ext}"
        self.staged[filename] = src_path
        return f"./media/{filename}"

    def write_and_prune_local(self) -> int:
        """Copy staged public images into local blog/media/ and remove any unreferenced files."""
        self.media_dir.mkdir(parents=True, exist_ok=True)
        copied = 0
        for filename, src in self.staged.items():
            dest = self.media_dir / filename
            if not dest.exists() or dest.stat().st_size != src.stat().st_size:
                tmp = dest.with_name(dest.name + ".tmp")
                shutil.copy2(src, tmp)
                os.replace(tmp, dest)
                copied += 1

        # Remove stale/unpublished images so private or removed media never lingers
        for existing in list(self.media_dir.iterdir()):
            if existing.is_file() and existing.name not in self.staged:
                try:
                    existing.unlink()
                except OSError:
                    pass
        return copied


def build_img_html(src: str, alt: str, width: Optional[int] = None, height: Optional[int] = None) -> str:
    styles: List[str] = []
    if width:
        styles.append(f"width:{width}px")
    if height:
        styles.append(f"height:{height}px")
    style_attr = f' style="{";".join(styles)}"' if styles else ""
    safe_src = html.escape(src, quote=True)
    safe_alt = html.escape(alt, quote=True)
    return f'<img class="md-img" src="{safe_src}" alt="{safe_alt}"{style_attr} loading="lazy" decoding="async" />'


def parse_obsidian_embed_params(raw: str) -> Tuple[str, str, Optional[int], Optional[int]]:
    """Parse `target|alt|147` or `target|147x200` or `target|147` or `target`."""
    parts = [p.strip() for p in raw.split("|")]
    target = parts[0]
    alt = Path(unquote(target)).stem
    width: Optional[int] = None
    height: Optional[int] = None

    rest = parts[1:]
    if rest:
        dim = DIM_RE.match(rest[-1])
        if dim:
            width = int(dim.group(1))
            if dim.group(2):
                height = int(dim.group(2))
            rest = rest[:-1]
    if rest:
        alt = " | ".join(rest)

    return target, alt, width, height


def transform_outside_code(md: str, fn) -> str:
    """Apply `fn(segment)` only to Markdown outside fenced code blocks and inline code spans."""
    # Match fenced blocks (``` or ~~~) at start of line, or inline code spans (`...`)
    code_re = re.compile(
        r"(^```[^\n]*\n[\s\S]*?^```[ \t]*$|^~~~[^\n]*\n[\s\S]*?^~~~[ \t]*$|`+[^`\n]+?`+)",
        re.MULTILINE,
    )
    out: List[str] = []
    pos = 0
    for m in code_re.finditer(md):
        if m.start() > pos:
            out.append(fn(md[pos : m.start()]))
        out.append(m.group(0))
        pos = m.end()
    if pos < len(md):
        out.append(fn(md[pos:]))
    return "".join(out)


def transform_html_outside_code(rendered_html: str, fn) -> str:
    """Apply `fn` only to HTML text outside `<pre>...</pre>`, `<code>...</code>`, and `<a ...>...</a>`."""
    skip_re = re.compile(r"(<pre\b[^>]*>[\s\S]*?</pre>|<code\b[^>]*>[\s\S]*?</code>|<a\b[^>]*>[\s\S]*?</a>)", re.IGNORECASE)
    out: List[str] = []
    pos = 0
    for m in skip_re.finditer(rendered_html):
        if m.start() > pos:
            out.append(fn(rendered_html[pos : m.start()]))
        out.append(m.group(0))
        pos = m.end()
    if pos < len(rendered_html):
        out.append(fn(rendered_html[pos:]))
    return "".join(out)


def apply_highlights_and_autolinks(html_chunk: str) -> str:
    """Transform `==highlight==` and bare `https://...` URLs in HTML text nodes only."""
    # Split by HTML tags so attributes/tag names are never touched
    parts = re.split(r"(<[^>]+>)", html_chunk)
    url_re = re.compile(r"(?<![\"'=\w])(https?://[^\s<>\"']+)")
    for idx in range(0, len(parts), 2):
        txt = parts[idx]
        if not txt:
            continue

        def repl_url(m: re.Match) -> str:
            raw_url = m.group(1)
            trailing = ""
            while raw_url and raw_url[-1] in ".,;:!?)]}":
                trailing = raw_url[-1] + trailing
                raw_url = raw_url[:-1]
            if not raw_url:
                return m.group(0)
            return f'<a href="{raw_url}" target="_blank" rel="noopener noreferrer">{raw_url}</a>{trailing}'

        txt = url_re.sub(repl_url, txt)
        parts[idx] = txt

    joined = "".join(parts)
    # Obsidian highlights ==...== (can wrap inline tags like <strong>)
    joined = re.sub(r"==([^\n=](?:[^\n]*?[^\n=])?)==", r"<mark>\1</mark>", joined)
    return joined


def postprocess_callouts(rendered_html: str) -> str:
    """Convert Obsidian callouts (`> [!type] Title`) rendered as blockquotes into styled callout boxes."""
    bq_re = re.compile(r"<blockquote>\s*([\s\S]*?)\s*</blockquote>", re.IGNORECASE)
    head_re = re.compile(
        r"^<p>\[!([a-zA-Z0-9_-]+)\]([+-])?(?:[ \t]+([\s\S]*?))?(?:<br\s*/?>\s*|\s*</p>)",
        re.IGNORECASE,
    )

    def repl_bq(m: re.Match) -> str:
        inner = m.group(1).strip()
        hm = head_re.match(inner)
        if not hm:
            return m.group(0)

        raw_type = hm.group(1).lower()
        fold = hm.group(2)  # '+' or '-' or None
        custom_title = (hm.group(3) or "").strip()
        title = custom_title or CALLOUT_LABELS.get(raw_type, raw_type.capitalize())
        kind = CALLOUT_KIND_MAP.get(raw_type, "note")

        matched_str = hm.group(0)
        rest = inner[len(matched_str) :].strip()
        if matched_str.endswith("</p>"):
            body_html = rest
        else:
            # We consumed `<p>[!type] Title<br />`, so reopen `<p>` for the remaining paragraph
            body_html = f"<p>{rest}" if rest else ""

        body_block = f'<div class="callout-body">{body_html}</div>' if body_html else ""
        if fold in ("+", "-"):
            open_attr = " open" if fold == "+" else ""
            return (
                f'<details class="callout callout-{kind}"{open_attr}>'
                f'<summary class="callout-title">{title}</summary>'
                f"{body_block}"
                f"</details>"
            )

        return (
            f'<div class="callout callout-{kind}">'
            f'<div class="callout-title">{title}</div>'
            f"{body_block}"
            f"</div>"
        )

    return bq_re.sub(repl_bq, rendered_html)


def postprocess_task_lists(rendered_html: str) -> str:
    """Turn `[ ] ` / `[x] ` list items into styled read-only Obsidian checkboxes."""
    task_li_re = re.compile(r"<li>(\s*(?:<p>)?)\[([ xX])\]\s+", re.IGNORECASE)

    def repl_li(m: re.Match) -> str:
        lead = m.group(1)
        checked = m.group(2).lower() == "x"
        cls = "task-item is-done" if checked else "task-item"
        chk = " checked" if checked else ""
        return f'<li class="{cls}">{lead}<input class="task-checkbox" type="checkbox" disabled{chk} /> '

    out = task_li_re.sub(repl_li, rendered_html)
    # Mark parent <ul> containing task items so bullets can be hidden cleanly
    out = re.sub(r"<ul>(\s*<li class=\"task-item)", r'<ul class="task-list">\1', out)
    return out


def postprocess_external_links(rendered_html: str) -> str:
    """Ensure http(s) links open safely in a new tab."""
    return re.sub(
        r'<a href="(https?://[^"]+)"(?![^>]*target=)>',
        r'<a href="\1" target="_blank" rel="noopener noreferrer">',
        rendered_html,
    )


def postprocess_tables(rendered_html: str) -> str:
    return re.sub(
        r"(<table>[\s\S]*?</table>)",
        r'<div class="table-wrap">\1</div>',
        rendered_html,
    )


def build_markdown_engine():
    if MarkdownIt is None:
        return None
    return MarkdownIt("commonmark", {"breaks": True, "html": False}).enable(["table", "strikethrough"])


MD_ENGINE = build_markdown_engine()


def markdown_to_html(
    md: str,
    note_dir: Path,
    media: VaultMediaResolver,
    published_slug_map: Dict[str, str],
) -> str:
    """Convert Obsidian-flavored Markdown into safe, Reading-View-faithful HTML."""
    tokens: List[str] = []

    def stash(raw_html: str) -> str:
        idx = len(tokens)
        tokens.append(raw_html)
        return f"OBSTOKENX{idx}XEND"

    def preprocess_segment(seg: str) -> str:
        # 1. Strip Obsidian comments %%...%%
        seg = re.sub(r"%%[\s\S]*?%%", "", seg)

        # 2. Obsidian embeds ![[...]]
        def repl_obsidian_embed(m: re.Match) -> str:
            target, alt, w, h = parse_obsidian_embed_params(m.group(1))
            if re.match(r"^https?://", target, re.IGNORECASE):
                return stash(build_img_html(target, alt, w, h))
            resolved = media.resolve(target, note_dir)
            if resolved is not None:
                url = media.stage(resolved)
                return stash(build_img_html(url, alt, w, h))
            # If it looks like an image but wasn't found, avoid leaking raw path syntax
            if Path(target).suffix.lower() in IMAGE_EXTS:
                return stash(f'<span class="missing-media">[imagen no encontrada: {html.escape(Path(target).name)}]</span>')
            return ""

        seg = re.sub(r"!\[\[([^\]]+)\]\]", repl_obsidian_embed, seg)

        # 3. Standard Markdown images ![alt](target) / ![alt|147](target)
        def repl_md_image(m: re.Match) -> str:
            raw_alt = m.group(1)
            raw_target = m.group(2).strip()
            # Handle optional `<path with spaces>` or `"title"`
            if raw_target.startswith("<") and ">" in raw_target:
                raw_target = raw_target[1 : raw_target.index(">")]
            else:
                raw_target = raw_target.split()[0] if raw_target else ""

            alt = raw_alt
            w: Optional[int] = None
            h: Optional[int] = None
            if "|" in raw_alt:
                parts = [p.strip() for p in raw_alt.split("|")]
                dim = DIM_RE.match(parts[-1])
                if dim:
                    w = int(dim.group(1))
                    if dim.group(2):
                        h = int(dim.group(2))
                    alt = " | ".join(parts[:-1]) or Path(unquote(raw_target)).stem
            elif DIM_RE.match(raw_alt.strip()):
                dim = DIM_RE.match(raw_alt.strip())
                if dim:
                    w = int(dim.group(1))
                    if dim.group(2):
                        h = int(dim.group(2))
                    alt = Path(unquote(raw_target)).stem

            if re.match(r"^https?://", raw_target, re.IGNORECASE):
                return stash(build_img_html(raw_target, alt, w, h))

            resolved = media.resolve(raw_target, note_dir)
            if resolved is not None:
                url = media.stage(resolved)
                return stash(build_img_html(url, alt, w, h))
            return stash(f'<span class="missing-media">[imagen no encontrada: {html.escape(Path(unquote(raw_target)).name)}]</span>')

        seg = re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", repl_md_image, seg)

        # 4. Obsidian wikilinks [[Target|Alias]] / [[Target]]
        def repl_wikilink(m: re.Match) -> str:
            inner = m.group(1).strip()
            if "|" in inner:
                target, alias = inner.split("|", 1)
            else:
                target, alias = inner, inner
            base_target = target.split("#", 1)[0].strip()
            label = alias.strip() or base_target
            slug = published_slug_map.get(base_target.lower())
            if slug:
                return stash(f'<a class="wikilink-internal" href="../{html.escape(slug, quote=True)}/">{html.escape(label)}</a>')
            return stash(f'<span class="wikilink">{html.escape(label)}</span>')

        seg = re.sub(r"\[\[([^\]]+)\]\]", repl_wikilink, seg)
        return seg

    preprocessed = transform_outside_code(md, preprocess_segment)

    if MD_ENGINE is not None:
        rendered = MD_ENGINE.render(preprocessed)
    else:
        # Minimal safe fallback if markdown-it-py is unavailable
        rendered = "<p>" + html.escape(preprocessed).replace("\n\n", "</p><p>").replace("\n", "<br />") + "</p>"

    rendered = postprocess_callouts(rendered)
    rendered = postprocess_task_lists(rendered)
    rendered = postprocess_external_links(rendered)
    rendered = postprocess_tables(rendered)
    rendered = transform_html_outside_code(rendered, apply_highlights_and_autolinks)

    for idx, raw_html in enumerate(tokens):
        rendered = rendered.replace(f"OBSTOKENX{idx}XEND", raw_html)

    return rendered.strip()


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


def extract_excerpt(rendered_html: str, max_len: int = 165) -> str:
    """Create a clean plain-text OpenGraph / meta description excerpt from rendered HTML."""
    # Remove code blocks and tags
    text = re.sub(r"<pre\b[^>]*>[\s\S]*?</pre>", " ", rendered_html, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= max_len:
        return text
    cut = text[: max_len - 1].rsplit(" ", 1)[0].rstrip(".,;: ")
    return (cut or text[: max_len - 1]) + "…"


def extract_first_og_image(rendered_html: str) -> str:
    """Return absolute URL of the first image in the post, or fallback site OG card."""
    m = re.search(r'<img\b[^>]*\bsrc="([^"]+)"', rendered_html, re.IGNORECASE)
    if m:
        src = html.unescape(m.group(1)).strip()
        if re.match(r"^https?://", src, re.IGNORECASE):
            return src
        if src.startswith("./media/"):
            return f"{SITE_ORIGIN}/blog/{src[2:]}"
        if src.startswith("../media/"):
            return f"{SITE_ORIGIN}/blog/{src[3:]}"
    return f"{SITE_ORIGIN}/assets/og-card.png"


def render_static_post_page(
    post: dict,
    older_post: Optional[dict],
    newer_post: Optional[dict],
) -> str:
    """Render a standalone clean-URL HTML page at blog/<slug>/index.html with full OpenGraph & post nav."""
    slug = post["slug"]
    title = post["title"]
    date_label = post["date"]
    iso_date = post["iso_date"]
    excerpt = post.get("excerpt") or f"{title} — csinhache.log"
    canonical = f"{SITE_ORIGIN}/blog/{slug}/"
    og_image = post.get("og_image") or f"{SITE_ORIGIN}/assets/og-card.png"
    is_default_og = og_image.endswith("/assets/og-card.png")

    # Adjust relative media paths from ./media/ (blog root) -> ../media/ (blog/<slug>/)
    body_html = post["html"].replace('src="./media/', 'src="../media/')

    nav_parts: List[str] = []
    if older_post:
        nav_parts.append(
            f'<a class="post-nav-link prev" href="../{html.escape(older_post["slug"], quote=True)}/">'
            f'<span class="post-nav-dir">← Anterior</span>'
            f'<span class="post-nav-title">{html.escape(older_post["title"])}</span>'
            f"</a>"
        )
    if newer_post:
        nav_parts.append(
            f'<a class="post-nav-link next" href="../{html.escape(newer_post["slug"], quote=True)}/">'
            f'<span class="post-nav-dir">Siguiente →</span>'
            f'<span class="post-nav-title">{html.escape(newer_post["title"])}</span>'
            f"</a>"
        )
    nav_html = (
        f'\n        <nav class="post-nav" aria-label="Navegación entre publicaciones">\n'
        f"          {''.join(nav_parts)}\n"
        f"        </nav>"
        if nav_parts
        else ""
    )

    og_dim_meta = (
        '\n  <meta property="og:image:width" content="1200" />'
        '\n  <meta property="og:image:height" content="630" />'
        if is_default_og
        else ""
    )

    e_title = html.escape(title, quote=True)
    e_desc = html.escape(excerpt, quote=True)
    e_url = html.escape(canonical, quote=True)
    e_img = html.escape(og_image, quote=True)
    e_date = html.escape(date_label, quote=True)
    e_iso = html.escape(iso_date, quote=True)

    return f"""<!DOCTYPE html>
<html lang="es">

<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{e_title} — csinhache.log</title>
  <meta name="description" content="{e_desc}" />
  <link rel="canonical" href="{e_url}" />
  <meta property="og:site_name" content="csinhache.log" />
  <meta property="og:type" content="article" />
  <meta property="og:title" content="{e_title}" />
  <meta property="og:description" content="{e_desc}" />
  <meta property="og:url" content="{e_url}" />
  <meta property="og:image" content="{e_img}" />{og_dim_meta}
  <meta property="og:locale" content="es_MX" />
  <meta property="article:published_time" content="{e_iso}" />
  <meta name="twitter:card" content="summary_large_image" />
  <meta name="twitter:title" content="{e_title}" />
  <meta name="twitter:description" content="{e_desc}" />
  <meta name="twitter:image" content="{e_img}" />
  <link rel="icon" type="image/png" href="../../assets/favicon.png" />
  <script>
    (function () {{
      try {{
        var saved = localStorage.getItem("csinhache_theme");
        var prefersDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
        document.documentElement.setAttribute("data-theme", saved || (prefersDark ? "dark" : "light"));
      }} catch (e) {{ }}
    }})();
  </script>
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link
    href="https://fonts.googleapis.com/css2?family=Bricolage+Grotesque:opsz,wght@12..96,400;12..96,600;12..96,700;12..96,800&family=DM+Mono:wght@400;500&display=swap"
    rel="stylesheet" />
  <link rel="stylesheet" href="../blog.css" />
</head>

<body>
  <header class="site-header" role="banner">
    <div class="wrapper header-inner">
      <a class="site-title" href="../../">csinhache.log</a>
      <nav class="site-nav" aria-label="Navegación del sitio">
        <a href="../../">Logger</a>
        <a href="../../#portfolio">Portafolio</a>
        <button type="button" class="theme-toggle" id="themeToggle" aria-label="Cambiar modo oscuro">◐ Dark mode</button>
      </nav>
    </div>
  </header>

  <main class="page-content" aria-label="Contenido">
    <div class="wrapper">
      <article class="post-reader">
        <a class="back-link" href="../">← Regresar</a>
        <time class="post-meta" datetime="{e_iso}">{e_date}</time>
        <h1 class="post-title">{e_title}</h1>
        <div class="post-content" id="readerBody">
{body_html}
        </div>{nav_html}
      </article>
    </div>
  </main>

  <footer class="site-footer">
    <div class="wrapper footer-inner">
      <span>csinhache.log / blog</span>
      <span>Sincronizado de mis notas diarias</span>
    </div>
  </footer>

  <div class="img-lightbox" id="imgLightbox" aria-hidden="true">
    <img id="imgLightboxImg" src="" alt="" />
  </div>

  <script>
    const themeToggleBtn = document.getElementById("themeToggle");
    function applyTheme(mode) {{
      const next = mode === "dark" ? "dark" : "light";
      document.documentElement.setAttribute("data-theme", next);
      try {{ localStorage.setItem("csinhache_theme", next); }} catch (_) {{ }}
      if (themeToggleBtn) {{
        themeToggleBtn.textContent = next === "dark" ? "☀ Light mode" : "◐ Dark mode";
      }}
    }}
    if (themeToggleBtn) {{
      applyTheme(document.documentElement.getAttribute("data-theme") || "light");
      themeToggleBtn.addEventListener("click", () => {{
        const cur = document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
        applyTheme(cur === "dark" ? "light" : "dark");
      }});
    }}

    const lightbox = document.getElementById("imgLightbox");
    const lightboxImg = document.getElementById("imgLightboxImg");
    document.getElementById("readerBody").addEventListener("click", (e) => {{
      const img = e.target.closest("img.md-img");
      if (!img) return;
      lightboxImg.src = img.src;
      lightboxImg.alt = img.alt || "";
      lightbox.classList.add("open");
      lightbox.setAttribute("aria-hidden", "false");
    }});
    function closeLightbox() {{
      lightbox.classList.remove("open");
      lightbox.setAttribute("aria-hidden", "true");
    }}
    lightbox.addEventListener("click", closeLightbox);
    window.addEventListener("keydown", (e) => {{
      if (e.key === "Escape" && lightbox.classList.contains("open")) closeLightbox();
    }});
  </script>
</body>

</html>
"""


def write_and_prune_post_pages(posts: List[dict]) -> int:
    """Write clean-URL blog/<slug>/index.html pages and prune unpublished generated post dirs."""
    BLOG_DIR.mkdir(parents=True, exist_ok=True)
    active_slugs = {p["slug"] for p in posts}

    for idx, post in enumerate(posts):
        newer = posts[idx - 1] if idx > 0 else None
        older = posts[idx + 1] if idx + 1 < len(posts) else None
        page_html = render_static_post_page(post, older_post=older, newer_post=newer)

        post_dir = BLOG_DIR / post["slug"]
        post_dir.mkdir(parents=True, exist_ok=True)
        (post_dir / GENERATED_MARKER).write_text("auto-generated by sync_obsidian_blog.py\n", encoding="utf-8")

        out_html = post_dir / "index.html"
        if not out_html.exists() or out_html.read_text(encoding="utf-8", errors="replace") != page_html:
            tmp = out_html.with_suffix(".html.tmp")
            tmp.write_text(page_html, encoding="utf-8")
            os.replace(tmp, out_html)

    # Prune only previously generated post directories that are no longer public
    for entry in list(BLOG_DIR.iterdir()):
        if not entry.is_dir():
            continue
        if entry.name == "media" or entry.name in active_slugs:
            continue
        if (entry / GENERATED_MARKER).exists():
            shutil.rmtree(entry, ignore_errors=True)

    return len(posts)


def collect_posts(media: VaultMediaResolver) -> List[dict]:
    if not NOTES_DIR.exists():
        print(f"[sync_obsidian_blog] Notes dir not found: {NOTES_DIR}", file=sys.stderr)
        return []

    # First pass: collect opted-in notes and build a slug lookup for cross-linking public notes
    candidates: List[Tuple[datetime, Path, str, str, str, str]] = []
    published_slug_map: Dict[str, str] = {}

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

        slug = f"{dt.strftime('%Y-%m-%d')}-{slugify(title)}"
        published_slug_map[md_file.stem.lower()] = slug
        published_slug_map[title.lower()] = slug
        candidates.append((dt, md_file, slug, date_label, title, clean_body))

    # Second pass: render Markdown + stage referenced images
    posts: List[Tuple[datetime, dict]] = []
    for dt, md_file, slug, date_label, title, clean_body in candidates:
        rendered_html = markdown_to_html(clean_body, md_file.parent, media, published_slug_map)
        posts.append(
            (
                dt,
                {
                    "slug": slug,
                    "url": f"./{slug}/",
                    "date": date_label,
                    "iso_date": dt.strftime("%Y-%m-%d"),
                    "title": title,
                    "excerpt": extract_excerpt(rendered_html),
                    "og_image": extract_first_og_image(rendered_html),
                    "html": rendered_html,
                },
            )
        )

    posts.sort(key=lambda pair: pair[0], reverse=True)
    return [p for _, p in posts]


def rsync_to_vps(src: str, dest: str, extra_args: Optional[List[str]] = None) -> Tuple[bool, str]:
    cmd = [
        "rsync",
        "-q",
        "--timeout=10",
        "-e",
        "ssh -o BatchMode=yes -o ConnectTimeout=6",
    ]
    if extra_args:
        cmd.extend(extra_args)
    cmd.extend([src, dest])
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        if res.returncode == 0:
            return True, ""
        return False, res.stderr.strip()
    except Exception as e:
        return False, str(e)


def main() -> int:
    media = VaultMediaResolver(VAULT_DIR, MEDIA_DIR)
    posts = collect_posts(media)
    media.write_and_prune_local()
    pages_written = write_and_prune_post_pages(posts)

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": "obsidian-daily-notes",
        "filter": "opt-in (publish: true or #public)",
        "count": len(posts),
        "media_count": len(media.staged),
        "posts": posts,
    }

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = OUT_PATH.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp_path, OUT_PATH)

    # 1. Sync media directory FIRST so new image URLs never 404
    media_synced = False
    if VPS_MEDIA_TARGET:
        media_synced, err = rsync_to_vps(
            str(MEDIA_DIR) + "/",
            VPS_MEDIA_TARGET,
            extra_args=["-a", "--delete", "--chmod=D755,F644"],
        )
        if not media_synced:
            print(f"[sync_obsidian_blog] VPS media sync skipped ({err})", file=sys.stderr)

    # 2. Sync generated clean-URL per-post pages (without touching blog/index.html, blog.css, or media/)
    pages_synced = False
    if VPS_BLOG_TARGET:
        pages_synced, err = rsync_to_vps(
            str(BLOG_DIR) + "/",
            VPS_BLOG_TARGET,
            extra_args=[
                "-a",
                "--delete",
                "--exclude=/index.html",
                "--exclude=/blog.css",
                "--exclude=/media/",
                "--exclude=.csinhache-generated",
                "--chmod=D755,F644",
            ],
        )
        if not pages_synced:
            print(f"[sync_obsidian_blog] VPS pages sync skipped ({err})", file=sys.stderr)

    # 3. Sync posts.json index last
    posts_synced = False
    if VPS_POSTS_TARGET:
        posts_synced, err = rsync_to_vps(
            str(OUT_PATH),
            VPS_POSTS_TARGET,
            extra_args=["--chmod=F644"],
        )
        if not posts_synced:
            print(f"[sync_obsidian_blog] VPS posts sync skipped ({err})", file=sys.stderr)

    print(
        f"[sync_obsidian_blog] Wrote {OUT_PATH} "
        f"(posts={len(posts)}, pages={pages_written}, media={len(media.staged)}, "
        f"media_sync={media_synced}, pages_sync={pages_synced}, posts_sync={posts_synced})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
