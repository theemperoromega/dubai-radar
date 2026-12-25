#!/usr/bin/env python3
"""Cloud Radar runner for Dubai jobs and rooms.

Reads `.agents/agents/job-scout.md` and `.agents/agents/room-scout.md` as
system instructions, calls the Gemini Interactions API with Google Search
grounding and structured JSON output, deduplicates results against
`data/state.json`, and atomically updates `data/state.json`.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import html
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
from urllib.request import Request, urlopen

DUBAI_TZ = timezone(timedelta(hours=4))
DEFAULT_MODEL = "gemini-helium"
DEFAULT_THINKING_LEVEL = "low"
DEFAULT_GEMINI_TIMEOUT_SECONDS = 180
MAX_SCOUT_ATTEMPTS = 2
RETRY_BACKOFF_SECONDS = 2
DEFAULT_ALERT_MIN_SCORE = 8
TELEGRAM_MAX_MESSAGE_LEN = 4000
MAX_RESULTS_PER_SCOUT = 12
MAX_EXISTING_HINTS = 80
TRACKING_QUERY_PARAMS = {
    "fbclid",
    "gclid",
    "igshid",
    "mc_cid",
    "mc_eid",
    "ref",
    "ref_src",
    "source",
    "trk",
    "trkemail",
}

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENTS_DIR = REPO_ROOT / ".agents" / "agents"
STATE_PATH = REPO_ROOT / "data" / "state.json"

JOB_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "jobs": {
            "type": "array",
            "description": "Ranked shortlist of verified net-new Dubai job listings.",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Job role title."},
                    "company": {
                        "type": "string",
                        "description": "Hiring company or staffing agency name.",
                    },
                    "category": {
                        "type": "string",
                        "description": (
                            "One of: Python, Flutter, AI, IT Support, Hospitality/Events."
                        ),
                    },
                    "pay_aed": {
                        "type": "string",
                        "description": (
                            "Stated pay in AED (e.g. '2000-2500 AED/month' or '150 AED/shift')."
                        ),
                    },
                    "pay_cadence": {
                        "type": "string",
                        "enum": [
                            "weekly",
                            "per-event",
                            "bi-weekly",
                            "monthly",
                            "unspecified",
                        ],
                        "description": "Pay frequency.",
                    },
                    "schedule": {
                        "type": "string",
                        "description": "Schedule and flexibility summary.",
                    },
                    "url": {
                        "type": "string",
                        "description": "Direct https:// URL to the job listing.",
                    },
                    "source": {
                        "type": "string",
                        "description": "Job board or source site name.",
                    },
                    "score": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 100,
                        "description": "Ranking score from 0 to 100 per the rubric.",
                    },
                    "notes": {
                        "type": "string",
                        "description": "Concise 1-2 sentence summary of fit, hours, and caveats.",
                    },
                    "red_flags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Any caveats or warning flags (empty array if clean)."
                        ),
                    },
                },
                "required": [
                    "title",
                    "company",
                    "category",
                    "pay_aed",
                    "pay_cadence",
                    "schedule",
                    "url",
                    "source",
                    "score",
                    "notes",
                    "red_flags",
                ],
            },
        }
    },
    "required": ["jobs"],
}

ROOM_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "rooms": {
            "type": "array",
            "description": "Ranked shortlist of verified net-new Dubai room listings.",
            "items": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Short descriptive listing title.",
                    },
                    "room_type": {
                        "type": "string",
                        "enum": ["private_room", "closed_partition"],
                        "description": "Unit privacy type.",
                    },
                    "area": {
                        "type": "string",
                        "description": "Dubai neighborhood or building name.",
                    },
                    "nearest_metro": {
                        "type": "string",
                        "description": "Nearest Dubai Metro station and line.",
                    },
                    "walk_mins": {
                        "type": ["integer", "null"],
                        "description": "Estimated walking time to Metro in minutes, or null.",
                    },
                    "rent_aed": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "Monthly rent in AED (target <= 1700).",
                    },
                    "bills_included": {
                        "type": "boolean",
                        "description": "True only if DEWA, chiller/AC, and Wi-Fi are included.",
                    },
                    "deposit_aed": {
                        "type": "string",
                        "description": "Deposit amount and refund terms, or 'unspecified'.",
                    },
                    "commission_aed": {
                        "type": "string",
                        "description": "Commission/agent fee, e.g. '0 (direct owner)' or 'unspecified'.",
                    },
                    "red_flags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Explicit red flags (hidden commission, deposit trap, excluded bills, etc.)."
                        ),
                    },
                    "url": {
                        "type": "string",
                        "description": "Direct https:// URL to the room listing.",
                    },
                    "source": {
                        "type": "string",
                        "description": "Platform or listing source.",
                    },
                    "score": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 100,
                        "description": "Ranking score from 0 to 100 per the rubric.",
                    },
                    "notes": {
                        "type": "string",
                        "description": "Concise notes on room features and questions to ask.",
                    },
                },
                "required": [
                    "title",
                    "room_type",
                    "area",
                    "nearest_metro",
                    "walk_mins",
                    "rent_aed",
                    "bills_included",
                    "deposit_aed",
                    "commission_aed",
                    "red_flags",
                    "url",
                    "source",
                    "score",
                    "notes",
                ],
            },
        }
    },
    "required": ["rooms"],
}


def strip_frontmatter(markdown_text: str) -> str:
    """Remove leading YAML frontmatter (`--- ... ---`) from a Markdown file."""
    match = re.match(r"^---\r?\n.*?\r?\n---\r?\n?", markdown_text, flags=re.S)
    return markdown_text[match.end() :].strip() if match else markdown_text.strip()


def load_system_instruction(agent_filename: str) -> str:
    """Load an agent Markdown spec from `.agents/agents/` without frontmatter."""
    path = AGENTS_DIR / agent_filename
    if not path.is_file():
        raise FileNotFoundError(f"Agent instruction file not found: {path}")
    return strip_frontmatter(path.read_text(encoding="utf-8"))


def normalize_text(value: Any) -> str:
    """Lowercase and collapse whitespace for stable fallback deduplication."""
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def slugify(value: str, max_len: int = 36) -> str:
    """Produce a compact ASCII slug for item IDs."""
    slug = re.sub(r"[^a-z0-9]+", "-", normalize_text(value)).strip("-")
    return (slug[:max_len].strip("-")) or "item"


def canonicalize_url(raw_url: str) -> str:
    """Normalize a listing URL by stripping tracking params and trailing slash."""
    raw = (raw_url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return ""

    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    path = parsed.path.rstrip("/") or "/"

    kept_params = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not k.lower().startswith("utm_") and k.lower() not in TRACKING_QUERY_PARAMS
    ]
    kept_params.sort()
    query = urlencode(kept_params)
    return urlunparse((scheme, netloc, path, "", query, ""))


def job_fallback_key(item: dict[str, Any]) -> tuple[str, str, str]:
    """Composite fallback key for cross-posted job deduplication."""
    return (
        normalize_text(item.get("company")),
        normalize_text(item.get("title")),
        normalize_text(item.get("pay_aed")),
    )


def room_fallback_key(item: dict[str, Any]) -> tuple[str, str, str]:
    """Composite fallback key for cross-posted room deduplication."""
    return (
        normalize_text(item.get("area")),
        normalize_text(item.get("room_type")),
        normalize_text(item.get("title")),
    )


def load_state(path: Path = STATE_PATH) -> dict[str, Any]:
    """Load `data/state.json`, ensuring `jobs` and `rooms` lists exist."""
    if not path.is_file():
        return {"updated_at": None, "jobs": [], "rooms": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    data.setdefault("jobs", [])
    data.setdefault("rooms", [])
    if not isinstance(data["jobs"], list) or not isinstance(data["rooms"], list):
        raise ValueError(f"`jobs` and `rooms` must be JSON arrays in {path}")
    return data


def save_state_atomic(state: dict[str, Any], path: Path = STATE_PATH) -> None:
    """Atomically write `data/state.json` with UTF-8 encoding."""
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(state, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=".state-", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(serialized)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def parse_json_payload(raw_text: str) -> dict[str, Any]:
    """Safely extract and parse a top-level JSON object from model output.

    Handles raw JSON, Markdown code fences (with or without surrounding prose
    or uppercase language tags), and bare JSON objects embedded in text.
    """
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("Model returned empty response text.")

    candidates: list[str] = [text]
    for match in re.finditer(r"```(?:json)?\s*(.*?)\s*```", text, flags=re.S | re.I):
        fenced = match.group(1).strip()
        if fenced:
            candidates.append(fenced)

    for candidate in candidates:
        try:
            payload = json.loads(candidate)
            if isinstance(payload, dict):
                return payload
        except json.JSONDecodeError:
            pass

    decoder = json.JSONDecoder()
    start = text.find("{")
    while start != -1:
        try:
            payload, _ = decoder.raw_decode(text, start)
            if isinstance(payload, dict):
                return payload
        except json.JSONDecodeError:
            pass
        start = text.find("{", start + 1)

    raise ValueError("Could not parse a valid top-level JSON object from model response.")


def extract_citation_urls(interaction: Any) -> list[str]:
    """Collect grounded `url_citation` links from Interactions API steps."""
    urls: list[str] = []
    for step in getattr(interaction, "steps", None) or []:
        if getattr(step, "type", None) != "model_output":
            continue
        for block in getattr(step, "content", None) or []:
            if getattr(block, "type", None) != "text":
                continue
            for ann in getattr(block, "annotations", None) or []:
                if getattr(ann, "type", None) == "url_citation" and getattr(
                    ann, "url", None
                ):
                    urls.append(str(ann.url))
    return urls


def safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def dedupe_and_merge_jobs(
    existing: list[dict[str, Any]],
    incoming: list[dict[str, Any]],
    today_iso: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Deduplicate new jobs against existing state.

    Returns (merged_jobs, net_new_jobs, skipped_count).
    """
    merged = [dict(item) for item in existing]
    new_records: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    seen_keys: set[tuple[str, str, str]] = set()
    seen_ids: set[str] = set()

    for item in merged:
        if item.get("id"):
            seen_ids.add(str(item["id"]))
        canon = canonicalize_url(str(item.get("url", "")))
        if canon:
            seen_urls.add(canon)
        seen_keys.add(job_fallback_key(item))

    skipped = 0
    compact_date = today_iso.replace("-", "")

    for raw in incoming:
        if not isinstance(raw, dict):
            skipped += 1
            continue
        url = str(raw.get("url", "")).strip()
        canon = canonicalize_url(url)
        if not canon:
            skipped += 1
            continue

        fkey = job_fallback_key(raw)
        if canon in seen_urls or fkey in seen_keys:
            skipped += 1
            continue

        slug_src = f"{raw.get('company', '')} {raw.get('title', '')}"
        base_id = f"job-{compact_date}-{slugify(slug_src)}"
        item_id = base_id
        suffix = 2
        while item_id in seen_ids:
            item_id = f"{base_id}-{suffix}"
            suffix += 1

        record = {
            "id": item_id,
            "title": str(raw.get("title", "")).strip(),
            "company": str(raw.get("company", "")).strip(),
            "category": str(raw.get("category", "Other")).strip(),
            "pay_aed": str(raw.get("pay_aed", "Unspecified")).strip(),
            "pay_cadence": normalize_text(raw.get("pay_cadence") or "unspecified"),
            "schedule": str(raw.get("schedule", "")).strip(),
            "url": url,
            "source": str(raw.get("source", "")).strip(),
            "first_seen": today_iso,
            "score": max(0, min(100, safe_int(raw.get("score"), 50))),
            "status": "new",
            "notes": str(raw.get("notes", "")).strip(),
            "red_flags": [
                str(f).strip()
                for f in (raw.get("red_flags") or [])
                if str(f).strip()
            ],
        }
        merged.append(record)
        new_records.append(record)
        seen_ids.add(item_id)
        seen_urls.add(canon)
        seen_keys.add(fkey)

    merged.sort(
        key=lambda x: (str(x.get("first_seen", "")), safe_int(x.get("score"), 0)),
        reverse=True,
    )
    new_records.sort(key=lambda x: safe_int(x.get("score"), 0), reverse=True)
    return merged, new_records, skipped


def dedupe_and_merge_rooms(
    existing: list[dict[str, Any]],
    incoming: list[dict[str, Any]],
    today_iso: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, int]:
    """Deduplicate new rooms and track price drops.

    Returns (merged_rooms, net_new_rooms, price_drops_count, skipped_count).
    """
    merged = [dict(item) for item in existing]
    new_records: list[dict[str, Any]] = []
    url_to_idx: dict[str, int] = {}
    key_to_idx: dict[tuple[str, str, str], int] = {}
    seen_ids: set[str] = set()

    for idx, item in enumerate(merged):
        if item.get("id"):
            seen_ids.add(str(item["id"]))
        canon = canonicalize_url(str(item.get("url", "")))
        if canon:
            url_to_idx[canon] = idx
        key_to_idx[room_fallback_key(item)] = idx

    price_drops = 0
    skipped = 0
    compact_date = today_iso.replace("-", "")

    for raw in incoming:
        if not isinstance(raw, dict):
            skipped += 1
            continue
        url = str(raw.get("url", "")).strip()
        canon = canonicalize_url(url)
        if not canon:
            skipped += 1
            continue

        rent_aed = safe_int(raw.get("rent_aed"), 0)
        if rent_aed > 1700:
            skipped += 1
            continue

        fkey = room_fallback_key(raw)
        existing_idx = url_to_idx.get(canon)
        if existing_idx is None:
            existing_idx = key_to_idx.get(fkey)

        if existing_idx is not None:
            prev = merged[existing_idx]
            prev_rent = safe_int(prev.get("rent_aed"), 0)
            if rent_aed > 0 and prev_rent > 0 and rent_aed < prev_rent:
                prev["previous_rent_aed"] = prev_rent
                prev["rent_aed"] = rent_aed
                prev["status"] = "price_drop"
                prev["price_drop_seen"] = today_iso
                price_drops += 1
            else:
                skipped += 1
            continue

        slug_src = f"{raw.get('area', '')} {raw.get('nearest_metro', '')}"
        base_id = f"room-{compact_date}-{slugify(slug_src)}"
        item_id = base_id
        suffix = 2
        while item_id in seen_ids:
            item_id = f"{base_id}-{suffix}"
            suffix += 1

        room_type = normalize_text(raw.get("room_type") or "closed_partition")
        if room_type not in {"private_room", "closed_partition"}:
            room_type = "private_room" if "private" in room_type else "closed_partition"

        walk_mins = raw.get("walk_mins")
        if walk_mins is not None:
            try:
                walk_mins = max(0, int(walk_mins))
            except (TypeError, ValueError):
                walk_mins = None

        record = {
            "id": item_id,
            "title": str(raw.get("title", "")).strip(),
            "room_type": room_type,
            "area": str(raw.get("area", "")).strip(),
            "nearest_metro": str(raw.get("nearest_metro", "")).strip(),
            "walk_mins": walk_mins,
            "rent_aed": rent_aed,
            "bills_included": bool(raw.get("bills_included", False)),
            "deposit_aed": str(raw.get("deposit_aed", "unspecified")).strip(),
            "commission_aed": str(raw.get("commission_aed", "unspecified")).strip(),
            "red_flags": [
                str(f).strip()
                for f in (raw.get("red_flags") or [])
                if str(f).strip()
            ],
            "url": url,
            "source": str(raw.get("source", "")).strip(),
            "first_seen": today_iso,
            "score": max(0, min(100, safe_int(raw.get("score"), 50))),
            "status": "new",
            "notes": str(raw.get("notes", "")).strip(),
        }
        new_idx = len(merged)
        merged.append(record)
        new_records.append(record)
        seen_ids.add(item_id)
        url_to_idx[canon] = new_idx
        key_to_idx[fkey] = new_idx

    merged.sort(
        key=lambda x: (str(x.get("first_seen", "")), safe_int(x.get("score"), 0)),
        reverse=True,
    )
    new_records.sort(key=lambda x: safe_int(x.get("score"), 0), reverse=True)
    return merged, new_records, price_drops, skipped


def resolve_dashboard_url() -> str:
    """Resolve the GitHub Pages dashboard URL from env or GITHUB_REPOSITORY."""
    explicit = os.environ.get("DASHBOARD_URL", "").strip()
    if explicit and canonicalize_url(explicit):
        return explicit
    gh_repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if "/" in gh_repo:
        owner, repo = gh_repo.split("/", 1)
        if owner and repo:
            return f"https://{owner}.github.io/{repo}/"
    return ""


def get_gemini_timeout_ms() -> int:
    """Return per-request Gemini HTTP timeout in milliseconds (default: 180,000 ms)."""
    raw = os.environ.get("GEMINI_TIMEOUT_SECONDS", "").strip()
    seconds = safe_int(raw, DEFAULT_GEMINI_TIMEOUT_SECONDS) if raw else DEFAULT_GEMINI_TIMEOUT_SECONDS
    seconds = max(15, min(300, seconds))
    return seconds * 1000


def get_thinking_level() -> str:
    """Return Gemini thinking level from GEMINI_THINKING_LEVEL env var (default: 'low')."""
    raw = os.environ.get("GEMINI_THINKING_LEVEL", "").strip().lower()
    return raw or DEFAULT_THINKING_LEVEL


def get_alert_min_score() -> int:
    """Return the minimum score threshold for Telegram alerts (default: 8)."""
    raw = os.environ.get("TELEGRAM_MIN_SCORE", "").strip()
    return safe_int(raw, DEFAULT_ALERT_MIN_SCORE) if raw else DEFAULT_ALERT_MIN_SCORE


def filter_alert_candidates(
    net_new_jobs: list[dict[str, Any]],
    net_new_rooms: list[dict[str, Any]],
    min_score: int = DEFAULT_ALERT_MIN_SCORE,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Filter strictly net-new jobs and rooms meeting score >= min_score."""
    qualifying_jobs = [
        item for item in net_new_jobs if safe_int(item.get("score"), 0) >= min_score
    ]
    qualifying_rooms = [
        item for item in net_new_rooms if safe_int(item.get("score"), 0) >= min_score
    ]
    qualifying_jobs.sort(key=lambda x: safe_int(x.get("score"), 0), reverse=True)
    qualifying_rooms.sort(key=lambda x: safe_int(x.get("score"), 0), reverse=True)
    return qualifying_jobs, qualifying_rooms


def _truncate(text: str, max_chars: int = 140) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 1].rstrip() + "…"


def format_alert_item_html(item: dict[str, Any], kind: str) -> str:
    """Render one Job or Room alert entry as Telegram-safe HTML."""
    esc = lambda value: html.escape(str(value or ""), quote=True)
    score = safe_int(item.get("score"), 0)
    title = esc(_truncate(str(item.get("title") or "Untitled"), 120))
    flags = [f for f in (item.get("red_flags") or []) if str(f).strip()]
    flag_count = len(flags)
    raw_url = str(item.get("url") or "").strip()
    valid_url = raw_url if canonicalize_url(raw_url) else ""

    if kind == "job":
        tag = "Job"
        pay_raw = str(item.get("pay_aed") or "Unspecified")
        cadence = str(item.get("pay_cadence") or "").strip()
        pay_text = (
            f"{pay_raw} ({cadence})"
            if cadence and cadence != "unspecified"
            else pay_raw
        )
        company = str(item.get("company") or "").strip()
        schedule = str(item.get("schedule") or "Flexible / check listing").strip()
        detail_label = "Schedule"
        detail_val = f"{schedule} · {company}" if company else schedule
    else:
        tag = "Room"
        rent_val = safe_int(item.get("rent_aed"), 0)
        bills_note = "bills incl." if item.get("bills_included") else "check bills"
        pay_text = f"{rent_val:,} AED/mo ({bills_note})" if rent_val > 0 else "Rent unspecified"
        area = str(item.get("area") or "Dubai").strip()
        metro = str(item.get("nearest_metro") or "").strip()
        detail_label = "Area"
        detail_val = f"{area} · Metro: {metro}" if metro else area

    lines = [
        f"• <b>[{tag} · Score {score}]</b> {title}",
        f"  AED: {esc(_truncate(pay_text, 90))} | {detail_label}: {esc(_truncate(detail_val, 110))}",
        f"  Red flags: {flag_count}"
        + (f" | <a href=\"{esc(valid_url)}\">Open listing</a>" if valid_url else ""),
    ]
    return "\n".join(lines)


def build_telegram_messages(
    jobs: list[dict[str, Any]],
    rooms: list[dict[str, Any]],
    today_iso: str,
    dashboard_url: str = "",
    max_len: int = TELEGRAM_MAX_MESSAGE_LEN,
) -> list[str]:
    """Build one or more Telegram HTML digest messages, cleanly split <= max_len."""
    blocks = [format_alert_item_html(j, "job") for j in jobs] + [
        format_alert_item_html(r, "room") for r in rooms
    ]
    if not blocks:
        return []

    total = len(blocks)
    base_header = (
        f"<b>Dubai Radar Alert ({html.escape(today_iso, quote=True)})</b>\n"
        f"Net-new matches: {len(jobs)} job(s), {len(rooms)} room(s)"
    )
    footer = ""
    if dashboard_url and canonicalize_url(dashboard_url):
        footer = (
            f"\n\n<a href=\"{html.escape(dashboard_url, quote=True)}\">"
            "Open Dubai Radar Dashboard</a>"
        )

    # Reserve space for a multi-part suffix like " (Part 99/99)" on every chunk.
    part_reserve = 16
    chunks_blocks: list[list[str]] = []
    current_blocks: list[str] = []
    current_len = len(base_header) + part_reserve

    for block in blocks:
        addition = 2 + len(block)  # "\n\n" separator + block
        if current_blocks and (current_len + addition > max_len):
            chunks_blocks.append(current_blocks)
            current_blocks = [block]
            current_len = len(base_header) + part_reserve + addition
        else:
            current_blocks.append(block)
            current_len += addition

    if current_blocks:
        chunks_blocks.append(current_blocks)

    # Ensure footer fits on the final chunk without exceeding max_len.
    if footer:
        last_body = "\n\n".join(chunks_blocks[-1])
        last_len = len(base_header) + part_reserve + 2 + len(last_body) + len(footer)
        if last_len > max_len and len(chunks_blocks[-1]) > 1:
            overflow = chunks_blocks[-1].pop()
            chunks_blocks.append([overflow])

    messages: list[str] = []
    num_parts = len(chunks_blocks)
    for idx, part_blocks in enumerate(chunks_blocks, start=1):
        part_label = f" (Part {idx}/{num_parts})" if num_parts > 1 else ""
        header = (
            f"<b>Dubai Radar Alert ({html.escape(today_iso, quote=True)}){part_label}</b>\n"
            f"Net-new matches: {len(jobs)} job(s), {len(rooms)} room(s)"
        )
        body = "\n\n".join(part_blocks)
        msg = f"{header}\n\n{body}"
        if idx == num_parts and footer and len(msg) + len(footer) <= max_len:
            msg += footer
        messages.append(msg)

    return messages


def send_telegram_messages(
    messages: list[str],
    bot_token: str | None = None,
    chat_id: str | None = None,
    timeout_seconds: int = 15,
) -> bool:
    """Send Telegram HTML messages via stdlib urllib.request. Never raises."""
    token = (
        bot_token if bot_token is not None else os.environ.get("TELEGRAM_BOT_TOKEN", "")
    ).strip()
    target_chat = (
        chat_id if chat_id is not None else os.environ.get("TELEGRAM_CHAT_ID", "")
    ).strip()

    if not token or not target_chat:
        print(
            "[telegram] Skipped: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not set.",
            flush=True,
        )
        return False

    if not messages:
        print("[telegram] No qualifying net-new matches to alert.", flush=True)
        return False

    endpoint = f"https://api.telegram.org/bot{token}/sendMessage"
    all_ok = True
    for idx, text in enumerate(messages, start=1):
        payload = json.dumps(
            {
                "chat_id": target_chat,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }
        ).encode("utf-8")
        req = Request(
            endpoint,
            data=payload,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urlopen(req, timeout=timeout_seconds) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(body) if body else {}
                if not parsed.get("ok"):
                    all_ok = False
                    desc = str(parsed.get("description", "unknown error"))
                    print(
                        f"[telegram] Warning: message {idx}/{len(messages)} rejected: {desc}",
                        file=sys.stderr,
                        flush=True,
                    )
        except (HTTPError, URLError, OSError, ValueError) as exc:
            all_ok = False
            safe_err = str(exc).replace(token, "***")
            print(
                f"[telegram] Warning: failed to send message {idx}/{len(messages)}: {safe_err}",
                file=sys.stderr,
                flush=True,
            )

    if all_ok:
        print(f"[telegram] Sent {len(messages)} alert message(s).", flush=True)
    return all_ok


def build_existing_hints(items: list[dict[str, Any]], kind: str) -> str:
    """Summarize already-tracked entries so Gemini focuses on net-new finds."""
    if not items:
        return "None yet (state is empty)."
    lines = []
    for item in items[:MAX_EXISTING_HINTS]:
        if kind == "jobs":
            lines.append(
                f"- {item.get('title')} @ {item.get('company')} ({item.get('url')})"
            )
        else:
            lines.append(
                f"- {item.get('title')} | {item.get('area')} | "
                f"{item.get('rent_aed')} AED ({item.get('url')})"
            )
    return "\n".join(lines)


def call_scout_with_search(
    client: Any,
    model: str,
    system_instruction: str,
    user_prompt: str,
    json_schema: dict[str, Any],
    result_key: str,
    thinking_level: str | None = None,
    max_attempts: int = MAX_SCOUT_ATTEMPTS,
    backoff_seconds: int = RETRY_BACKOFF_SECONDS,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Invoke the Gemini Interactions API with Google Search + JSON Schema."""
    effective_thinking_level = (thinking_level or "").strip().lower() or get_thinking_level()
    last_error: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            interaction = client.interactions.create(
                model=model,
                system_instruction=system_instruction,
                input=user_prompt,
                tools=[{"type": "google_search"}],
                generation_config={"thinking_level": effective_thinking_level},
                response_format={
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": json_schema,
                },
                store=False,
            )
            payload = parse_json_payload(getattr(interaction, "output_text", "") or "")
            items = payload.get(result_key)
            if not isinstance(items, list):
                raise ValueError(f"Expected `{result_key}` list in JSON response.")
            citations = extract_citation_urls(interaction)
            return items, citations
        except Exception as exc:
            last_error = exc
            if attempt < max_attempts:
                print(
                    f"[warn] Attempt {attempt}/{max_attempts} failed ({exc}); "
                    f"retrying in {backoff_seconds}s...",
                    file=sys.stderr,
                    flush=True,
                )
                time.sleep(backoff_seconds)
    assert last_error is not None
    raise last_error


def run_job_scout(
    client: Any,
    model: str,
    existing_jobs: list[dict[str, Any]],
    today_iso: str,
    thinking_level: str | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Run Job Scout via Gemini Interactions API + Google Search grounding."""
    system_instruction = load_system_instruction("job-scout.md")
    hints = build_existing_hints(existing_jobs, "jobs")
    prompt = (
        f"Today's date in Dubai (UTC+4) is {today_iso}.\n"
        f"Use Google Search right now to find up to {MAX_RESULTS_PER_SCOUT} fresh, "
        "active Dubai part-time, flexible, or remote-from-UAE job listings across "
        "Python, Flutter, AI, IT Support, and Hospitality/Events.\n"
        "- Target 1,500-2,500+ AED/month (strongly prefer weekly or per-event pay).\n"
        "- Reject rigid 6-day manager-assigned shifts, unpaid roles, and upfront-fee scams.\n"
        "- Every listing MUST have a real, verifiable https:// URL found in Google Search results.\n"
        "- Do NOT invent URLs or repeat any already-tracked listing below.\n\n"
        f"Already tracked jobs (skip these):\n{hints}\n\n"
        "Return ONLY valid JSON matching the required schema."
    )
    return call_scout_with_search(
        client=client,
        model=model,
        system_instruction=system_instruction,
        user_prompt=prompt,
        json_schema=JOB_RESPONSE_SCHEMA,
        result_key="jobs",
        thinking_level=thinking_level,
    )


def run_room_scout(
    client: Any,
    model: str,
    existing_rooms: list[dict[str, Any]],
    today_iso: str,
    thinking_level: str | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Run Room Scout via Gemini Interactions API + Google Search grounding."""
    system_instruction = load_system_instruction("room-scout.md")
    hints = build_existing_hints(existing_rooms, "rooms")
    prompt = (
        f"Today's date in Dubai (UTC+4) is {today_iso}.\n"
        f"Use Google Search right now to find up to {MAX_RESULTS_PER_SCOUT} fresh, "
        "active Dubai private room or closed partition listings at <= 1,500-1,700 AED/month "
        "with bills included (DEWA, chiller, Wi-Fi) and walking access to Dubai Metro.\n"
        "- Reject bedspaces, shared bunk rooms, open curtains, and rent > 1,700 AED/month.\n"
        "- Explicitly populate `red_flags` for hidden commission, high/unclear deposits, "
        "excluded bills, or bait-and-switch pricing.\n"
        "- Every listing MUST have a real, verifiable https:// URL found in Google Search results.\n"
        "- Do NOT invent URLs or repeat already-tracked listings below unless rent dropped.\n\n"
        f"Already tracked rooms (skip unless price dropped):\n{hints}\n\n"
        "Return ONLY valid JSON matching the required schema."
    )
    return call_scout_with_search(
        client=client,
        model=model,
        system_instruction=system_instruction,
        user_prompt=prompt,
        json_schema=ROOM_RESPONSE_SCHEMA,
        result_key="rooms",
        thinking_level=thinking_level,
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run Dubai Job & Room Scouts via Gemini API with Google Search grounding."
    )
    parser.add_argument(
        "--scout",
        choices=("all", "jobs", "rooms"),
        default="all",
        help="Which scout(s) to execute (default: all).",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("GEMINI_MODEL", DEFAULT_MODEL),
        help=f"Gemini model ID (default: {DEFAULT_MODEL} or GEMINI_MODEL env var).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate instructions and state file without calling Gemini API.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    now_dubai = datetime.now(DUBAI_TZ)
    today_iso = now_dubai.strftime("%Y-%m-%d")
    state = load_state(STATE_PATH)

    min_score = get_alert_min_score()
    timeout_ms = get_gemini_timeout_ms()
    thinking_level = get_thinking_level()
    dashboard_url = resolve_dashboard_url()

    if args.dry_run:
        job_inst = load_system_instruction("job-scout.md")
        room_inst = load_system_instruction("room-scout.md")
        print(
            f"[dry-run] OK | model={args.model} | thinking_level={thinking_level} | "
            f"timeout_ms={timeout_ms} | "
            f"max_attempts={MAX_SCOUT_ATTEMPTS} | min_alert_score={min_score} | "
            f"job-scout={len(job_inst)} chars | room-scout={len(room_inst)} chars | "
            f"existing jobs={len(state['jobs'])}, rooms={len(state['rooms'])}",
            flush=True,
        )
        preview_jobs, preview_rooms = filter_alert_candidates(
            state["jobs"], state["rooms"], min_score=min_score
        )
        is_sample = False
        if not preview_jobs and not preview_rooms:
            is_sample = True
            preview_jobs = [
                {
                    "title": "Part-Time Python & AI Automation Assistant (Sample)",
                    "company": "Dubai Tech Studio",
                    "pay_aed": "2,200 AED/month",
                    "pay_cadence": "weekly",
                    "schedule": "Remote flexible ~15h/wk",
                    "url": "https://example.com/dubai-python-role",
                    "score": 90,
                    "red_flags": [],
                }
            ]
            preview_rooms = [
                {
                    "title": "Closed Partition Near Al Rigga Metro (Sample)",
                    "area": "Al Rigga, Deira",
                    "nearest_metro": "Al Rigga (Red)",
                    "rent_aed": 1450,
                    "bills_included": True,
                    "url": "https://example.com/al-rigga-partition",
                    "score": 88,
                    "red_flags": ["Deposit terms unspecified"],
                }
            ]
        preview_url = dashboard_url or "https://theemperoromega.github.io/dubai-radar/"
        preview_msgs = build_telegram_messages(
            preview_jobs, preview_rooms, today_iso, dashboard_url=preview_url
        )
        label = "SAMPLE " if is_sample else ""
        print(
            f"\n--- [dry-run] {label}Telegram Preview ({len(preview_msgs)} msg) ---",
            flush=True,
        )
        for msg in preview_msgs:
            print(msg, flush=True)
        print("--- End Telegram Preview ---", flush=True)
        return 0

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print(
            "[error] GEMINI_API_KEY environment variable is not set.",
            file=sys.stderr,
            flush=True,
        )
        return 1

    from google import genai

    client = genai.Client(api_key=api_key, http_options={"timeout": timeout_ms})
    failures: list[str] = []
    net_new_jobs: list[dict[str, Any]] = []
    net_new_rooms: list[dict[str, Any]] = []

    if args.scout in ("all", "jobs"):
        try:
            print(
                f"[jobs] Running Job Scout with {args.model} + Google Search "
                f"(thinking={thinking_level}, timeout={timeout_ms // 1000}s, "
                f"max_attempts={MAX_SCOUT_ATTEMPTS})...",
                flush=True,
            )
            incoming_jobs, job_citations = run_job_scout(
                client, args.model, state["jobs"], today_iso, thinking_level=thinking_level
            )
            state["jobs"], net_new_jobs, skipped = dedupe_and_merge_jobs(
                state["jobs"], incoming_jobs, today_iso
            )
            print(
                f"[jobs] Done: returned={len(incoming_jobs)}, added={len(net_new_jobs)}, "
                f"skipped={skipped}, citations={len(job_citations)}, "
                f"total={len(state['jobs'])}",
                flush=True,
            )
        except Exception as exc:
            failures.append(f"jobs: {exc}")
            print(f"[error] Job Scout failed: {exc}", file=sys.stderr, flush=True)

    if args.scout in ("all", "rooms"):
        try:
            print(
                f"[rooms] Running Room Scout with {args.model} + Google Search "
                f"(thinking={thinking_level}, timeout={timeout_ms // 1000}s, "
                f"max_attempts={MAX_SCOUT_ATTEMPTS})...",
                flush=True,
            )
            incoming_rooms, room_citations = run_room_scout(
                client, args.model, state["rooms"], today_iso, thinking_level=thinking_level
            )
            state["rooms"], net_new_rooms, drops, skipped = dedupe_and_merge_rooms(
                state["rooms"], incoming_rooms, today_iso
            )
            print(
                f"[rooms] Done: returned={len(incoming_rooms)}, added={len(net_new_rooms)}, "
                f"price_drops={drops}, skipped={skipped}, "
                f"citations={len(room_citations)}, total={len(state['rooms'])}",
                flush=True,
            )
        except Exception as exc:
            failures.append(f"rooms: {exc}")
            print(f"[error] Room Scout failed: {exc}", file=sys.stderr, flush=True)

    # Save progress BEFORE attempting Telegram alerts so network issues never block persistence.
    if len(failures) < (2 if args.scout == "all" else 1):
        state["updated_at"] = now_dubai.isoformat(timespec="seconds")
        save_state_atomic(state, STATE_PATH)
        print(f"[state] Updated {STATE_PATH.relative_to(REPO_ROOT)}", flush=True)

    alert_jobs, alert_rooms = filter_alert_candidates(
        net_new_jobs, net_new_rooms, min_score=min_score
    )
    if alert_jobs or alert_rooms:
        telegram_msgs = build_telegram_messages(
            alert_jobs,
            alert_rooms,
            today_iso,
            dashboard_url=dashboard_url,
        )
        send_telegram_messages(telegram_msgs)
    else:
        print(
            f"[telegram] No net-new listings with score >= {min_score}; skipping alert.",
            flush=True,
        )

    if failures:
        print(
            f"[error] One or more scouts failed: {'; '.join(failures)}",
            file=sys.stderr,
            flush=True,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
