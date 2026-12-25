#!/usr/bin/env python3
"""Cloud Radar runner for Dubai jobs and rooms.

Job Scout fetches fresh Dubai/UAE remote and in-person postings from the
JSearch API (`search-v2`), deduplicates against `data/state.json` (including
`seen_job_ids`), and evaluates net-new listings in one plain Gemini
Interactions API call against `candidate-profile.md` and
`.agents/agents/job-scout.md`.

Room Scout reads `.agents/agents/room-scout.md`, calls the Gemini Interactions
API with Google Search grounding and structured JSON output, deduplicates
against `data/state.json`, and atomically updates `data/state.json`.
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
DEFAULT_ALERT_MIN_SCORE = 80
TELEGRAM_MAX_MESSAGE_LEN = 4000
MAX_RESULTS_PER_SCOUT = 12
MAX_EXISTING_HINTS = 80
JSEARCH_ENDPOINT = "https://api.openwebninja.com/jsearch/search-v2"
JSEARCH_TIMEOUT_SECONDS = 60
MAX_JOBS_PER_TRACK = 12
MAX_JOBS_FOR_EVAL = 24
MAX_JOB_DESCRIPTION_CHARS = 2500

JSEARCH_QUERIES: tuple[tuple[str, dict[str, str]], ...] = (
    (
        "online",
        {
            "query": "remote junior AI evaluation OR prompt testing OR automation OR no-code",
            "country": "ae",
            "work_from_home": "true",
            "date_posted": "week",
        },
    ),
    (
        "online",
        {
            "query": "remote part time IT support OR virtual assistant OR online tutor",
            "country": "ae",
            "work_from_home": "true",
            "date_posted": "week",
        },
    ),
    (
        "in_person",
        {
            "query": "part time student OR events staff OR hospitality OR ushering Dubai",
            "country": "ae",
            "employment_types": "PARTTIME,CONTRACTOR,INTERN",
            "date_posted": "week",
        },
    ),
    (
        "in_person",
        {
            "query": "junior IT support OR internship OR tutor OR reception Dubai",
            "country": "ae",
            "employment_types": "PARTTIME,INTERN,CONTRACTOR",
            "date_posted": "week",
        },
    ),
)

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
CANDIDATE_PROFILE_PATH = REPO_ROOT / "candidate-profile.md"
STATE_PATH = REPO_ROOT / "data" / "state.json"

JOB_EVALUATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "evaluations": {
            "type": "array",
            "description": "One honest recruiter evaluation per input JSearch job.",
            "items": {
                "type": "object",
                "properties": {
                    "job_id": {
                        "type": "string",
                        "description": "Exact JSearch job_id from the input record.",
                    },
                    "track": {
                        "type": "string",
                        "enum": ["online", "in_person"],
                        "description": "Track tag preserved from the input record.",
                    },
                    "eligibility": {
                        "type": "string",
                        "enum": ["apply", "stretch", "skip"],
                        "description": "Honest recruiter fit verdict against candidate-profile.md.",
                    },
                    "score": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 100,
                        "description": "Ranking score from 0 to 100 per the rubric.",
                    },
                    "category": {
                        "type": "string",
                        "description": (
                            "Concise category (e.g. AI / Automation, IT Support, Tutoring, "
                            "Hospitality / Events, Admin / Operations, Tech / Dev)."
                        ),
                    },
                    "pay": {
                        "type": "string",
                        "description": (
                            "Concise stated pay in AED/currency (e.g. '2,000-2,500 AED/month', "
                            "'150 AED/shift', or 'Unspecified')."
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
                        "description": "Schedule, flexibility, and remote/Dubai location summary.",
                    },
                    "why_fit": {
                        "type": "string",
                        "description": "Concise 1-2 sentence honest recruiter assessment grounded in candidate-profile.md.",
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
                    "job_id",
                    "track",
                    "eligibility",
                    "score",
                    "category",
                    "pay",
                    "pay_cadence",
                    "schedule",
                    "why_fit",
                    "red_flags",
                ],
            },
        }
    },
    "required": ["evaluations"],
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


def load_candidate_profile() -> str:
    """Load anonymized `candidate-profile.md` from repo root (or `.agents/agents/`)."""
    for candidate in (CANDIDATE_PROFILE_PATH, AGENTS_DIR / "candidate-profile.md"):
        if candidate.is_file():
            return strip_frontmatter(candidate.read_text(encoding="utf-8"))
    raise FileNotFoundError(
        f"Candidate profile file not found: {CANDIDATE_PROFILE_PATH}"
    )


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
    """Load `data/state.json`, ensuring `jobs`, `rooms`, and `seen_job_ids` lists exist."""
    if not path.is_file():
        return {"updated_at": None, "jobs": [], "rooms": [], "seen_job_ids": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    data.setdefault("jobs", [])
    data.setdefault("rooms", [])
    data.setdefault("seen_job_ids", [])
    if (
        not isinstance(data["jobs"], list)
        or not isinstance(data["rooms"], list)
        or not isinstance(data["seen_job_ids"], list)
    ):
        raise ValueError(
            f"`jobs`, `rooms`, and `seen_job_ids` must be JSON arrays in {path}"
        )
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


def merge_evaluated_jobs(
    existing_jobs: list[dict[str, Any]],
    existing_seen_ids: list[str],
    candidates: list[dict[str, Any]],
    evaluations: list[dict[str, Any]],
    today_iso: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], dict[str, int]]:
    """Merge Gemini-evaluated JSearch jobs into active state and track all seen job_ids.

    Saves ONLY `apply` and `stretch` roles into `jobs` while recording ALL processed
    `job_id`s in `seen_job_ids` so rejected roles never reappear.
    """
    merged = [dict(item) for item in existing_jobs]
    new_records: list[dict[str, Any]] = []

    updated_seen_ids: list[str] = []
    seen_job_id_set: set[str] = set()
    for jid in existing_seen_ids:
        cleaned = str(jid or "").strip()
        if cleaned and cleaned not in seen_job_id_set:
            seen_job_id_set.add(cleaned)
            updated_seen_ids.append(cleaned)

    seen_urls: set[str] = set()
    seen_keys: set[tuple[str, str, str]] = set()
    seen_ids: set[str] = set()
    active_job_ids: set[str] = set()

    for item in merged:
        if item.get("id"):
            seen_ids.add(str(item["id"]))
        if item.get("job_id"):
            active_job_ids.add(str(item["job_id"]).strip())
        canon = canonicalize_url(str(item.get("url", "")))
        if canon:
            seen_urls.add(canon)
        seen_keys.add(job_fallback_key(item))

    by_job_id: dict[str, dict[str, Any]] = {}
    for cand in candidates:
        jid = str(cand.get("job_id") or "").strip()
        if not jid:
            continue
        by_job_id[jid] = cand
        if jid not in seen_job_id_set:
            seen_job_id_set.add(jid)
            updated_seen_ids.append(jid)

    counts = {"apply": 0, "stretch": 0, "skip": 0, "duplicate_or_invalid": 0}
    processed_eval_ids: set[str] = set()
    compact_date = today_iso.replace("-", "")
    valid_cadences = {"weekly", "per-event", "bi-weekly", "monthly", "unspecified"}

    for ev in evaluations:
        if not isinstance(ev, dict):
            counts["duplicate_or_invalid"] += 1
            continue
        jid = str(ev.get("job_id") or "").strip()
        cand = by_job_id.get(jid)
        if not cand or jid in processed_eval_ids:
            counts["duplicate_or_invalid"] += 1
            continue
        processed_eval_ids.add(jid)

        eligibility = normalize_text(ev.get("eligibility"))
        if eligibility not in {"apply", "stretch"}:
            counts["skip"] += 1
            continue

        url = str(cand.get("job_apply_link") or "").strip()
        canon = canonicalize_url(url)
        if not canon:
            counts["duplicate_or_invalid"] += 1
            continue

        title = str(cand.get("job_title") or "").strip() or "Untitled Role"
        company = str(cand.get("employer_name") or "").strip() or "Unknown Employer"
        pay_text = str(ev.get("pay") or "Unspecified").strip()
        fkey = job_fallback_key({"company": company, "title": title, "pay_aed": pay_text})
        if jid in active_job_ids or canon in seen_urls or fkey in seen_keys:
            counts["duplicate_or_invalid"] += 1
            continue

        slug_src = f"{company} {title}"
        base_id = f"job-{compact_date}-{slugify(slug_src)}"
        item_id = base_id
        suffix = 2
        while item_id in seen_ids:
            item_id = f"{base_id}-{suffix}"
            suffix += 1

        cadence = normalize_text(ev.get("pay_cadence") or "unspecified")
        if cadence not in valid_cadences:
            cadence = "unspecified"

        track = normalize_text(cand.get("track") or ev.get("track"))
        if track not in {"online", "in_person"}:
            track = "online" if cand.get("job_is_remote") else "in_person"

        why_fit = str(ev.get("why_fit") or "").strip()
        record = {
            "id": item_id,
            "job_id": jid,
            "track": track,
            "eligibility": eligibility,
            "title": title,
            "company": company,
            "category": str(ev.get("category") or "Other").strip(),
            "pay_aed": pay_text,
            "pay_cadence": cadence,
            "schedule": str(ev.get("schedule") or "").strip(),
            "url": url,
            "source": str(cand.get("job_publisher") or "JSearch").strip(),
            "first_seen": today_iso,
            "score": max(0, min(100, safe_int(ev.get("score"), 50))),
            "status": "new",
            "notes": why_fit,
            "why_fit": why_fit,
            "red_flags": [
                str(f).strip()
                for f in (ev.get("red_flags") or [])
                if str(f).strip()
            ],
        }
        merged.append(record)
        new_records.append(record)
        counts[eligibility] += 1
        seen_ids.add(item_id)
        active_job_ids.add(jid)
        seen_urls.add(canon)
        seen_keys.add(fkey)

    merged.sort(
        key=lambda x: (str(x.get("first_seen", "")), safe_int(x.get("score"), 0)),
        reverse=True,
    )
    new_records.sort(key=lambda x: safe_int(x.get("score"), 0), reverse=True)
    return merged, new_records, updated_seen_ids, counts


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
    """Return the minimum score threshold for Telegram alerts (default: 80)."""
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
        track_raw = normalize_text(item.get("track"))
        if track_raw == "online":
            track_prefix = "[Online] "
        elif track_raw == "in_person":
            track_prefix = "[In-Person] "
        else:
            track_prefix = ""
        eligibility = normalize_text(item.get("eligibility"))
        elig_suffix = " · Stretch" if eligibility == "stretch" else ""
        header_badge = f"{track_prefix}[Job · Score {score}{elig_suffix}]"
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
        header_badge = f"[Room · Score {score}]"
        rent_val = safe_int(item.get("rent_aed"), 0)
        bills_note = "bills incl." if item.get("bills_included") else "check bills"
        pay_text = f"{rent_val:,} AED/mo ({bills_note})" if rent_val > 0 else "Rent unspecified"
        area = str(item.get("area") or "Dubai").strip()
        metro = str(item.get("nearest_metro") or "").strip()
        detail_label = "Area"
        detail_val = f"{area} · Metro: {metro}" if metro else area

    lines = [
        f"• <b>{header_badge}</b> {title}",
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


def fetch_jsearch_query(
    api_key: str,
    params: dict[str, str],
    timeout_seconds: int = JSEARCH_TIMEOUT_SECONDS,
) -> list[dict[str, Any]]:
    """Run one JSearch v2 GET request via stdlib urllib.request."""
    clean_key = (api_key or "").strip()
    url = f"{JSEARCH_ENDPOINT}?{urlencode(params)}"
    req = Request(
        url,
        headers={
            "x-api-key": clean_key,
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (compatible; DubaiRadar/1.0)",
        },
        method="GET",
    )
    try:
        with urlopen(req, timeout=timeout_seconds) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            payload = json.loads(body) if body else {}
    except HTTPError as err:
        err_body = ""
        try:
            err_body = err.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        if clean_key:
            err_body = err_body.replace(clean_key, "***")
        safe_err = str(err).replace(clean_key, "***") if clean_key else str(err)
        if err_body:
            print(
                f"[warn] JSearch HTTP {err.code} response body: {err_body}",
                file=sys.stderr,
                flush=True,
            )
        raise RuntimeError(
            f"JSearch request failed ({safe_err}): {err_body or 'empty body'}"
        ) from None
    except (URLError, OSError, ValueError) as exc:
        safe_err = str(exc).replace(clean_key, "***") if clean_key else str(exc)
        raise RuntimeError(f"JSearch request failed: {safe_err}") from None

    data = payload.get("data") if isinstance(payload, dict) else None
    if isinstance(data, dict) and isinstance(data.get("jobs"), list):
        jobs = data["jobs"]
    elif isinstance(data, list):
        jobs = data
    else:
        payload_keys = (
            list(payload.keys()) if isinstance(payload, dict) else type(payload).__name__
        )
        data_keys = list(data.keys()) if isinstance(data, dict) else None
        key_info = f"payload_keys={payload_keys}"
        if data_keys is not None:
            key_info += f", data_keys={data_keys}"
        print(
            f"[warn] Unexpected JSearch response shape ({key_info}).",
            file=sys.stderr,
            flush=True,
        )
        raise RuntimeError(f"Unexpected JSearch response shape ({key_info}).")
    return [item for item in jobs if isinstance(item, dict)]


def normalize_jsearch_record(raw: dict[str, Any], track: str) -> dict[str, Any] | None:
    """Extract and truncate fields sent from JSearch into the Gemini evaluator."""
    job_id = str(raw.get("job_id") or "").strip()
    if not job_id:
        return None
    description = str(raw.get("job_description") or "").strip()
    if len(description) > MAX_JOB_DESCRIPTION_CHARS:
        description = description[:MAX_JOB_DESCRIPTION_CHARS]
    return {
        "job_id": job_id,
        "track": track,
        "job_title": str(raw.get("job_title") or "").strip(),
        "employer_name": str(raw.get("employer_name") or "").strip(),
        "job_publisher": str(raw.get("job_publisher") or "").strip(),
        "job_apply_link": str(raw.get("job_apply_link") or "").strip(),
        "job_employment_type": str(raw.get("job_employment_type") or "").strip(),
        "job_is_remote": raw.get("job_is_remote"),
        "job_salary": raw.get("job_salary"),
        "job_min_salary": raw.get("job_min_salary"),
        "job_max_salary": raw.get("job_max_salary"),
        "job_salary_currency": raw.get("job_salary_currency"),
        "job_salary_period": raw.get("job_salary_period"),
        "job_city": str(raw.get("job_city") or "").strip(),
        "job_country": str(raw.get("job_country") or "").strip(),
        "job_posted_at_datetime_utc": raw.get("job_posted_at_datetime_utc"),
        "job_description": description,
    }


def discover_jsearch_jobs(
    api_key: str,
    existing_jobs: list[dict[str, Any]],
    seen_job_ids: list[str],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Fetch 4 JSearch queries (2 online, 2 in_person), dedupe, and cap at 12+12."""
    known_ids: set[str] = {str(j).strip() for j in seen_job_ids if str(j).strip()}
    known_urls: set[str] = set()
    known_titles: set[tuple[str, str]] = set()
    for job in existing_jobs:
        if job.get("job_id"):
            known_ids.add(str(job["job_id"]).strip())
        canon = canonicalize_url(str(job.get("url") or ""))
        if canon:
            known_urls.add(canon)
        known_titles.add((normalize_text(job.get("company")), normalize_text(job.get("title"))))

    online_new: list[dict[str, Any]] = []
    in_person_new: list[dict[str, Any]] = []
    batch_ids: set[str] = set()
    batch_urls: set[str] = set()
    stats = {
        "fetched": 0,
        "deduped": 0,
        "selected_online": 0,
        "selected_in_person": 0,
        "queries_ok": 0,
        "queries_failed": 0,
    }

    for idx, (track, params) in enumerate(JSEARCH_QUERIES, start=1):
        try:
            rows = fetch_jsearch_query(api_key, params)
            stats["queries_ok"] += 1
            print(
                f"[jobs] JSearch {idx}/{len(JSEARCH_QUERIES)} ({track}): "
                f"returned={len(rows)}",
                flush=True,
            )
        except Exception as exc:
            stats["queries_failed"] += 1
            print(
                f"[warn] JSearch {idx}/{len(JSEARCH_QUERIES)} ({track}) failed: {exc}",
                file=sys.stderr,
                flush=True,
            )
            continue

        for raw in rows:
            stats["fetched"] += 1
            record = normalize_jsearch_record(raw, track)
            if not record:
                stats["deduped"] += 1
                continue
            jid = record["job_id"]
            canon = canonicalize_url(record["job_apply_link"])
            title_key = (
                normalize_text(record["employer_name"]),
                normalize_text(record["job_title"]),
            )
            if (
                jid in known_ids
                or jid in batch_ids
                or (canon and (canon in known_urls or canon in batch_urls))
                or title_key in known_titles
            ):
                stats["deduped"] += 1
                continue

            batch_ids.add(jid)
            if canon:
                batch_urls.add(canon)
            if track == "online":
                online_new.append(record)
            else:
                in_person_new.append(record)

    if stats["queries_ok"] == 0:
        raise RuntimeError("All JSearch API discovery requests failed.")

    selected_online = online_new[:MAX_JOBS_PER_TRACK]
    selected_in_person = in_person_new[:MAX_JOBS_PER_TRACK]
    selected = (selected_online + selected_in_person)[:MAX_JOBS_FOR_EVAL]
    stats["selected_online"] = len(selected_online)
    stats["selected_in_person"] = len(selected_in_person)
    return selected, stats


def evaluate_jobs_with_gemini(
    client: Any,
    model: str,
    candidates: list[dict[str, Any]],
    today_iso: str,
    thinking_level: str | None = None,
    max_attempts: int = MAX_SCOUT_ATTEMPTS,
    backoff_seconds: int = RETRY_BACKOFF_SECONDS,
) -> list[dict[str, Any]]:
    """Evaluate all net-new JSearch jobs in ONE plain Interactions API call (no tools)."""
    system_instruction = load_system_instruction("job-scout.md")
    candidate_profile = load_candidate_profile()
    effective_thinking_level = (thinking_level or "").strip().lower() or get_thinking_level()

    prompt = (
        f"Today's date in Dubai (UTC+4) is {today_iso}.\n"
        "Evaluate every real JSearch job record below honestly against the candidate profile.\n"
        "- Return exactly one evaluation entry per input job, preserving the exact `job_id` and `track`.\n"
        "- Judge eligibility (`apply`, `stretch`, or `skip`) and score (0-100) strictly against "
        "the candidate's unaided strengths, AI-assisted capabilities, honest limits, degree status, "
        "UAE/Dubai eligibility, and university schedule.\n"
        "- Do NOT invent URLs, employers, or pay details not supported by the provided JSON.\n\n"
        f"=== CANDIDATE PROFILE ===\n{candidate_profile}\n\n"
        f"=== JSEARCH JOB RECORDS ({len(candidates)}) ===\n"
        f"{json.dumps(candidates, ensure_ascii=False, indent=2)}\n\n"
        "Return ONLY valid JSON matching the required schema."
    )

    last_error: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            interaction = client.interactions.create(
                model=model,
                system_instruction=system_instruction,
                input=prompt,
                generation_config={"thinking_level": effective_thinking_level},
                response_format={
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": JOB_EVALUATION_SCHEMA,
                },
                store=False,
            )
            payload = parse_json_payload(getattr(interaction, "output_text", "") or "")
            items = payload.get("evaluations")
            if not isinstance(items, list):
                raise ValueError("Expected `evaluations` list in JSON response.")
            return items
        except Exception as exc:
            last_error = exc
            if attempt < max_attempts:
                print(
                    f"[warn] Job evaluator attempt {attempt}/{max_attempts} failed ({exc}); "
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
    jsearch_api_key: str,
    existing_jobs: list[dict[str, Any]],
    seen_job_ids: list[str],
    today_iso: str,
    thinking_level: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    """Discover real jobs via JSearch v2 and evaluate them in one plain Gemini call."""
    candidates, stats = discover_jsearch_jobs(
        api_key=jsearch_api_key,
        existing_jobs=existing_jobs,
        seen_job_ids=seen_job_ids,
    )
    if not candidates:
        print(
            f"[jobs] JSearch fetched={stats['fetched']}, deduped={stats['deduped']}; "
            "no net-new jobs to evaluate.",
            flush=True,
        )
        return [], [], stats

    print(
        f"[jobs] Evaluating {len(candidates)} net-new JSearch job(s) "
        f"(online={stats['selected_online']}, in_person={stats['selected_in_person']}) "
        f"with {model} (plain, thinking={thinking_level or get_thinking_level()})...",
        flush=True,
    )
    evaluations = evaluate_jobs_with_gemini(
        client=client,
        model=model,
        candidates=candidates,
        today_iso=today_iso,
        thinking_level=thinking_level,
    )
    return candidates, evaluations, stats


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
        candidate_profile = load_candidate_profile()
        print(
            f"[dry-run] OK | model={args.model} | thinking_level={thinking_level} | "
            f"timeout_ms={timeout_ms} | max_attempts={MAX_SCOUT_ATTEMPTS} | "
            f"min_alert_score={min_score} | jsearch_queries={len(JSEARCH_QUERIES)} | "
            f"candidate-profile={len(candidate_profile)} chars | "
            f"job-scout={len(job_inst)} chars | room-scout={len(room_inst)} chars | "
            f"existing jobs={len(state['jobs'])}, rooms={len(state['rooms'])}, "
            f"seen_job_ids={len(state['seen_job_ids'])}",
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
                    "title": "Remote Junior AI Prompt & Automation Evaluator (Sample)",
                    "company": "Dubai Tech Studio",
                    "track": "online",
                    "eligibility": "apply",
                    "pay_aed": "2,200 AED/month",
                    "pay_cadence": "weekly",
                    "schedule": "Remote flexible ~15h/wk",
                    "url": "https://example.com/dubai-ai-eval-role",
                    "score": 90,
                    "red_flags": [],
                },
                {
                    "title": "Weekend Events & Registration Support Staff (Sample)",
                    "company": "DWTC Events Team",
                    "track": "in_person",
                    "eligibility": "apply",
                    "pay_aed": "350 AED/shift",
                    "pay_cadence": "per-event",
                    "schedule": "Weekends near World Trade Centre Metro",
                    "url": "https://example.com/dubai-events-staff",
                    "score": 86,
                    "red_flags": [],
                },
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
            jsearch_api_key = os.environ.get("JSEARCH_API_KEY", "").strip()
            if not jsearch_api_key:
                raise RuntimeError("JSEARCH_API_KEY environment variable is not set.")
            print(
                f"[jobs] Running Job Scout via JSearch ({len(JSEARCH_QUERIES)} queries) + "
                f"plain {args.model} evaluator (thinking={thinking_level}, "
                f"timeout={timeout_ms // 1000}s)...",
                flush=True,
            )
            candidates, evaluations, jstats = run_job_scout(
                client=client,
                model=args.model,
                jsearch_api_key=jsearch_api_key,
                existing_jobs=state["jobs"],
                seen_job_ids=state["seen_job_ids"],
                today_iso=today_iso,
                thinking_level=thinking_level,
            )
            if candidates:
                (
                    state["jobs"],
                    net_new_jobs,
                    state["seen_job_ids"],
                    verdict_counts,
                ) = merge_evaluated_jobs(
                    state["jobs"],
                    state["seen_job_ids"],
                    candidates,
                    evaluations,
                    today_iso,
                )
                print(
                    f"[jobs] Done: fetched={jstats['fetched']}, evaluated={len(candidates)}, "
                    f"apply={verdict_counts['apply']}, stretch={verdict_counts['stretch']}, "
                    f"skip={verdict_counts['skip']}, added={len(net_new_jobs)}, "
                    f"total_jobs={len(state['jobs'])}, seen_job_ids={len(state['seen_job_ids'])}",
                    flush=True,
                )
            else:
                print(
                    f"[jobs] Done: fetched={jstats['fetched']}, evaluated=0, added=0, "
                    f"total_jobs={len(state['jobs'])}, seen_job_ids={len(state['seen_job_ids'])}",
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
