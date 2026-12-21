#!/usr/bin/env python3
"""process_intents.py — Intent-capture pipeline for journalLinker.

Reads a daily note, gates actionable intent via a local Ollama model,
packages context, calls an OpenAI model for structured routing output, then delivers
to Pushover / Obsidian intents/ / JSON digest queue.

Also runs a voice wellness/nutrition stage (see nutrition_ledger.py) that extracts
meal|water|craving|want_to_cook|preference captures from `> [!voice]` callouts into
<journal_dir>/wellness/ notes with filterable YAML frontmatter (plus the calorie JSONL
ledger for intake). Wellness stays outside intents/ so llmLibrarian and AnythingLLM
vault sync both index it.

Usage:
    python3 scripts/process_intents.py --file /path/to/2026-04-16.md
    python3 scripts/process_intents.py --file note.md --dry-run
    python3 scripts/process_intents.py --retry
    python3 scripts/process_intents.py --reset-ledger
    python3 scripts/process_intents.py --prune-ledger --older-than 30d

Exit codes (stable contract for shell wrappers):
    0   success or clean skip (has_intent=false, or already delivered)
    10  permanent failure (bad credentials, schema error, corrupt note)
    20  transient gate failure (Ollama down/timeout)
    30  transient routing model failure (rate limit, network timeout)
    40  transient delivery failure (Pushover HTTP error)
    50  partial success (some sinks succeeded, some failed — retry delivery only)

Env vars (from .env or environment):
    SCRIBE_JOURNAL_DIR           journal directory (required)
    INTENT_GATE_MODEL            Ollama gate model (default: qwen2.5:14b)
    INTENT_GATE_STYLE            auto|phi4|qwen25 (default: auto)
    INTENT_ROUTING_MODEL         OpenAI model ID (default: gpt-4o-mini)
    INTENT_NUTRITION_MODEL       Ollama model for voice nutrition extract
                                 (default: INTENT_GATE_MODEL)
    INTENT_NUTRITION_LOOKUP_MODEL
                                 OpenAI model for branded nutrition lookup
                                 (default: gpt-4o-mini)
    INTENT_CORTEX_DIR            Obsidian intent-note write target (default: <journal_dir>/intents)
    INTENT_WELLNESS_DIR          Voice wellness note target
                                 (default: <journal_dir>/wellness; not under intents/)
    INTENT_WATER_BOTTLE_ML       Default water-bottle size in ml when the speaker
                                 says "a water bottle" / "filled up my bottle"
                                 (default: 1000)
    INTENT_STATE_DIR             local state directory
                                 (default: ~/.local/state/journal-linker/intents)
    INTENT_CLAUDE_IN_FLIGHT_TTL  seconds before in-flight entry is treated as stale
                                 (default: 300)
    INTENT_ENRICHMENT_MODE       off|llmlib|mcp (default: llmlib; llmlib uses MCP)
    LLMLIBRARIAN_MCP_HOST        llmLibrarian MCP host (default: 127.0.0.1)
    LLMLIBRARIAN_MCP_PORT        llmLibrarian MCP port (default: 8765)
    LLMLIBRARIAN_MCP_PATH        llmLibrarian MCP path (default: /mcp)
    LLMLIBRARIAN_MCP_TIMEOUT     health/MCP timeout seconds (default: 2)
    LLMLIBRARIAN_MCP_N_RESULTS   retrieval count for enrichment (default: 5)
    LLMLIBRARIAN_MCP_SILO        optional silo slug/name; unset uses unified search
    INTENT_MAX_INTENTS_PER_NOTE  max intents extracted per note (default: 5)
    INTENT_COMMANDS_MODE         off|false|0 disables the wake-word command stage
                                 (unset => on). Recognizes directives like
                                 "Palindrome, pull the 10-K for Ford" and runs
                                 the matching route (see journal_commands.py).
    INTENT_COMMAND_WAKE_WORDS    comma-separated wake words (default: palindrome)
    SEC_EDGAR_USER_AGENT         User-Agent for SEC EDGAR fetches (hot_seat route)
    HOT_SEAT_DIR                 filing download target (default: ~/Documents/hot_seat)
    INTENT_HOTSEAT_AUTOINDEX     on|off (default on). Fallback: index fetched filings via
                                 `pal pull` when the llmLibrarian daemon watcher is NOT
                                 handling hot_seat. Leave OFF when the watcher is healthy
                                 (it is the single MCP writer; pal pull would fight its lock).
    HOT_SEAT_PAL_BIN             path to llmLibrarian `pal` CLI (default: auto-detect)
    INTENT_HOTSEAT_INDEX_RETRIES lock-contention retries for auto-index (default: 5)
    INTENT_HOTSEAT_INDEX_BACKOFF seconds between auto-index retries (default: 20)
    INTENT_DIGEST_MODE           off|false|0 disables appending intent_digest_queue.jsonl (unset => on, legacy).
    INTENT_FEEDBACK_MODE         off|false|0 disables scheduling Telegram feedback check-ins (unset => on).
    INTENT_FEEDBACK_DELAY_TODAY  seconds before feedback prompt fires for today/immediate urgency (default: 21600 = 6h)
    INTENT_FEEDBACK_DELAY_SOON   seconds before feedback prompt fires for soon urgency (default: 86400 = 24h)
    INTENT_PUSHOVER_URGENCIES    comma-separated urgencies that may trigger Pushover (default: immediate,today,soon).
                                 Set e.g. immediate,today to skip Pushover for urgency=soon.
                                 Set off|none|false to silence Pushover for ALL intents
                                 (still tracked to cortex). The wake-word command route
                                 notifies via a separate path and is unaffected.
    OPENAI_API_KEY               OpenAI API key (required for routing calls)
    SCRIBE_PUSHOVER_APP_TOKEN    Pushover app token (or PUSHOVER_TOKEN)
    SCRIBE_PUSHOVER_USER_KEY     Pushover user key  (or PUSHOVER_KEY)
    SCRIBE_PUSHOVER_DEVICE       optional device name
    SCRIBE_PUSHOVER_PRIORITY     Pushover priority, default 0
    SCRIBE_PUSHOVER_SERVER       Pushover API base URL
    TELEGRAM_BOT_TOKEN           Telegram bot token (for feedback sender)
    TELEGRAM_CHAT_ID             Telegram chat ID (for feedback sender)
"""

import argparse
import asyncio
import contextlib
import hashlib
import json
import os
import re
import sys
from dataclasses import asdict, dataclass
import tempfile
import time as _time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

EXIT_SUCCESS = 0
EXIT_PERMANENT = 10
EXIT_GATE_TRANSIENT = 20
EXIT_CLAUDE_TRANSIENT = 30
EXIT_DELIVERY_TRANSIENT = 40
EXIT_PARTIAL = 50


@dataclass
class RunSummary:
    source_file: str = ""
    intents_gated: int = 0
    intents_delivered: int = 0
    intents_suppressed: int = 0
    intents_failed: int = 0
    retry_queue_in: int = 0
    retry_queue_out: int = 0
    commands_executed: int = 0
    commands_failed: int = 0
    commands_needs_confirmation: int = 0
    nutrition_logged: int = 0
    wellness_notes: int = 0
    nutrition_failed: int = 0

    def to_payload(self) -> dict:
        return {k: v for k, v in asdict(self).items()}


def _finalize_run(exit_code: int, summary: RunSummary) -> int:
    from journal_linker_telemetry import maybe_write_job_payload

    payload = summary.to_payload()
    payload["worst_exit_code"] = int(exit_code)
    maybe_write_job_payload(**payload)
    return exit_code


DEFAULT_GATE_MODEL = "qwen2.5:14b"
DEFAULT_GATE_STYLE = "auto"
DEFAULT_ROUTING_MODEL = "gpt-4o-mini"
DEFAULT_IN_FLIGHT_TTL = 300  # seconds
DEFAULT_MAX_INTENTS = 5
DEFAULT_PUSHOVER_SERVER = "https://api.pushover.net"
DEFAULT_PUSHOVER_PRIORITY = "0"
DEFAULT_ENRICHMENT_MODE = "llmlib"
DEFAULT_LLMLIBRARIAN_MCP_HOST = "127.0.0.1"
DEFAULT_LLMLIBRARIAN_MCP_PORT = "8765"
DEFAULT_LLMLIBRARIAN_MCP_PATH = "/mcp"
DEFAULT_LLMLIBRARIAN_MCP_TIMEOUT = 2.0
DEFAULT_LLMLIBRARIAN_MCP_N_RESULTS = 5
DEFAULT_LOCAL_CORTEX_HITS = 3
INTENT_IDEMPOTENCY_VERSION = "4"
KEEP_ALIVE = "5m"

LEDGER_FILENAME = "intent_delivery_ledger.jsonl"
RUN_HISTORY_FILENAME = "intent_run_history.jsonl"
RETRY_QUEUE_FILENAME = "intent_retry_queue.jsonl"
DIGEST_QUEUE_FILENAME = "intent_digest_queue.jsonl"
FEEDBACK_QUEUE_FILENAME = "intent_feedback_queue.jsonl"
ACTION_QUEUE_FILENAME = "intent_action_queue.jsonl"
COMMAND_LEDGER_FILENAME = "intent_command_ledger.jsonl"
VOICE_ANOMALY_LOG_FILENAME = "voice_anomalies.jsonl"
CONSENT_FILENAME = "intent_consent.json"
GENERATED_RUN_LOG_RE = re.compile(
    r"^(?:intent|intent-retry|voice-retry)-\d{8}-\d{6}-\d+\.log$"
)


# ---------------------------------------------------------------------------
# Environment loader (mirrors existing scripts)
# ---------------------------------------------------------------------------

def load_local_env(path: Path) -> None:
    if not path.exists():
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except Exception:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key or key in os.environ:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        os.environ[key] = value


def bootstrap_env(repo_root: Path) -> None:
    """Load shared JournalLinker environment config before resolving defaults."""
    repo_root_str = str(repo_root)
    if repo_root_str not in sys.path:
        sys.path.insert(0, repo_root_str)
    try:
        from journal_linker_env import bootstrap_journal_linker_env
    except Exception:
        load_local_env(repo_root / ".env")
        return
    bootstrap_journal_linker_env(repo_root=repo_root)


# ---------------------------------------------------------------------------
# Tiny helpers (inlined to keep this script self-contained)
# ---------------------------------------------------------------------------

def _strip_think(text: str) -> str:
    return re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()


def _extract_json_obj(text: str) -> dict:
    cleaned = _strip_think(text)
    decoder = json.JSONDecoder()
    for i, ch in enumerate(cleaned):
        if ch != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(cleaned[i:])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    raise ValueError(f"No valid JSON object found in model output: {cleaned[:200]!r}")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _log(tag: str, msg: str) -> None:
    print(f"[{tag}] {msg}", file=sys.stderr)


# ---------------------------------------------------------------------------
# State directory
# ---------------------------------------------------------------------------

def get_state_dir() -> Path:
    raw = os.getenv("INTENT_STATE_DIR", "").strip()
    if raw:
        d = Path(raw).expanduser()
    else:
        d = Path.home() / ".local" / "state" / "journal-linker" / "intents"
    d.mkdir(parents=True, exist_ok=True)
    return d


# ---------------------------------------------------------------------------
# Gate: prompt templates + Ollama call
# ---------------------------------------------------------------------------

def _infer_gate_style(model_name: str) -> str:
    lname = model_name.lower()
    if "qwen" in lname:
        return "qwen25"
    return "phi4"


_GATE_FOOD_EXCLUSION = (
    "Food/water logging is handled by a separate wellness stage — do NOT extract intents for: "
    "meals or snacks the author already ate or drank, water intake (\"one glass\", \"water bottle\"), "
    "cravings, \"I want [food]\" wishes, \"add X to today's log\" / \"add X to my log\", "
    "or invented reminders like \"drink more water\". "
    "Only keep food-related intents when the author explicitly asks for a reminder/task "
    "(e.g. \"remind me to pick up eggs\", \"need to grab basmati rice\")."
)


def _build_gate_prompt_phi4(text_excerpt: str) -> str:
    return (
        "You are a concise intent extractor. "
        "Read the following journal excerpt and extract ALL actionable intents: "
        "concrete tasks, commitments, reminders, or plans the author intends to act on. "
        "Do not extract items that the author says are already handled, already in another reminder system, "
        "or mentioned only as praise/retrospective narration. "
        f"{_GATE_FOOD_EXCLUSION}\n\n"
        "Excerpt:\n"
        "---\n"
        f"{text_excerpt}\n"
        "---\n\n"
        "Respond with JSON only, no extra text. Return an empty list if nothing actionable is found.\n"
        "Use category for note organization and intent_class for downstream behavior.\n"
        "Valid intent_class values: task_intent, purchase_intent, latent_interest.\n"
        '{"intents": [{"intent_raw": "<short phrase>", "category": "<task|reminder|commitment|plan>", "intent_class": "<task_intent|purchase_intent|latent_interest>"}]}'
    )


def _build_gate_prompt_qwen25(text_excerpt: str) -> str:
    return (
        "<|im_start|>system\n"
        "You are an intent extractor for personal journal notes. "
        "Extract ALL actionable intents (tasks, reminders, commitments, plans). "
        "Do not extract already-completed items, reminders the author says another system already handles, "
        "or retrospective praise/observations with no remaining action. "
        f"{_GATE_FOOD_EXCLUSION} "
        "Also classify the downstream intent class. "
        "Output only a JSON object — no markdown fences, no extra text.\n"
        'Schema: {"intents": [{"intent_raw": string, "category": string, "intent_class": string}]}\n'
        "Valid categories: task, reminder, commitment, plan\n"
        "Valid intent_class: task_intent, purchase_intent, latent_interest\n"
        "Return an empty intents list if nothing actionable is found.\n"
        "<|im_end|>\n"
        "<|im_start|>user\n"
        "Extract all actionable intents from this journal excerpt:\n\n"
        f"{text_excerpt}\n"
        "<|im_end|>\n"
        "<|im_start|>assistant\n"
    )


def build_gate_prompt(text_excerpt: str, style: str) -> str:
    if style == "qwen25":
        return _build_gate_prompt_qwen25(text_excerpt)
    return _build_gate_prompt_phi4(text_excerpt)


def resolve_gate_style(model_name: str) -> str:
    raw = os.getenv("INTENT_GATE_STYLE", DEFAULT_GATE_STYLE).strip().lower()
    if raw in ("phi4", "qwen25"):
        return raw
    return _infer_gate_style(model_name)


def _normalize_intent_text(text: str) -> str:
    lowered = str(text or "").strip().lower()
    lowered = re.sub(r"^did you\s+", "", lowered)
    lowered = re.sub(r"[^\w\s]+", " ", lowered)
    return re.sub(r"\s+", " ", lowered).strip()


def _suppression_patterns_match(pattern_norm: str, norm_intent: str) -> bool:
    if not pattern_norm or not norm_intent:
        return False
    if pattern_norm in norm_intent or norm_intent in pattern_norm:
        return True
    pattern_terms = {term for term in pattern_norm.split() if len(term) >= 4}
    intent_terms = {term for term in norm_intent.split() if len(term) >= 4}
    if not pattern_terms or not intent_terms:
        return False
    overlap = pattern_terms & intent_terms
    return len(overlap) >= 2


def _paragraph_chunks(note_text: str, max_chars: int = 2000, top_n: int = 3) -> list[str]:
    body = re.sub(r"^---\n.*?\n---\n", "", note_text, flags=re.DOTALL).strip()
    if not body:
        return []
    raw_parts = [p.strip() for p in re.split(r"\n\s*\n+", body) if p.strip()]
    parts: list[str] = []
    for part in raw_parts:
        if len(part) <= max_chars:
            parts.append(part)
            continue
        # Fall back to sentence-ish segmentation for very long paragraphs.
        sents = re.split(r"(?<=[.!?])\s+", part)
        buff = ""
        for sent in sents:
            sent = sent.strip()
            if not sent:
                continue
            candidate = f"{buff} {sent}".strip() if buff else sent
            if len(candidate) <= max_chars:
                buff = candidate
                continue
            if buff:
                parts.append(buff)
            buff = sent[:max_chars].strip()
        if buff:
            parts.append(buff)
    if not parts:
        return []

    cue_re = re.compile(
        r"\b(need to|should|must|remember|remind|buy|order|schedule|call|email|book|plan|tomorrow|today|by\s+\w+)\b",
        re.IGNORECASE,
    )

    scored: list[tuple[int, int, str]] = []
    for idx, part in enumerate(parts):
        score = 0
        score += min(5, len(cue_re.findall(part)))
        score += 2 if any(ch in part for ch in ("[ ]", "TODO", "- [")) else 0
        score += 1 if len(part) > 300 else 0
        scored.append((score, idx, part[:max_chars]))

    scored.sort(key=lambda row: (row[0], row[1]), reverse=True)
    best = [text for _, _, text in scored[:max(1, top_n)]]
    return best


def _dedupe_intents(intents: list[dict]) -> list[dict]:
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for item in intents:
        intent_raw = str(item.get("intent_raw", "")).strip()
        category = str(item.get("category", "none")).strip().lower()
        norm = _normalize_intent_text(intent_raw)
        if not norm:
            continue
        key = (norm, category)
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    max_n = int(os.getenv("INTENT_MAX_INTENTS_PER_NOTE", str(DEFAULT_MAX_INTENTS)))
    return out[:max_n]


_FOOD_LOG_INTENT_RE = re.compile(
    r"\b("
    r"drink\s+more\s+water|water\s+bottle|glass\s+of\s+water|"
    r"add\s+.+\s+to\s+(?:my\s+|today'?s?\s+|the\s+)?log|"
    r"log\s+(?:a\s+)?(?:protein\s+bar|meal|snack|water)|"
    r"crav(?:e|es|ing)|"
    r"(?:had|ate|drank)\s+"
    r")\b",
    re.I,
)
_EXPLICIT_REMINDER_RE = re.compile(
    r"\b(remind\s+me|need\s+to\s+(?:grab|buy|pick\s+up|get)|pick\s+up|buy|order|schedule)\b",
    re.I,
)


def is_food_logging_intent(intent_raw: str, source_text: str = "") -> bool:
    """True when the gate invented a food/water log task (wellness handles these)."""
    raw = str(intent_raw or "").strip()
    if not raw:
        return False
    if _EXPLICIT_REMINDER_RE.search(raw) or _EXPLICIT_REMINDER_RE.search(source_text or ""):
        # Keep purchase/reminder language even if food words appear.
        if re.search(r"\b(buy|grab|pick\s+up|order|remind)\b", raw, re.I):
            return False
    if _FOOD_LOG_INTENT_RE.search(raw):
        return True
    # Pure water-habit inventions from short water utterances.
    if re.search(r"\bwater\b", raw, re.I) and not _EXPLICIT_REMINDER_RE.search(raw):
        if re.search(r"\b(drink|hydrate|bottle|glass)\b", raw, re.I):
            return True
    return False


def filter_food_logging_intents(intents: list[dict], source_text: str = "") -> list[dict]:
    """Drop gate intents that belong to the wellness/nutrition stage."""
    kept: list[dict] = []
    for item in intents:
        if is_food_logging_intent(str(item.get("intent_raw") or ""), source_text):
            _log("gate", f"dropped food-log intent: {item.get('intent_raw')}")
            continue
        kept.append(item)
    return kept


def _parse_gate_model_text(raw_content: str) -> list[dict]:
    """Parse gate model text; empty / non-JSON replies become no intents (not errors)."""
    cleaned = _strip_think(raw_content or "").strip()
    if not cleaned:
        return []
    # Bare empty array is a valid "nothing actionable" reply.
    if cleaned in {"[]", "{}", '{"intents":[]}', '{"intents": []}'}:
        return []
    try:
        gate_output = _extract_json_obj(cleaned)
    except ValueError:
        # Some models emit a top-level list of intent objects.
        decoder = json.JSONDecoder()
        for i, ch in enumerate(cleaned):
            if ch != "[":
                continue
            try:
                obj, _ = decoder.raw_decode(cleaned[i:])
                if isinstance(obj, list):
                    return _parse_gate_output({"intents": obj})
            except json.JSONDecodeError:
                continue
        _log("gate", f"unparseable gate output (treating as no intents): {cleaned[:160]!r}")
        return []
    return _parse_gate_output(gate_output)


def call_gate(note_text: str, model: str, style: str, num_ctx: int = 4096) -> list[dict]:
    """Run the gate model via Ollama. Returns a list of {intent_raw, category} dicts."""
    try:
        import ollama  # type: ignore
    except ImportError:
        raise RuntimeError(
            "The 'ollama' Python package is required for intent gate. "
            "Install it with: pip install ollama"
        )

    chunks = _paragraph_chunks(note_text, max_chars=2000, top_n=3)
    if not chunks:
        chunks = [note_text[:2000].strip()]
    merged: list[dict] = []
    hard_errors: list[BaseException] = []
    for idx, excerpt in enumerate(chunks):
        prompt = build_gate_prompt(excerpt, style)
        _log("gate", f"calling model={model} style={style} chunk={idx + 1}/{len(chunks)}")
        try:
            response = ollama.chat(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                options={"temperature": 0.0, "num_ctx": num_ctx},
                keep_alive=KEEP_ALIVE,
            )
            raw_content = response["message"]["content"]
            # Unparseable model prose → no intents for this chunk (not a hard failure).
            merged.extend(_parse_gate_model_text(raw_content))
        except Exception as exc:
            hard_errors.append(exc)
            _log("gate", f"chunk {idx + 1} failed: {exc}")
    if hard_errors and not merged:
        # Ollama down / transport errors must still surface as gate-transient.
        raise hard_errors[0]
    return filter_food_logging_intents(_dedupe_intents(merged), note_text)


_VALID_CATEGORIES = {"task", "reminder", "commitment", "plan", "none"}
_VALID_INTENT_CLASSES = {"task_intent", "purchase_intent", "latent_interest", "none"}
_VALID_ACTIONS = {
    "notification",
    "note_capture",
    "digest_capture",
    "future_action_search_enqueue",
}


def _fallback_intent_class(category: str) -> str:
    if category in {"task", "reminder", "commitment", "plan"}:
        return "task_intent"
    return "none"


def _parse_gate_output(data: dict) -> list[dict]:
    """Parse gate model output into a validated list of intent dicts."""
    raw_list = data.get("intents", [])
    if not isinstance(raw_list, list):
        raw_list = []
    max_n = int(os.getenv("INTENT_MAX_INTENTS_PER_NOTE", str(DEFAULT_MAX_INTENTS)))
    valid: list[dict] = []
    for item in raw_list[:max_n]:
        if not isinstance(item, dict):
            continue
        intent_raw = str(item.get("intent_raw", "")).strip()
        category = str(item.get("category", "none")).strip().lower()
        if category not in _VALID_CATEGORIES:
            category = "none"
        intent_class = str(item.get("intent_class", "")).strip().lower()
        if not intent_class:
            intent_class = _fallback_intent_class(category)
        if intent_class not in _VALID_INTENT_CLASSES:
            intent_class = "none"
        if intent_raw:
            valid.append({
                "intent_raw": intent_raw,
                "category": category,
                "intent_class": intent_class,
            })
    return valid


# ---------------------------------------------------------------------------
# Context extraction from note
# ---------------------------------------------------------------------------

def extract_surrounding_context(note_text: str, intent_raw: str, window_chars: int = 600) -> str:
    """Return text around the first occurrence of intent_raw, or a centered excerpt."""
    if intent_raw and intent_raw in note_text:
        idx = note_text.index(intent_raw)
        start = max(0, idx - window_chars // 2)
        end = min(len(note_text), idx + len(intent_raw) + window_chars // 2)
        return note_text[start:end].strip()
    # Fallback: strip frontmatter and return middle portion
    body = re.sub(r"^---\n.*?\n---\n", "", note_text, flags=re.DOTALL).strip()
    return body[:window_chars].strip()


def infer_journal_timestamp(source_path: Path) -> str:
    """Derive ISO timestamp from note filename (YYYY-MM-DD.md) or mtime."""
    stem = source_path.stem
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", stem):
        return f"{stem}T00:00:00"
    mtime = source_path.stat().st_mtime
    return datetime.fromtimestamp(mtime).strftime("%Y-%m-%dT%H:%M:%S")


# ---------------------------------------------------------------------------
# Idempotency key
# ---------------------------------------------------------------------------

def normalize_intent_raw(intent_raw: str) -> str:
    """Lowercase alphanumeric words joined by single spaces.

    The local gate re-extracts the same intent with drifting punctuation,
    casing and length ("Call the dentist." vs "call the dentist"), so keys
    and matches are built on this form, never on the raw string.
    """
    return " ".join(re.findall(r"[a-z0-9]+", (intent_raw or "").lower()))


def intents_equivalent(a: str, b: str) -> bool:
    """True when one normalized phrase appears whole-word inside the other.

    A note saved repeatedly while being written makes the gate emit growing
    spans of one sentence ("call the dentist" ->
    "call the dentist about the cleaning"); those are one intent.
    """
    na, nb = normalize_intent_raw(a), normalize_intent_raw(b)
    if not na or not nb:
        return False
    short, long_ = sorted((na, nb), key=len)
    return f" {short} " in f" {long_} "


def compute_idempotency_key(
    source_path: Path,
    source_date: str,
    intent_raw: str,
    category: str = "",
    gate_model: str = "",
    gate_style: str = "",
    intent_class: str = "task_intent",
) -> str:
    """Return lowercase hex SHA-256 of (source entry, normalized intent).

    v4: category, intent_class and gate model/style are NOT part of the key.
    The gate flips category/class between runs for the same sentence, and
    each flip used to mint a new key -> a new cortex note. The extra
    parameters stay in the signature for callers; they are ignored.
    Near-identical spans are folded onto an existing key separately by
    ``find_equivalent_ledger_key``.
    """
    fingerprint = "\n".join([
        f"intent_idempotency_version={INTENT_IDEMPOTENCY_VERSION}",
        f"source_path={source_path.expanduser().resolve().as_posix()}",
        f"source_date={source_date}",
        f"intent_norm={normalize_intent_raw(intent_raw)}",
    ])
    return hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()


def find_equivalent_ledger_key(
    ledger: dict,
    source_path: Path,
    intent_raw: str,
) -> str | None:
    """Return the key of a prior ledger row for the same intent, if any.

    Same intent = same resolved source note and ``intents_equivalent`` raw
    text, regardless of category/intent_class or key version. Prefers a row
    whose routing already succeeded so a re-fire reuses it instead of
    routing (and writing a note) again.
    """
    want = source_path.expanduser().resolve().as_posix()
    matches: list[tuple[int, str]] = []
    for key, rec in ledger.items():
        sp = rec.get("source_path") or ""
        if not sp:
            continue
        try:
            sp_norm = Path(sp).expanduser().resolve().as_posix()
        except Exception:
            sp_norm = sp
        if sp_norm != want:
            continue
        seen_raws = [rec.get("intent_raw") or ""] + list(rec.get("intent_raw_aliases") or [])
        if not any(intents_equivalent(r, intent_raw) for r in seen_raws):
            continue
        rank = 0 if rec.get("claude_status") == "succeeded" else 1
        matches.append((rank, key))
    if not matches:
        return None
    matches.sort(key=lambda m: m[0])
    return matches[0][1]


def build_envelope(
    source_path: Path,
    journal_timestamp: str,
    source_stat_str: str,
    intent_raw: str,
    category: str,
    enrichment_mode: str,
    intent_class: str = "task_intent",
    note_text: str | None = None,
) -> dict:
    """Build the context envelope for a single intent."""
    text = note_text if note_text is not None else source_path.read_text(encoding="utf-8")
    surrounding = extract_surrounding_context(text, intent_raw)
    envelope: dict = {
        "intent_raw": intent_raw,
        "surrounding_context": surrounding,
        "inferred_category": category,
        "intent_class": intent_class,
        "timestamp": journal_timestamp,
        "source_file": source_path.expanduser().resolve().as_posix(),
        "source_stat": source_stat_str,
        "enrichment_mode": enrichment_mode,
        "prompt_version": "2",
    }
    return envelope


# ---------------------------------------------------------------------------
# llmLibrarian enrichment (best-effort, MCP-over-HTTP)
# ---------------------------------------------------------------------------

def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except Exception:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except Exception:
        return default


def _llmlibrarian_mcp_base_url() -> str:
    host = os.getenv("LLMLIBRARIAN_MCP_HOST", DEFAULT_LLMLIBRARIAN_MCP_HOST).strip()
    port = os.getenv("LLMLIBRARIAN_MCP_PORT", DEFAULT_LLMLIBRARIAN_MCP_PORT).strip()
    return f"http://{host}:{port}"


def _llmlibrarian_mcp_endpoint() -> str:
    path = os.getenv("LLMLIBRARIAN_MCP_PATH", DEFAULT_LLMLIBRARIAN_MCP_PATH).strip()
    if not path.startswith("/"):
        path = f"/{path}"
    return f"{_llmlibrarian_mcp_base_url()}{path}"


def _llmlibrarian_health_check(timeout: float | None = None) -> tuple[bool, str]:
    """Return (ok, detail) for the llmLibrarian HTTP liveness endpoint."""
    timeout = timeout if timeout is not None else _env_float(
        "LLMLIBRARIAN_MCP_TIMEOUT",
        DEFAULT_LLMLIBRARIAN_MCP_TIMEOUT,
    )
    url = f"{_llmlibrarian_mcp_base_url()}/healthz"
    try:
        request = urllib.request.Request(url, method="GET")
        with contextlib.closing(urllib.request.urlopen(request, timeout=timeout)) as resp:
            status = getattr(resp, "status", resp.getcode())
            if 200 <= int(status) < 300:
                return True, "ok"
            return False, f"healthz returned HTTP {status}"
    except Exception as exc:
        return False, f"healthz failed: {exc}"


def _mcp_tool_payload(tool_result: object) -> dict:
    """Extract the JSON dict payload from an MCP CallToolResult."""
    structured = getattr(tool_result, "structuredContent", None)
    if isinstance(structured, dict):
        return structured

    content = getattr(tool_result, "content", None)
    if isinstance(content, dict):
        return content
    if content is None:
        return {"error": "MCP response had no content", "chunks": []}

    for item in content:
        if isinstance(item, dict):
            text = item.get("text")
            if text is None and item.get("type") == "json":
                return item
        else:
            text = getattr(item, "text", None)
        if not isinstance(text, str):
            continue
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed

    return {"error": "MCP response content did not contain a JSON object", "chunks": []}


def _resolve_llmlibrarian_silo(list_silos_payload: dict, configured_silo: str) -> str:
    silos = list_silos_payload.get("silos")
    if not isinstance(silos, list):
        raise ValueError("list_silos response did not include silos[]")
    target = configured_silo.strip().lower()
    for row in silos:
        if not isinstance(row, dict):
            continue
        slug = str(row.get("slug", "")).strip()
        candidates = {
            slug,
            str(row.get("name", "")).strip(),
            str(row.get("display_name", "")).strip(),
            str(row.get("displayName", "")).strip(),
        }
        if target in {c.lower() for c in candidates if c}:
            return slug or configured_silo
    raise ValueError(f"configured LLMLIBRARIAN_MCP_SILO not found: {configured_silo}")


@contextlib.asynccontextmanager
async def _open_llmlibrarian_transport(url: str, headers: dict[str, str] | None, timeout: float):
    """Yield (read_stream, write_stream) for the MCP streamable-HTTP transport.

    mcp 2.3 removed `mcp.client.streamable_http.streamablehttp_client` (the
    headers/timeout/sse_read_timeout signature) in favor of
    `streamable_http_client`, which takes an `http_client=` (an httpx2.AsyncClient
    in 2.x, plain httpx.AsyncClient in 1.x) instead. Build that client via
    `create_mcp_http_client`, which mcp's own transport code uses internally in
    both lines, so it always returns the right type. The new name exists in
    1.27+ too, so only genuinely old 1.x installs hit the deprecated fallback.
    """
    try:
        from mcp.client.streamable_http import streamable_http_client as _client_cm  # type: ignore
    except ImportError:
        from mcp.client.streamable_http import streamablehttp_client as _client_cm  # type: ignore[attr-defined]
        async with _client_cm(url, headers=headers, timeout=timeout, sse_read_timeout=timeout) as streams:
            yield streams[0], streams[1]
        return

    from mcp.shared._httpx_utils import create_mcp_http_client  # type: ignore

    http_client = create_mcp_http_client(headers=headers, timeout=timeout)
    async with http_client:
        async with _client_cm(url, http_client=http_client) as streams:
            yield streams[0], streams[1]


async def _query_llmlibrarian_mcp_async(query: str) -> dict:
    from mcp import ClientSession  # type: ignore

    timeout = _env_float("LLMLIBRARIAN_MCP_TIMEOUT", DEFAULT_LLMLIBRARIAN_MCP_TIMEOUT)
    n_results = _env_int("LLMLIBRARIAN_MCP_N_RESULTS", DEFAULT_LLMLIBRARIAN_MCP_N_RESULTS)
    configured_silo = os.getenv("LLMLIBRARIAN_MCP_SILO", "").strip()
    headers: dict[str, str] | None = None
    token = os.getenv("LLMLIBRARIAN_MCP_AUTH_TOKEN", "").strip()
    if token:
        headers = {"Authorization": f"Bearer {token}"}

    async with _open_llmlibrarian_transport(
        _llmlibrarian_mcp_endpoint(), headers, timeout
    ) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()

            list_result = await session.call_tool("list_silos", {"check_staleness": False})
            list_payload = _mcp_tool_payload(list_result)
            if list_payload.get("error"):
                return {"error": f"list_silos failed: {list_payload.get('error')}", "chunks": []}

            silo = _resolve_llmlibrarian_silo(list_payload, configured_silo) if configured_silo else None
            args: dict = {"query": query, "n_results": n_results}
            if silo:
                args["silo"] = silo
            query_result = await session.call_tool("query_personal_knowledge", args)
            payload = _mcp_tool_payload(query_result)
            if not isinstance(payload.get("chunks", []), list):
                payload["chunks"] = []
            return payload


def query_llmlibrarian_mcp(query: str) -> dict:
    """Query llmLibrarian through MCP HTTP. Returns an error payload on failure."""
    ok, detail = _llmlibrarian_health_check()
    if not ok:
        return {"error": detail, "chunks": []}
    try:
        timeout = _env_float("LLMLIBRARIAN_MCP_TIMEOUT", DEFAULT_LLMLIBRARIAN_MCP_TIMEOUT)
        return asyncio.run(asyncio.wait_for(_query_llmlibrarian_mcp_async(query), timeout=timeout + 3.0))
    except asyncio.TimeoutError:
        return {"error": f"MCP query timed out after {timeout:g}s", "chunks": []}
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}", "chunks": []}


def _chunk_title(chunk: dict) -> str:
    return str(
        chunk.get("title")
        or chunk.get("source")
        or chunk.get("silo")
        or ""
    )


def _cortex_root_for_enrichment(envelope: dict) -> Path | None:
    raw = os.getenv("INTENT_CORTEX_DIR", "").strip()
    if raw:
        path = Path(raw).expanduser()
        return path if path.exists() else None
    source_file = str(envelope.get("source_file") or "").strip()
    if not source_file:
        return None
    source_path = Path(source_file).expanduser()
    journal_dir = source_path.parent
    path = journal_dir / "intents"
    return path if path.exists() else None


def _lexical_terms(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+", str(text or "").lower())
    return [w for w in words if len(w) >= 3]


def _search_local_cortex(envelope: dict, max_hits: int = DEFAULT_LOCAL_CORTEX_HITS) -> list[dict]:
    cortex_dir = _cortex_root_for_enrichment(envelope)
    if cortex_dir is None:
        return []
    base_terms = set(_lexical_terms(envelope.get("intent_raw", "")))
    base_terms.update(_lexical_terms(envelope.get("surrounding_context", "")))
    if not base_terms:
        return []

    scored: list[tuple[int, float, str, Path, str]] = []
    for path in cortex_dir.rglob("*.md"):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        doc_terms = _lexical_terms(text)
        if not doc_terms:
            continue
        doc_term_set = set(doc_terms)
        overlap = base_terms & doc_term_set
        if not overlap:
            continue
        density = len(overlap) / max(1, len(base_terms))
        snippet = ""
        lowered = text.lower()
        for term in sorted(overlap, key=len, reverse=True):
            idx = lowered.find(term)
            if idx >= 0:
                start = max(0, idx - 60)
                end = min(len(text), idx + 180)
                snippet = " ".join(text[start:end].split())
                break
        if not snippet:
            snippet = " ".join(text[:180].split())
        rel = path.relative_to(cortex_dir).as_posix()
        scored.append((len(overlap), density, rel, path, snippet[:180]))

    scored.sort(key=lambda row: (-row[0], -row[1], row[2]))
    hits: list[dict] = []
    for overlap_count, density, rel, _path, snippet in scored[:max_hits]:
        hits.append({
            "title": f"intents/{rel}",
            "snippet": snippet,
            "source": "cortex",
            "score": round(density, 2),
            "overlap_terms": overlap_count,
        })
    return hits


def _classify_enrichment_error(detail: str) -> str:
    """Short, stable reason code for the enrichment-failure log line.

    Keeps `[enrich] best-effort enrichment failed` greppable while giving
    automated monitoring (argus journald_unit checks) a field to key on
    instead of free-text diffing.
    """
    low = detail.lower()
    if "healthz" in low:
        return "unreachable"
    if "timed out" in low or "timeout" in low:
        return "timeout"
    if "importerror" in low or "modulenotfounderror" in low or "no attribute" in low:
        return "client_import_error"
    if "list_silos" in low or "llmlibrarian_mcp_silo" in low:
        return "silo_not_found"
    return "mcp_error"


def enrich_envelope(envelope: dict) -> dict:
    """Query llmLibrarian for related hits. Never raises — failure is logged only."""
    intent_raw = envelope.get("intent_raw", "")
    if not intent_raw:
        return envelope
    local_cortex_hits = _search_local_cortex(envelope)
    if local_cortex_hits:
        envelope["related_cortex_hits"] = local_cortex_hits
    result = query_llmlibrarian_mcp(str(intent_raw))
    if result.get("error"):
        detail = str(result.get("error"))
        reason = _classify_enrichment_error(detail)
        _log("enrich", f"best-effort enrichment failed (continuing): reason={reason} detail={detail}")
        envelope["_enrichment_error"] = detail
        envelope["_enrichment_error_reason"] = reason
        if local_cortex_hits:
            envelope["related_silo_hits"] = local_cortex_hits
            envelope["recurrence_signal"] = len(local_cortex_hits) >= 3
        return envelope

    chunks = result.get("chunks") or []
    llmlib_hits = [
        {"title": _chunk_title(c), "snippet": str(c.get("text", ""))[:120]}
        for c in chunks[:3]
        if isinstance(c, dict)
    ]
    seen_titles: set[str] = set()
    hits: list[dict] = []
    for hit in local_cortex_hits + llmlib_hits:
        title = str(hit.get("title", "")).strip()
        if title and title in seen_titles:
            continue
        if title:
            seen_titles.add(title)
        hits.append(hit)
        if len(hits) >= 3:
            break
    envelope["related_silo_hits"] = hits
    envelope["recurrence_signal"] = len(local_cortex_hits) + len(chunks) >= 3
    _log("enrich", f"enriched: {len(hits)} hits, recurrence={envelope['recurrence_signal']}")
    return envelope


# ---------------------------------------------------------------------------
# Claude API call + response validation
# ---------------------------------------------------------------------------

ROUTING_SYSTEM_PROMPT = (
    "You are a structured intent router for a personal journal system. "
    "You receive an intent envelope extracted from a daily note and decide how to route it. "
    "Always respond with valid JSON only — no markdown, no prose.\n"
    "The envelope includes inferred_category for organization and intent_class for behavior. "
    "Supported intent_class values are task_intent, purchase_intent, and latent_interest.\n"
    "Routing discipline (avoid noisy real-time notifications):\n"
    "- Use urgency=low and format=digest for nice-to-remember items, vague ideas, speculative or observational thoughts about the future, or anything without a hard deadline or concrete commitment.\n"
    "- Use urgency=soon only when timing matters within days but it is not worth interrupting the user now; prefer format=note or digest unless it is truly time-sensitive.\n"
    "- Reserve urgency=immediate or today for concrete, time-bound, or high-consequence actions (deadlines, appointments, money, people waiting).\n"
    "- Use format=notification only when a short ping is strictly better than a capturable note.\n"
    "- Use action=notification for immediate actions that should interrupt the user.\n"
    "- Use action=future_action_search_enqueue for purchasable/searchable intent, such as buying, comparing, finding, or researching an item or service.\n"
    "- Use action=digest_capture or note_capture for latent or long-horizon interest; do not notify for latent_interest unless there is an explicit time-bound commitment.\n"
    "- For purchase_intent, prefer future_action_search_enqueue or note_capture over notification unless money, deadline, or another person is waiting today.\n"
    "- Set feedback_prompt to empty string when urgency=low.\n"
    "- When urgency is not low, write feedback_prompt in the same voice and register as the surrounding_context "
    "from the envelope — mirror the user's actual vocabulary, rhythm, and sentence style. The question must "
    "have a binary yes/no answer (user taps Done, Skip, or Later) but should NOT default to 'Did you X?' "
    "unless that is how the user naturally writes. Short, casual, first-person phrasing is preferred over "
    "analytical. Good examples: 'you get those SPDs sorted?', 'ended up renaming that file?', "
    "'commit to the shoe thing?'. Never start with What, How, Why, Which, or Who.\n"
    "Variety (Telegram check-ins): when style_examples exist under feedback_context for this intent_class, "
    "write feedback_prompt so it does not reuse the same opening phrase or sentence skeleton as those examples "
    "(change opener, length, and shape — fragment vs full question vs trailing tag). "
    "Across different intents in one journal batch, avoid converging on one template (for example only "
    "'you get … sorted?' or only 'did you …'). Rotate registers: blunt fragment ('laundry before work tho?'), "
    "soft check-in ('still aiming for that long run?'), playful hypotheticals. "
    "One crisp line is enough; depth accumulates from calibration over time, not from repeating one interrogative mold.\n"
    "Feedback calibration: if feedback_context is present in the envelope, it contains confirmed/rejected "
    "tap counts and style_examples (recent confirmed feedback_prompt phrases) from the user's Telegram "
    "responses, keyed by intent_class. Use this to calibrate routing:\n"
    "- style_examples shows phrasings the user has already responded to positively — use these alongside "
    "surrounding_context as voice calibration for feedback_prompt.\n"
    "- High rejected count relative to confirmed for this intent_class: the user often dismisses these — "
    "prefer lower urgency (soon or low) and digest_capture over notification.\n"
    "- High confirmed count: the user engages with these — normal routing discipline applies.\n"
    "- When rejected >= 3 and rejected > confirmed for this intent_class, avoid urgency=immediate or today "
    "unless the intent has a clear concrete deadline, appointment, or named person waiting.\n"
    "Required output schema:\n"
    '{"urgency": "immediate|today|soon|low", '
    '"format": "notification|note|digest|draft", '
    '"action": "notification|note_capture|digest_capture|future_action_search_enqueue", '
    '"title": "<short title under 80 chars>", '
    '"body": "<1-2 sentence summary>", '
    '"defer_to": "<ISO date or empty string>", '
    '"feedback_prompt": "<binary yes/no question in the user\'s natural voice, or empty string if urgency=low>"}'
)


def _feedback_summary(state_dir: Path) -> dict:
    """Return confirmed/rejected counts + recent confirmed phrase examples per intent_class."""
    path = state_dir / "intent_feedback_learning.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    summary: dict[str, dict] = {}
    for cls, info in data.get("approved", {}).items():
        if cls == "unknown":
            continue
        summary.setdefault(cls, {"confirmed": 0, "rejected": 0})["confirmed"] = int(info.get("count", 0))
        examples = info.get("examples") or []
        phrases = [
            e["phrase"] for e in examples
            if isinstance(e, dict) and e.get("phrase")
        ][-3:]
        if phrases:
            summary[cls]["style_examples"] = phrases
    for cls, info in data.get("suppressed", {}).items():
        if cls == "unknown":
            continue
        summary.setdefault(cls, {"confirmed": 0, "rejected": 0})["rejected"] = int(info.get("count", 0))
    return summary


def _suppression_match(state_dir: Path, intent_class: str, intent_raw: str) -> dict | None:
    norm_intent = _normalize_intent_text(intent_raw)
    if not norm_intent:
        return None
    matches: list[dict] = []

    learning_match = _suppression_match_from_learning(state_dir, intent_class, norm_intent)
    if learning_match:
        matches.append(learning_match)

    ledger_match = _suppression_match_from_ledger(state_dir, intent_class, norm_intent)
    if ledger_match:
        matches.append(ledger_match)

    if not matches:
        return None
    matches.sort(
        key=lambda row: (
            -int(row.get("count", 0)),
            str(row.get("source", "")),
            str(row.get("pattern", "")),
        )
    )
    return matches[0]


def _suppression_match_from_learning(state_dir: Path, intent_class: str, norm_intent: str) -> dict | None:
    path = state_dir / "intent_feedback_learning.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    suppressed = data.get("suppressed", {})
    if not isinstance(suppressed, dict):
        return None
    class_data = suppressed.get(intent_class, {})
    if not isinstance(class_data, dict):
        return None
    patterns = class_data.get("patterns", {})
    if not isinstance(patterns, dict):
        return None
    for pattern, meta in patterns.items():
        pattern_norm = _normalize_intent_text(pattern)
        if len(pattern_norm) < 6:
            continue
        if _suppression_patterns_match(pattern_norm, norm_intent):
            md = meta if isinstance(meta, dict) else {}
            return {
                "pattern": pattern_norm,
                "count": int(md.get("count", 0)),
                "first_seen": str(md.get("first_seen", "")),
                "last_seen": str(md.get("last_seen", "")),
                "sample_phrase": str(md.get("sample_phrase", "")),
                "source": "feedback_learning",
            }
    return None


def _suppression_match_from_ledger(state_dir: Path, intent_class: str, norm_intent: str) -> dict | None:
    suppressive_signals = {"rejected", "cortex_deleted", "expired_silence", "expired_defer_limit"}
    patterns: dict[str, dict] = {}
    for record in load_ledger(state_dir).values():
        if str(record.get("intent_class") or "") != intent_class:
            continue
        signal = str(record.get("feedback_signal") or "").strip().lower()
        if signal not in suppressive_signals:
            continue
        sample = str(record.get("intent_raw") or record.get("title") or "").strip()
        pattern_norm = _normalize_intent_text(sample)
        if len(pattern_norm) < 6:
            continue
        existing = patterns.get(pattern_norm) or {
            "count": 0,
            "first_seen": "",
            "last_seen": "",
            "sample_phrase": sample[:200],
            "signal": signal,
        }
        existing["count"] = int(existing.get("count", 0)) + 1
        seen_at = str(record.get("feedback_received_at") or record.get("updated_at") or record.get("created_at") or "")
        if seen_at and (not existing.get("first_seen") or seen_at < str(existing.get("first_seen"))):
            existing["first_seen"] = seen_at
        if seen_at and seen_at > str(existing.get("last_seen") or ""):
            existing["last_seen"] = seen_at
        patterns[pattern_norm] = existing

    matches: list[dict] = []
    for pattern_norm, meta in patterns.items():
        if _suppression_patterns_match(pattern_norm, norm_intent):
            matches.append({
                "pattern": pattern_norm,
                "count": int(meta.get("count", 0)),
                "first_seen": str(meta.get("first_seen", "")),
                "last_seen": str(meta.get("last_seen", "")),
                "sample_phrase": str(meta.get("sample_phrase", "")),
                "signal": str(meta.get("signal", "")),
                "source": "delivery_ledger",
            })
    if not matches:
        return None
    matches.sort(key=lambda row: (-int(row.get("count", 0)), str(row.get("pattern", ""))))
    return matches[0]


def call_routing_model(envelope: dict, model: str, dry_run: bool = False) -> dict:
    """Call OpenAI with the context envelope. Returns parsed response dict."""
    if dry_run:
        _log("routing", "dry-run: skipping routing model call")
        return {
            "urgency": "today",
            "format": "note",
            "action": "note_capture",
            "title": f"[dry-run] {envelope.get('intent_raw', 'Intent')[:60]}",
            "body": "[dry-run] No routing model call made.",
            "defer_to": "",
            "feedback_prompt": f"[dry-run] Did you follow through on: {envelope.get('intent_raw', '')[:50]}?",
            "_dry_run": True,
        }

    try:
        import openai  # type: ignore
    except ImportError:
        raise RuntimeError(
            "The 'openai' package is required. Install: pip install openai"
        )

    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise ValueError(
            "OPENAI_API_KEY is not set. Add it to .env or the environment."
        )

    client = openai.OpenAI(api_key=api_key)
    user_content = json.dumps(envelope, ensure_ascii=False, sort_keys=True)

    _log("routing", f"calling model={model}")
    completion = client.chat.completions.create(
        model=model,
        max_tokens=512,
        temperature=0.45,
        messages=[
            {"role": "system", "content": ROUTING_SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        response_format={"type": "json_object"},
    )
    raw_text = completion.choices[0].message.content or ""
    finish_reason = completion.choices[0].finish_reason
    _log("routing", f"finish_reason={finish_reason} id={completion.id}")
    parsed = _validate_claude_response(_extract_json_obj(raw_text))
    parsed["_message_id"] = completion.id
    parsed["_stop_reason"] = finish_reason
    return parsed


def _validate_claude_response(data: dict) -> dict:
    valid_urgencies = {"immediate", "today", "soon", "low"}
    valid_formats = {"notification", "note", "digest", "draft"}

    urgency = str(data.get("urgency", "low")).strip().lower()
    if urgency not in valid_urgencies:
        raise ValueError(f"Invalid urgency value: {urgency!r}")

    fmt = str(data.get("format", "digest")).strip().lower()
    if fmt not in valid_formats:
        raise ValueError(f"Invalid format value: {fmt!r}")

    action_raw = str(data.get("action", "")).strip().lower()
    action = action_raw or _legacy_action_for_response({"urgency": urgency, "format": fmt})
    if action not in _VALID_ACTIONS:
        raise ValueError(f"Invalid action value: {action!r}")

    title = str(data.get("title", "")).strip()[:80]
    body = str(data.get("body", "")).strip()
    defer_to = str(data.get("defer_to", "")).strip()
    feedback_prompt = str(data.get("feedback_prompt", "")).strip()

    return {
        "urgency": urgency,
        "format": fmt,
        "action": action,
        "title": title,
        "body": body,
        "defer_to": defer_to,
        "feedback_prompt": feedback_prompt,
    }


# ---------------------------------------------------------------------------
# Delivery: Pushover
# ---------------------------------------------------------------------------

def _get_pushover_token() -> str:
    return (
        os.getenv("SCRIBE_PUSHOVER_APP_TOKEN", "").strip()
        or os.getenv("PUSHOVER_TOKEN", "").strip()
        or os.getenv("PUSHOVER_APP_TOKEN", "").strip()
    )


def _get_pushover_key() -> str:
    return (
        os.getenv("SCRIBE_PUSHOVER_USER_KEY", "").strip()
        or os.getenv("PUSHOVER_KEY", "").strip()
        or os.getenv("PUSHOVER_USER_KEY", "").strip()
    )


def send_pushover(
    title: str,
    body: str,
    urgency: str = "today",
    *,
    priority: str | None = None,
    link: str = "",
    link_title: str = "",
) -> tuple[int, str]:
    app_token = _get_pushover_token()
    user_key = _get_pushover_key()
    if not app_token:
        raise ValueError("SCRIBE_PUSHOVER_APP_TOKEN is required for Pushover delivery.")
    if not user_key:
        raise ValueError("SCRIBE_PUSHOVER_USER_KEY is required for Pushover delivery.")

    # Map urgency to Pushover priority. An explicit priority wins.
    priority_map = {"immediate": "1", "today": "0", "soon": "0", "low": "-1"}
    if priority is None:
        priority = priority_map.get(urgency, os.getenv("SCRIBE_PUSHOVER_PRIORITY", DEFAULT_PUSHOVER_PRIORITY))

    server = (
        os.getenv("SCRIBE_PUSHOVER_SERVER", DEFAULT_PUSHOVER_SERVER).rstrip("/")
    )
    url = f"{server}/1/messages.json"
    form_data: dict = {
        "token": app_token,
        "user": user_key,
        "title": title[:250],
        "message": body[:1024],
        "priority": priority,
    }
    if link:
        form_data["url"] = link[:512]
        if link_title:
            form_data["url_title"] = link_title[:100]
    device = os.getenv("SCRIBE_PUSHOVER_DEVICE", "").strip()
    if device:
        form_data["device"] = device

    data = urllib.parse.urlencode(form_data).encode("utf-8")
    request = urllib.request.Request(url, data=data, method="POST")
    request.add_header("Content-Type", "application/x-www-form-urlencoded")
    with contextlib.closing(urllib.request.urlopen(request, timeout=15)) as resp:
        status = getattr(resp, "status", 200)
        body_resp = resp.read().decode("utf-8", errors="replace")
        return status, body_resp


def prior_sink_delivered_ok(ledger_entry: dict | None, sink: str) -> bool:
    """True if any past delivery attempt recorded success for this sink."""
    if not ledger_entry:
        return False
    for att in ledger_entry.get("delivery_attempts") or []:
        res = (att.get("results") or {}).get(sink) or {}
        if res.get("ok") is True:
            return True
    return False


def parse_pushover_urgencies_allowed() -> set[str]:
    """Urgencies that may trigger Pushover for gated intents.

    Unset env => legacy immediate|today|soon. An explicit disable value
    (off|none|disable|disabled|false|no|0) returns an empty set, which
    silences Pushover for *all* intents while still tracking them to cortex.
    The wake-word command route notifies via a separate path and is unaffected.
    """
    raw = os.getenv("INTENT_PUSHOVER_URGENCIES", "").strip()
    all_u = frozenset({"immediate", "today", "soon", "low"})
    if not raw:
        return {"immediate", "today", "soon"}
    if raw.lower() in {"off", "none", "disable", "disabled", "false", "no", "0"}:
        return set()
    parsed = {u.strip().lower() for u in raw.split(",") if u.strip()}
    valid = parsed & all_u
    return valid if valid else {"immediate", "today", "soon"}


def resolve_enrichment_mode() -> str:
    raw = os.getenv("INTENT_ENRICHMENT_MODE", DEFAULT_ENRICHMENT_MODE).strip().lower()
    if raw not in {"off", "llmlib", "mcp"}:
        return DEFAULT_ENRICHMENT_MODE
    return raw


def digest_queue_append_enabled() -> bool:
    """Append to intent_digest_queue.jsonl unless INTENT_DIGEST_MODE disables it.

    Truthy: unset, on, true, 1, yes. Falsy: off, false, 0, no.
    """
    raw = os.getenv("INTENT_DIGEST_MODE", "").strip().lower()
    if not raw:
        return True
    return raw not in ("0", "false", "no", "off")


def feedback_queue_enqueue_enabled() -> bool:
    """Schedule Telegram feedback rows unless INTENT_FEEDBACK_MODE disables them."""
    raw = os.getenv("INTENT_FEEDBACK_MODE", "").strip().lower()
    if not raw:
        return True
    return raw not in ("0", "false", "no", "off")


def _legacy_action_for_response(response: dict) -> str:
    """Map pre-action routing responses onto the new action vocabulary.

    This preserves the old urgency-driven notification behavior for stored ledger
    rows or mocked tests that do not yet include an explicit action.
    """
    fmt = str(response.get("format", "digest")).strip().lower()
    urgency = str(response.get("urgency", "low")).strip().lower()
    if fmt == "digest" or urgency == "low":
        return "digest_capture"
    if fmt == "draft":
        return "note_capture"
    if fmt == "notification" or urgency in parse_pushover_urgencies_allowed():
        return "notification"
    return "note_capture"


def normalize_action(response: dict) -> str:
    action = str(response.get("action", "")).strip().lower()
    if action in _VALID_ACTIONS:
        return action
    return _legacy_action_for_response(response)


def _consent_path(state_dir: Path) -> Path:
    return state_dir / CONSENT_FILENAME


def load_consent_state(state_dir: Path) -> dict:
    path = _consent_path(state_dir)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_consent_state(state_dir: Path, state: dict) -> None:
    path = _consent_path(state_dir)
    tmp_fd, tmp_path = tempfile.mkstemp(dir=state_dir, suffix=".tmp")
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def record_intent_class_consent(state_dir: Path, intent_class: str, allowed: bool = True) -> None:
    state = load_consent_state(state_dir)
    state[intent_class] = {
        "allowed": bool(allowed),
        "updated_at": _now_iso(),
    }
    save_consent_state(state_dir, state)


def intent_class_has_consent(state_dir: Path, intent_class: str) -> bool:
    if intent_class in {"task_intent", "none", ""}:
        return True
    state = load_consent_state(state_dir)
    entry = state.get(intent_class)
    return bool(isinstance(entry, dict) and entry.get("allowed") is True)


def compute_feedback_timing(
    urgency: str,
    action: str,
    intent_class: str,
    now: datetime | None = None,
) -> dict:
    now = now or datetime.now(timezone.utc)
    if urgency == "low" or action in {"digest_capture", "future_action_search_enqueue"}:
        return {"policy": "do_not_surface_yet", "send_after": ""}
    if intent_class in {"purchase_intent", "latent_interest"} and action != "notification":
        return {"policy": "do_not_surface_yet", "send_after": ""}
    if urgency == "immediate":
        return {"policy": "show_now", "send_after": now.isoformat(timespec="seconds")}
    delay_today = int(os.getenv("INTENT_FEEDBACK_DELAY_TODAY", "21600"))
    delay_soon = int(os.getenv("INTENT_FEEDBACK_DELAY_SOON", "86400"))
    if urgency == "today":
        send_after = now + timedelta(seconds=delay_today)
        return {"policy": "later_today", "send_after": send_after.isoformat(timespec="seconds")}
    send_after = now + timedelta(seconds=delay_soon)
    return {"policy": "tomorrow_or_later", "send_after": send_after.isoformat(timespec="seconds")}


# ---------------------------------------------------------------------------
# Delivery: Obsidian cortex write
# ---------------------------------------------------------------------------

def _yaml_double_quoted(value: str) -> str:
    """Serialize a string as a double-quoted YAML scalar (escape \\ and \")."""
    escaped = str(value or "").replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


# Key suffix is optional: notes written before the suffix existed are
# "<date> <title>.md".
_CORTEX_NOTE_NAME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}) (.+?)(?: ([0-9a-f]{8}|note))?\.md$")


def find_existing_cortex_note(cortex_dir: Path, date_prefix: str, safe_title: str) -> Path | None:
    """Oldest cortex note (any category) named ``<date> <title> <key8>.md``.

    Title comparison is case-insensitive.
    """
    if not cortex_dir.is_dir():
        return None
    want = safe_title.casefold()
    hits: list[Path] = []
    for path in cortex_dir.glob(f"*/{date_prefix} *.md"):
        m = _CORTEX_NOTE_NAME_RE.match(path.name)
        if m and m.group(1) == date_prefix and m.group(2).casefold() == want:
            hits.append(path)
    if not hits:
        return None
    return min(hits, key=lambda p: (p.stat().st_mtime_ns, p.as_posix()))


def write_cortex_note(
    cortex_dir: Path,
    title: str,
    body: str,
    source_file: str,
    timestamp: str,
    category: str,
    claude_idempotency_key: str,
    surrounding_context: str = "",
    defer_to: str = "",
    feedback_prompt: str = "",
    intent_class: str = "task_intent",
    action: str = "note_capture",
    consent_required: bool = False,
) -> Path:
    safe_title = re.sub(r'[<>:"/\\|?*]', "-", title).strip("-").strip() or "Intent"
    date_prefix = timestamp[:10] if len(timestamp) >= 10 else datetime.now().strftime("%Y-%m-%d")
    # Organize into per-category subdirectory
    subdir = cortex_dir / (category or "other")
    subdir.mkdir(parents=True, exist_ok=True)
    # Include a short idempotency prefix so two intents that share a title on
    # the same day do not overwrite each other on disk.
    key_prefix = (claude_idempotency_key or "")[:8] or "note"
    note_path = subdir / f"{date_prefix} {safe_title} {key_prefix}.md"

    # One note per (date, title): if any category already holds a note with
    # this date and title under another key, keep it and write nothing.
    # The routing model gives the same intent the same title even when the
    # gate's span or category drifted enough to dodge the ledger match.
    existing = find_existing_cortex_note(cortex_dir, date_prefix, safe_title)
    if existing is not None and existing != note_path:
        _log("cortex", f"skip: same date+title already at {existing}")
        return existing

    # Source as Obsidian wikilink from timestamp date
    source_link = f"[[{date_prefix}]]"

    # Build frontmatter lines
    fm_lines = [
        "---",
        f"source: {_yaml_double_quoted(source_link)}",
        f"category: {category}",
        f"intent_class: {intent_class}",
        f"action: {action}",
        f"status: open",
        f"tags: [intent, {category}]",
        f"created: {timestamp}",
    ]
    if defer_to:
        fm_lines.append(f"defer_to: {defer_to}")
    if feedback_prompt:
        fm_lines.append(f"feedback_prompt: {_yaml_double_quoted(feedback_prompt)}")
    if consent_required:
        fm_lines.append("consent_required: true")
    fm_lines.append(f"intent_key: {claude_idempotency_key[:16]}")
    fm_lines.append("---")

    # Build body
    body_lines = ["", f"# {title}", "", body, ""]

    # Append journal excerpt callout if context is available
    if surrounding_context.strip():
        body_lines.append("> [!journal] Source excerpt")
        for line in surrounding_context.strip().splitlines():
            body_lines.append(f"> {line}")
        body_lines.append("")

    content = "\n".join(fm_lines) + "\n" + "\n".join(body_lines)
    note_path.write_text(content, encoding="utf-8")
    _log("cortex", f"wrote {note_path}")
    return note_path


# ---------------------------------------------------------------------------
# Delivery: digest queue append
# ---------------------------------------------------------------------------

def append_digest_queue(state_dir: Path, entry: dict) -> None:
    queue_path = state_dir / DIGEST_QUEUE_FILENAME
    with open(queue_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    _log("digest", f"queued entry for {entry.get('title', '?')!r}")


def append_action_queue(state_dir: Path, entry: dict) -> None:
    queue_path = state_dir / ACTION_QUEUE_FILENAME
    with open(queue_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    _log("action", f"queued future action for {entry.get('title', '?')!r}")


def append_feedback_queue(state_dir: Path, entry: dict) -> None:
    queue_path = state_dir / FEEDBACK_QUEUE_FILENAME
    with open(queue_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    _log("feedback", f"queued check-in for {entry.get('title', '?')!r} send_after={entry.get('send_after','?')}")


# ---------------------------------------------------------------------------
# Command stage: wake-word directives -> executable routes
# ---------------------------------------------------------------------------

def command_mode_enabled() -> bool:
    """Run the wake-word command stage unless INTENT_COMMANDS_MODE disables it.

    Truthy: unset, on, true, 1, yes. Falsy: off, false, 0, no.
    """
    raw = os.getenv("INTENT_COMMANDS_MODE", "").strip().lower()
    if not raw:
        return True
    return raw not in ("0", "false", "no", "off")


DEFAULT_LOW_CONFIDENCE_THRESHOLD = 0.6


def low_confidence_threshold() -> float:
    """Overall-confidence floor below which a recognized command is not
    auto-executed but flagged for confirmation. Env-overridable via
    LOW_CONFIDENCE_THRESHOLD (default 0.6). A bad value falls back to default.
    """
    raw = os.getenv("LOW_CONFIDENCE_THRESHOLD", "").strip()
    if not raw:
        return DEFAULT_LOW_CONFIDENCE_THRESHOLD
    try:
        return float(raw)
    except ValueError:
        return DEFAULT_LOW_CONFIDENCE_THRESHOLD


def _command_ledger_path(state_dir: Path) -> Path:
    return state_dir / COMMAND_LEDGER_FILENAME


def load_command_ledger(state_dir: Path) -> dict:
    """Load the command ledger as {command_idempotency_key: record}."""
    path = _command_ledger_path(state_dir)
    ledger: dict = {}
    if not path.exists():
        return ledger
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
            key = record.get("command_idempotency_key")
            if key:
                ledger[key] = record
        except json.JSONDecodeError:
            pass
    return ledger


def append_command_ledger(state_dir: Path, record: dict) -> None:
    path = _command_ledger_path(state_dir)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def _voice_anomaly_log_path(state_dir: Path) -> Path:
    return state_dir / VOICE_ANOMALY_LOG_FILENAME


def append_voice_anomaly_log(state_dir: Path, record: dict) -> None:
    """Append one line to voice_anomalies.jsonl (kept separate from
    scribe_learning.json, which is Scribe's own link-ranking store and
    shouldn't be polluted with unrelated voice-transcription-artifact data).
    """
    path = _voice_anomaly_log_path(state_dir)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def classify_voice_anomaly(diag: dict) -> tuple[str, str]:
    """Return (tag, corrected_term) for a diagnostics dict from
    journal_commands.parse_command_diagnostic()/find_commands_with_diagnostics().

    A caller may pre-set diag["tag"] (e.g. "low_confidence" for a command the
    confidence gate declined to auto-execute); that wins over inference.
    """
    if diag.get("tag") == "low_confidence":
        return "low_confidence", str(diag.get("corrected_term") or "")
    if diag.get("had_spelled_letters"):
        corrected = str(diag.get("company") or "")
        return "spelled_out_letters", corrected.upper()
    if diag.get("is_artifact_verb"):
        return "artifact_verb", str(diag.get("verb_lemma") or "")
    if diag.get("verb_form"):
        return "incomplete_command", ""
    return "unrecognized", ""


def _voice_anomaly_notification_body(diag: dict, tag: str, corrected_term: str) -> str:
    raw = str(diag.get("raw") or "")[:200]
    if tag == "spelled_out_letters":
        return f"Spelled-out ticker auto-corrected to {corrected_term}: {raw!r}"
    if tag == "artifact_verb":
        verb_form = diag.get("verb_form", "")
        return f"Whisper may have misheard '{corrected_term}' as '{verb_form}': {raw!r}"
    if tag == "incomplete_command":
        return f"Command didn't complete ({diag.get('reason', '')}): {raw!r}"
    if tag == "low_confidence":
        conf = diag.get("confidence")
        conf_txt = f" (confidence {conf})" if conf is not None else ""
        target = f" for {corrected_term}" if corrected_term else ""
        return f"Low-confidence command{target}{conf_txt} — confirm before acting: {raw!r}"
    return f"Unrecognized voice-command attempt: {raw!r}"


def report_voice_anomalies(state_dir: Path, anomalies: list[dict]) -> None:
    """Log + Pushover-notify voice-command anomalies (not real commands, or
    real commands flagged as likely transcription artifacts). Best-effort:
    logging/notification failures never affect command execution.
    """
    for diag in anomalies:
        tag, corrected_term = classify_voice_anomaly(diag)
        record = {
            "timestamp": _now_iso(),
            "raw_text": diag.get("raw", ""),
            "wake_word": diag.get("wake", ""),
            "reason": diag.get("reason", ""),
            "tag": tag,
            "verb_form": diag.get("verb_form"),
            "corrected_term": corrected_term,
            "route": diag.get("route"),
            "confidence": diag.get("confidence"),
        }
        try:
            append_voice_anomaly_log(state_dir, record)
        except Exception as exc:
            _log("command", f"voice anomaly log error (ignored): {exc}")
        try:
            _push_command_notification(
                "Voice command anomaly",
                _voice_anomaly_notification_body(diag, tag, corrected_term),
                urgency="today",
            )
        except Exception as exc:
            _log("command", f"voice anomaly notify error (ignored): {exc}")


def report_low_confidence_command(
    state_dir: Path, cmd: dict, confidence: float, corrected_term: str, raw: str,
) -> None:
    """Flag a recognized command the confidence gate declined to auto-execute.

    Reuses the voice-anomaly plumbing (voice_anomalies.jsonl + Pushover) with a
    pre-set tag="low_confidence" rather than inventing a new sink — the record
    also carries the composed confidence, route, and the fuzzy-resolved term.
    """
    diag = {
        "tag": "low_confidence",
        "reason": "low_confidence",
        "raw": raw,
        "wake": cmd.get("wake", ""),
        "verb_form": cmd.get("verb_form"),
        "route": cmd.get("route"),
        "company": cmd.get("company", ""),
        "corrected_term": corrected_term,
        "confidence": round(float(confidence), 3),
    }
    report_voice_anomalies(state_dir, [diag])


def compute_command_idempotency_key(source_path: Path, source_date: str, cmd_key: str) -> str:
    fingerprint = "\n".join([
        "command_idempotency_version=1",
        f"source_path={source_path.expanduser().resolve().as_posix()}",
        f"source_date={source_date}",
        f"cmd_key={cmd_key}",
    ])
    return hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()


def write_command_result_note(
    cortex_dir: Path,
    result: dict,
    *,
    source_date: str,
    raw_command: str,
    command_idempotency_key: str,
) -> Path:
    """Write a cortex confirmation note for an executed command route."""
    ticker = str(result.get("ticker") or result.get("query") or "?")
    form = str(result.get("form") or "10-K")
    fy = str(result.get("fy") or "")
    subdir = cortex_dir / "command"
    subdir.mkdir(parents=True, exist_ok=True)
    safe_title = re.sub(r'[<>:"/\\|?*]', "-", f"Hot seat - {ticker} {form} {fy}").strip()
    note_path = subdir / f"{source_date} {safe_title}.md".replace("  ", " ")

    fm_lines = [
        "---",
        f'source: "[[{source_date}]]"',
        "category: command",
        "route: hot_seat_fetch",
        f"ticker: {ticker}",
        f"form: {form}",
        f"fy: {fy}",
        f"status: {'done' if result.get('ok') else 'failed'}",
        "tags: [command, hot_seat]",
        f"created: {_now_iso()}",
    ]
    if result.get("folder"):
        fm_lines.append(f'folder: "{result.get("folder")}"')
    if result.get("title"):
        fm_lines.append(f'company: "{result.get("title")}"')
    fm_lines.append(f"command_key: {command_idempotency_key[:16]}")
    fm_lines.append("---")

    if result.get("ok"):
        verb = "Downloaded" if result.get("downloaded") else "Already present"
        body = (
            f"{verb} **{ticker} {form} FY{fy}** "
            f"({result.get('title', '')}) into hot_seat.\n\n"
            f"- Folder: `{result.get('folder', '')}`\n"
            f"- Filing date: {result.get('filing_date', '')}\n"
            f"- Accession: {result.get('accession', '')}\n"
            f"- Resolver: {result.get('resolver', '')}\n\n"
            "The hot_seat daemon indexes new folders automatically "
            "(query with `silo=` once it appears in `list_silos`)."
        )
    else:
        body = (
            f"Command failed at stage **{result.get('stage', '?')}**: "
            f"{result.get('error', 'unknown error')}"
        )

    body_lines = ["", f"# Hot seat: {ticker} {form} FY{fy}", "", body, ""]
    if raw_command.strip():
        body_lines.append("> [!journal] Spoken command")
        body_lines.append(f"> {raw_command.strip()}")
        body_lines.append("")

    content = "\n".join(fm_lines) + "\n" + "\n".join(body_lines)
    note_path.write_text(content, encoding="utf-8")
    _log("command", f"wrote {note_path}")
    return note_path


def _watchlist_note_path(cortex_dir: Path) -> Path:
    return cortex_dir / "Watchlist.md"


def add_to_watchlist(
    cortex_dir: Path, *, ticker: str, title: str, company: str, source_date: str,
) -> tuple[Path, bool]:
    """Append a ticker to Watchlist.md if not already present.

    A single running markdown list (not a per-event note like
    write_command_result_note) so it stays a stable target for future
    automations to read from. Returns (note_path, added) where added=False
    means the ticker was already on the list — idempotent by design, since
    the command ledger only guards against re-processing the *same* journal
    span, not against watching the same ticker twice from different notes.
    """
    path = _watchlist_note_path(cortex_dir)
    cortex_dir.mkdir(parents=True, exist_ok=True)
    display_key = (ticker or company).strip().upper()
    marker = f"[[{display_key}]]"

    lines: list[str] = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    for line in lines:
        if marker in line:
            return path, False

    suffix = f" ({title})" if title else ""
    new_line = f"- {marker}{suffix} — added {source_date}"

    if not lines:
        lines = ["# Watchlist", ""]
    lines.append(new_line)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _log("command", f"wrote {path}")
    return path, True


def _execute_watchlist_add(
    cmd: dict, cortex_dir: Path, hsf, source_path: Path, source_date: str,
    idem: str, *, verbose: bool,
) -> dict:
    """Execute the watchlist_add route.

    Always records the ticker/company in Watchlist.md — that succeeds or
    fails independent of filing status. Then best-effort attempts a 10-K
    fetch afterward so the filing shows up in hot_seat if one exists;
    fetch failure never affects the watchlist add itself, and doesn't page
    you the way a real hot_seat_fetch failure does (this is expected to
    miss sometimes — you're tracking a ticker, not asserting a filing exists).
    """
    company = cmd.get("company", "")
    raw_command = cmd.get("raw", cmd.get("command_text", ""))

    resolved: dict | None = None
    try:
        resolved = hsf.resolve_ticker(company)
    except Exception as exc:
        _log("command", f"watchlist resolve error (ignored): {exc}")

    ticker = resolved.get("ticker", "") if resolved else ""
    title = resolved.get("title", "") if resolved else ""

    try:
        note_path, added = add_to_watchlist(
            cortex_dir, ticker=ticker, title=title, company=company,
            source_date=source_date,
        )
        note_written = str(note_path)
        add_status = "success"
        add_error = ""
    except Exception as exc:
        note_written = ""
        add_status = "failed"
        add_error = str(exc)
        added = False
        _log("command", f"watchlist write error: {exc}")

    fetch_status = "skipped"
    fetch_error = ""
    index_status: dict = {}
    fy = ""
    folder = ""
    if add_status == "success":
        try:
            result = hsf.fetch_10k(company, form="10-K")
        except Exception as exc:
            result = {"ok": False, "stage": "exception", "error": str(exc)}
            if verbose:
                traceback.print_exc(file=sys.stderr)
        if result.get("ok"):
            fetch_status = "success"
            ticker = result.get("ticker", ticker)
            title = result.get("title", title)
            fy = result.get("fy", "")
            folder = result.get("folder", "")
            if folder and result.get("downloaded") and hot_seat_autoindex_enabled():
                index_status = index_hot_seat_dir(Path(folder).parent)
        else:
            fetch_status = "failed"
            fetch_error = result.get("error", "")
            _log("command", f"watchlist background fetch failed (non-fatal): {fetch_error}")

    ticker_display = ticker or company.upper()
    if add_status == "success":
        if fetch_status == "success":
            body = f"Added {ticker_display} to watchlist — 10-K on file (FY{fy})."
        else:
            body = f"Added {ticker_display} to watchlist (no 10-K on file yet)."
        _push_command_notification(f"Watchlist: {ticker_display}", body, urgency="today")
    else:
        _push_command_notification(
            f"Watchlist add failed: {company}",
            f"Could not add {company!r} to watchlist: {add_error}",
            urgency="today",
        )

    return {
        "command_idempotency_key": idem,
        "source_path": str(source_path),
        "source_date": source_date,
        "cmd_key": cmd.get("key", ""),
        "route": "watchlist_add",
        "company": company,
        "ticker": ticker,
        "form": "",
        "status": add_status,
        "stage": "" if add_status == "success" else "watchlist_write",
        "error": add_error,
        "folder": folder,
        "file": "",
        "fy": fy,
        "cortex_note": note_written,
        "indexed": bool(index_status.get("ok")),
        "watchlist_added": added,
        "fetch_status": fetch_status,
        "fetch_error": fetch_error,
        "executed_at": _now_iso(),
    }


def _tuff_words_note_path(cortex_dir: Path) -> Path:
    return cortex_dir / "Tuff words.md"


def append_word_of_the_day(cortex_dir: Path, word: str, source_date: str) -> Path:
    """Append '<word> — <date>' as a bullet to the Tuff words Obsidian note,
    creating it (with a header) if it doesn't exist yet.

    Unlike add_to_watchlist(), this never dedupes by content — the same word
    said on two different days is two legitimate entries. Idempotency for a
    *single* utterance is handled upstream by the command ledger (same
    command_idempotency_key -> skipped before this is ever called).
    """
    path = _tuff_words_note_path(cortex_dir)
    cortex_dir.mkdir(parents=True, exist_ok=True)
    lines: list[str] = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    if not lines:
        lines = ["# Tuff words", ""]
    lines.append(f"- {word} — {source_date}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _log("command", f"wrote {path}")
    return path


def _execute_word_of_the_day(
    cmd: dict, cortex_dir: Path, source_path: Path, source_date: str, idem: str, *, verbose: bool,
) -> dict:
    """Execute the word_of_the_day route: append the spoken word (+ date) to
    the Tuff words Obsidian note. Write errors are caught and recorded in the
    ledger/notification, never raised — same best-effort contract as every
    other command route.
    """
    word = cmd.get("word", "").strip()
    status = "failed"
    error = ""
    note_written = ""
    try:
        note_path = append_word_of_the_day(cortex_dir, word, source_date)
        note_written = str(note_path)
        status = "success"
    except Exception as exc:
        error = str(exc)
        if verbose:
            traceback.print_exc(file=sys.stderr)
        _log("command", f"word_of_the_day write error: {exc}")

    if status == "success":
        _push_command_notification(
            "Word of the day", f'Added "{word}" to Tuff words.', urgency="today",
        )
    else:
        _push_command_notification(
            f"Word of the day failed: {word}",
            f"Could not add {word!r} to Tuff words: {error}",
            urgency="today",
        )

    return {
        "command_idempotency_key": idem,
        "source_path": str(source_path),
        "source_date": source_date,
        "cmd_key": cmd.get("key", ""),
        "route": "word_of_the_day",
        "word": word,
        "status": status,
        "stage": "" if status == "success" else "write",
        "error": error,
        "cortex_note": note_written,
        "executed_at": _now_iso(),
    }


def _push_command_notification(title: str, body: str, urgency: str = "today") -> None:
    """Best-effort phone ping for command results. Never raises.

    Order: pipeline-native Pushover (if SCRIBE_PUSHOVER_*/PUSHOVER_* set), then
    the `pnotify` CLI (TJ's Pushover wrapper, uses PUSHOVER_APP_TOKEN/USER_KEY).
    The cortex note is the guaranteed confirmation; this is a bonus.
    """
    if _get_pushover_token() and _get_pushover_key():
        try:
            status, _ = send_pushover(title, body, urgency)
            _log("command", f"pushover sent: {status}")
            return
        except Exception as exc:
            _log("command", f"pushover error (trying pnotify): {exc}")

    import shutil
    import subprocess

    pnotify = shutil.which("pnotify")
    if not pnotify:
        candidate = Path.home() / "bin" / "pnotify"
        pnotify = str(candidate) if os.access(candidate, os.X_OK) else ""
    if not pnotify:
        _log("command", "no pushover creds and no pnotify — cortex note only")
        return
    try:
        proc = subprocess.run(
            [pnotify, title, body],
            timeout=20, check=False,
            capture_output=True, text=True,
        )
        if proc.returncode == 3:
            # pnotify's "no credentials" exit code — not a send.
            _log("command", f"pnotify skipped: {proc.stderr.strip()[:120]}")
        elif proc.returncode == 0:
            _log("command", "pnotify invoked")
        else:
            _log("command", f"pnotify rc={proc.returncode}: {proc.stderr.strip()[:120]}")
    except Exception as exc:
        _log("command", f"pnotify error (ignored): {exc}")


def hot_seat_autoindex_enabled() -> bool:
    """Index fetched filings into llmLibrarian unless INTENT_HOTSEAT_AUTOINDEX disables it.

    The llmLibrarian daemon watcher is the ideal mechanism, but its MCP add_silo
    path is unreliable for large silos; a direct `pal pull` is incremental and
    fast, so journalLinker indexes what it fetches to keep hot_seat queryable.
    """
    raw = os.getenv("INTENT_HOTSEAT_AUTOINDEX", "").strip().lower()
    if not raw:
        return True
    return raw not in ("0", "false", "no", "off")


def _resolve_pal_bin() -> str:
    """Locate the llmLibrarian `pal` CLI. Env override, then common venv, then PATH."""
    import shutil

    override = os.getenv("HOT_SEAT_PAL_BIN", "").strip()
    if override:
        p = Path(override).expanduser()
        return str(p) if os.access(p, os.X_OK) else ""
    candidate = Path.home() / "Desktop" / "llmLibrarian" / ".venv" / "bin" / "pal"
    if os.access(candidate, os.X_OK):
        return str(candidate)
    return shutil.which("pal") or ""


def index_hot_seat_dir(hot_seat_dir: Path, *, retries: int | None = None,
                       backoff_seconds: float | None = None) -> dict:
    """Best-effort incremental index of the hot_seat silo via `pal pull`.

    `pal pull` takes an exclusive index lock that the llmLibrarian MCP server
    holds intermittently, so lock-timeouts are retried with backoff. Never raises;
    on give-up the filing is still safely on disk for a later manual `pal pull`.
    """
    import subprocess

    pal = _resolve_pal_bin()
    if not pal:
        _log("command", "pal CLI not found — skipping auto-index (data is on disk)")
        return {"ok": False, "skipped": "no_pal_bin"}
    if retries is None:
        retries = _env_int("INTENT_HOTSEAT_INDEX_RETRIES", 5)
    if backoff_seconds is None:
        backoff_seconds = _env_float("INTENT_HOTSEAT_INDEX_BACKOFF", 20.0)
    target = str(hot_seat_dir)
    for attempt in range(1, retries + 1):
        try:
            proc = subprocess.run(
                [pal, "pull", target],
                timeout=900, check=False,
                capture_output=True, text=True,
            )
        except Exception as exc:
            _log("command", f"auto-index error (ignored): {exc}")
            return {"ok": False, "error": str(exc)}
        out = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode == 0:
            _log("command", f"auto-indexed hot_seat (attempt {attempt})")
            return {"ok": True}
        if "lock" in out.lower() and attempt < retries:
            _log("command", f"auto-index lock contention, retrying ({attempt}/{retries})")
            _time.sleep(backoff_seconds)
            continue
        _log("command", f"auto-index rc={proc.returncode}: {out.strip()[:160]}")
        return {"ok": False, "rc": proc.returncode}
    return {"ok": False, "error": "exhausted retries"}


def run_command_stage(
    note_text: str,
    source_path: Path,
    source_date: str,
    cortex_dir: Path,
    state_dir: Path,
    summary: RunSummary,
    *,
    dry_run: bool,
    verbose: bool,
) -> tuple[int, str]:
    """Detect + execute wake-word commands in a note.

    Returns (worst_exit, gate_text) where gate_text has recognized command
    spans removed so the intent gate does not re-handle them.
    """
    if not command_mode_enabled():
        return EXIT_SUCCESS, note_text

    try:
        import journal_commands as jc
    except Exception as exc:
        _log("command", f"module unavailable, skipping command stage: {exc}")
        return EXIT_SUCCESS, note_text

    try:
        import hot_seat_fetch as hsf
    except Exception as exc:
        _log("command", f"hot_seat_fetch unavailable, skipping command stage: {exc}")
        return EXIT_SUCCESS, note_text

    commands, anomalies = jc.find_commands_with_diagnostics(note_text)
    # word_of_the_day has no wake word and no verb grammar (fixed-phrase
    # anchor instead), so it's recognized separately and merged in here —
    # strip_command_spans() below works uniformly off start/end regardless
    # of which recognizer produced a command.
    commands = commands + jc.find_word_of_day_commands(note_text)
    if anomalies:
        _log("command", f"found {len(anomalies)} voice anomaly(ies)")
        report_voice_anomalies(state_dir, anomalies)
    if not commands:
        return EXIT_SUCCESS, note_text

    _log("command", f"found {len(commands)} command(s)")
    ledger = load_command_ledger(state_dir)
    worst_exit = EXIT_SUCCESS
    threshold = low_confidence_threshold()

    for cmd in commands:
        cmd_key = cmd.get("key", "")
        idem = compute_command_idempotency_key(source_path, source_date, cmd_key)
        raw_command = cmd.get("raw", cmd.get("command_text", ""))
        company = cmd.get("company", "")
        route = cmd.get("route", "hot_seat_fetch")
        form = cmd.get("form", "10-K")
        word = cmd.get("word", "")
        parse_conf = float(cmd.get("confidence", 1.0))

        _log("command",
             f"route={route} form={form} company={company!r} word={word!r} "
             f"confidence={parse_conf}")

        prior = ledger.get(idem)
        if prior and prior.get("status") == "success":
            _log("command", f"already executed (key={idem[:16]}…) — skipping")
            continue

        if dry_run:
            _log("command", f"dry-run: would execute route={route} company={company!r}")
            continue

        # Parse-level confidence gate (applies to every route). With the default
        # threshold this never blocks — a canonical match is 1.0, an
        # artifact/spelled match 0.7, both >= 0.6 — but raising the threshold
        # lets an operator require confirmation for shakier phrasings too.
        if parse_conf < threshold:
            _log("command",
                 f"low confidence parse ({parse_conf:.2f} < {threshold:.2f}) — "
                 f"needs confirmation, not executing")
            report_low_confidence_command(state_dir, cmd, parse_conf, company, raw_command)
            summary.commands_needs_confirmation += 1
            continue

        if route == "watchlist_add":
            record = _execute_watchlist_add(
                cmd, cortex_dir, hsf, source_path, source_date, idem, verbose=verbose,
            )
            if record["status"] == "success":
                summary.commands_executed += 1
            else:
                summary.commands_failed += 1
                worst_exit = max(worst_exit, EXIT_DELIVERY_TRANSIENT)
            append_command_ledger(state_dir, record)
            ledger[idem] = record
            continue

        if route == "word_of_the_day":
            record = _execute_word_of_the_day(
                cmd, cortex_dir, source_path, source_date, idem, verbose=verbose,
            )
            if record["status"] == "success":
                summary.commands_executed += 1
            else:
                summary.commands_failed += 1
                worst_exit = max(worst_exit, EXIT_DELIVERY_TRANSIENT)
            append_command_ledger(state_dir, record)
            ledger[idem] = record
            continue

        index_status: dict = {}
        try:
            result = hsf.fetch_10k(company, form=form)
        except Exception as exc:
            if verbose:
                traceback.print_exc(file=sys.stderr)
            result = {"ok": False, "stage": "exception", "error": str(exc),
                      "query": company, "form": form}

        # Resolver-confidence gate: compose the parse confidence with the ticker
        # resolver's confidence using min() (weakest link — a blind product
        # would over-penalize a legit artifact command, e.g. 0.7*0.5=0.35). The
        # fuzzy source is only known after fetch_10k resolves, and the 10-K
        # download is idempotent/cached, so on a sub-threshold fuzzy match we
        # decline to *commit* — no index, no success ledger row — and flag it
        # for confirmation instead.
        if result.get("ok"):
            resolver_conf = hsf.resolver_confidence(result.get("resolver"))
            overall_conf = min(parse_conf, resolver_conf)
            if overall_conf < threshold:
                _log("command",
                     f"low confidence resolve ({overall_conf:.2f} < {threshold:.2f}, "
                     f"resolver={result.get('resolver')}) — needs confirmation, "
                     f"not indexing/recording")
                report_low_confidence_command(
                    state_dir, cmd, overall_conf,
                    result.get("ticker", company), raw_command,
                )
                summary.commands_needs_confirmation += 1
                continue

        # Confirmation note (best-effort; failures are logged, not fatal).
        note_written = ""
        try:
            note_path = write_command_result_note(
                cortex_dir, result, source_date=source_date,
                raw_command=raw_command, command_idempotency_key=idem,
            )
            note_written = str(note_path)
        except Exception as exc:
            _log("command", f"cortex note error (ignored): {exc}")

        if result.get("ok"):
            ticker = result.get("ticker", company)
            fy = result.get("fy", "")
            verb = "downloaded" if result.get("downloaded") else "already had"
            # Auto-index into llmLibrarian (incremental `pal pull`) so the new
            # filing is queryable without relying on the MCP daemon watcher.
            folder = result.get("folder", "")
            if folder and result.get("downloaded") and hot_seat_autoindex_enabled():
                index_status = index_hot_seat_dir(Path(folder).parent)
            indexed_note = (
                "indexed and queryable" if index_status.get("ok")
                else "indexing shortly"
            )
            _push_command_notification(
                f"Hot seat: {ticker} {form} FY{fy}",
                f"Pulled {result.get('title', ticker)} — {verb} into hot_seat, "
                f"{indexed_note}.",
                urgency="today",
            )
            summary.commands_executed += 1
            _log("command", f"OK {ticker} {form} FY{fy} -> {result.get('folder', '')}")
        else:
            stage = result.get("stage", "?")
            _push_command_notification(
                f"Hot seat failed: {company}",
                f"Could not pull {form} for {company!r} ({stage}): "
                f"{result.get('error', '')}",
                urgency="today",
            )
            summary.commands_failed += 1
            if stage in ("download", "exception"):
                worst_exit = max(worst_exit, EXIT_DELIVERY_TRANSIENT)
            _log("command", f"FAILED stage={stage}: {result.get('error', '')}")

        record = {
            "command_idempotency_key": idem,
            "source_path": str(source_path),
            "source_date": source_date,
            "cmd_key": cmd_key,
            "route": cmd.get("route"),
            "form": form,
            "company": company,
            "ticker": result.get("ticker", ""),
            "fy": result.get("fy", ""),
            "status": "success" if result.get("ok") else "failed",
            "stage": result.get("stage", "") if not result.get("ok") else "",
            "error": result.get("error", "") if not result.get("ok") else "",
            "folder": result.get("folder", ""),
            "file": result.get("file", ""),
            "cortex_note": note_written,
            "indexed": bool(index_status.get("ok")),
            "executed_at": _now_iso(),
        }
        append_command_ledger(state_dir, record)
        ledger[idem] = record

    gate_text = jc.strip_command_spans(note_text, commands)
    return worst_exit, gate_text


# ---------------------------------------------------------------------------
# Delivery router
# ---------------------------------------------------------------------------

def route_delivery(
    claude_response: dict,
    envelope: dict,
    cortex_dir: Path,
    state_dir: Path,
    claude_idempotency_key: str,
    dry_run: bool = False,
    ledger_entry: dict | None = None,
) -> dict:
    """Route claude_response to the appropriate sinks. Returns per-sink results.

    ledger_entry: optional prior ledger row for this idempotency key; used to skip
    sinks that already succeeded (prevents repeat Pushover on watcher re-fire).
    """
    urgency = claude_response["urgency"]
    fmt = claude_response["format"]
    action = normalize_action(claude_response)
    title = claude_response["title"]
    body = claude_response["body"]
    feedback_prompt = claude_response.get("feedback_prompt", "")
    source_file = envelope["source_file"]
    timestamp = envelope["timestamp"]
    category = envelope["inferred_category"]
    intent_class = envelope.get("intent_class", "task_intent")

    results: dict = {"planned_route": [], "results_per_sink": {}, "errors": []}

    pushover_urgencies = parse_pushover_urgencies_allowed()
    # Determine planned route
    has_class_consent = intent_class_has_consent(state_dir, intent_class)
    consent_required = not has_class_consent
    push_via_pushover = action == "notification" and urgency in pushover_urgencies and has_class_consent
    write_to_cortex = True  # always capture to cortex regardless of format/urgency
    append_to_digest = (
        action == "digest_capture"
        or fmt == "digest"
        or urgency == "low"
        or fmt == "draft"
        or consent_required
    )
    if not digest_queue_append_enabled():
        append_to_digest = False
    enqueue_future_action = action == "future_action_search_enqueue" and has_class_consent

    if push_via_pushover:
        results["planned_route"].append("pushover")
    if write_to_cortex:
        results["planned_route"].append("cortex")
    if append_to_digest:
        results["planned_route"].append("digest")
    if enqueue_future_action:
        results["planned_route"].append("action_queue")
    if consent_required:
        results["results_per_sink"]["consent"] = {
            "ok": False,
            "required": True,
            "intent_class": intent_class,
        }

    _log(
        "router",
        f"route={results['planned_route']} urgency={urgency} format={fmt} "
        f"action={action} intent_class={intent_class}",
    )

    if dry_run:
        _log("router", "dry-run: skipping all sink writes")
        results["results_per_sink"]["dry_run"] = "skipped"
        return results

    # Pushover
    if push_via_pushover:
        if prior_sink_delivered_ok(ledger_entry, "pushover"):
            results["results_per_sink"]["pushover"] = {
                "ok": True,
                "skipped": "already_delivered",
            }
            _log("pushover", "skip: already delivered for this intent key")
        else:
            try:
                status_code, resp_body = send_pushover(title, body, urgency)
                results["results_per_sink"]["pushover"] = {
                    "ok": True,
                    "status_code": status_code,
                    "response": resp_body[:200],
                }
                _log("pushover", f"sent: {status_code}")
            except Exception as exc:
                results["errors"].append({"sink": "pushover", "error": str(exc)})
                results["results_per_sink"]["pushover"] = {"ok": False, "error": str(exc)}
                _log("pushover", f"ERROR: {exc}")

    # Cortex write
    if write_to_cortex:
        if prior_sink_delivered_ok(ledger_entry, "cortex"):
            results["results_per_sink"]["cortex"] = {
                "ok": True,
                "skipped": "already_delivered",
            }
            _log("cortex", "skip: already delivered for this intent key")
        else:
            try:
                note_path = write_cortex_note(
                    cortex_dir, title, body, source_file, timestamp,
                    category, claude_idempotency_key,
                    surrounding_context=envelope.get("surrounding_context", ""),
                    defer_to=claude_response.get("defer_to", ""),
                    feedback_prompt=feedback_prompt,
                    intent_class=intent_class,
                    action=action,
                    consent_required=consent_required,
                )
                results["results_per_sink"]["cortex"] = {"ok": True, "path": str(note_path)}
            except Exception as exc:
                results["errors"].append({"sink": "cortex", "error": str(exc)})
                results["results_per_sink"]["cortex"] = {"ok": False, "error": str(exc)}
                _log("cortex", f"ERROR: {exc}")

    # Digest queue
    if append_to_digest:
        if prior_sink_delivered_ok(ledger_entry, "digest"):
            results["results_per_sink"]["digest"] = {
                "ok": True,
                "skipped": "already_delivered",
            }
            _log("digest", "skip: already queued for this intent key")
        else:
            try:
                queue_entry = {
                    "claude_idempotency_key": claude_idempotency_key,
                    "title": title,
                    "body": body,
                    "urgency": urgency,
                    "format": fmt,
                    "action": action,
                    "source_file": source_file,
                    "timestamp": timestamp,
                    "category": category,
                    "intent_class": intent_class,
                    "queued_at": _now_iso(),
                    "defer_to": claude_response.get("defer_to", ""),
                    "consent_required": consent_required,
                }
                append_digest_queue(state_dir, queue_entry)
                results["results_per_sink"]["digest"] = {"ok": True}
            except Exception as exc:
                results["errors"].append({"sink": "digest", "error": str(exc)})
                results["results_per_sink"]["digest"] = {"ok": False, "error": str(exc)}
                _log("digest", f"ERROR: {exc}")

    # Future action/search queue
    if enqueue_future_action:
        if prior_sink_delivered_ok(ledger_entry, "action_queue"):
            results["results_per_sink"]["action_queue"] = {
                "ok": True,
                "skipped": "already_delivered",
            }
            _log("action", "skip: already queued for this intent key")
        else:
            try:
                queue_entry = {
                    "claude_idempotency_key": claude_idempotency_key,
                    "intent_raw": envelope.get("intent_raw", ""),
                    "title": title,
                    "body": body,
                    "urgency": urgency,
                    "format": fmt,
                    "action": action,
                    "source_file": source_file,
                    "timestamp": timestamp,
                    "category": category,
                    "intent_class": intent_class,
                    "related_silo_hits": envelope.get("related_silo_hits", []),
                    "recurrence_signal": envelope.get("recurrence_signal", False),
                    "queued_at": _now_iso(),
                    "state": "pending",
                }
                append_action_queue(state_dir, queue_entry)
                results["results_per_sink"]["action_queue"] = {"ok": True}
            except Exception as exc:
                results["errors"].append({"sink": "action_queue", "error": str(exc)})
                results["results_per_sink"]["action_queue"] = {"ok": False, "error": str(exc)}
                _log("action", f"ERROR: {exc}")

    # Feedback queue — schedule a Telegram check-in for today/soon/immediate urgency
    if feedback_queue_enqueue_enabled() and feedback_prompt and urgency != "low":
        if prior_sink_delivered_ok(ledger_entry, "feedback_queue"):
            results["results_per_sink"]["feedback_queue"] = {
                "ok": True,
                "skipped": "already_delivered",
            }
            _log("feedback", "skip: already enqueued for this intent key")
        else:
            try:
                now = datetime.now(timezone.utc)
                timing = compute_feedback_timing(urgency, action, intent_class, now=now)
                send_after = timing.get("send_after", "")
                if not send_after:
                    results["results_per_sink"]["feedback_queue"] = {
                        "ok": True,
                        "skipped": timing["policy"],
                    }
                    _log("feedback", f"skip: timing_policy={timing['policy']}")
                    return results
                fb_entry = {
                    "claude_idempotency_key": claude_idempotency_key,
                    "intent_raw": envelope.get("intent_raw", ""),
                    "feedback_prompt": feedback_prompt,
                    "title": title,
                    "urgency": urgency,
                    "format": fmt,
                    "action": action,
                    "category": category,
                    "intent_class": intent_class,
                    "source_file": source_file,
                    "captured_at": _now_iso(),
                    "send_after": send_after,
                    "timing_policy": timing["policy"],
                    "state": "pending",
                    "telegram_message_id": None,
                    "feedback_signal": None,
                    "defer_count": 0,
                    "expires_at": "",
                }
                append_feedback_queue(state_dir, fb_entry)
                results["results_per_sink"]["feedback_queue"] = {"ok": True, "send_after": send_after}
            except Exception as exc:
                results["errors"].append({"sink": "feedback_queue", "error": str(exc)})
                results["results_per_sink"]["feedback_queue"] = {"ok": False, "error": str(exc)}
                _log("feedback", f"ERROR: {exc}")

    return results


# ---------------------------------------------------------------------------
# Delivery ledger
# ---------------------------------------------------------------------------

def _ledger_path(state_dir: Path) -> Path:
    return state_dir / LEDGER_FILENAME


def load_ledger(state_dir: Path) -> dict:
    """Load ledger as {claude_idempotency_key: record_dict}."""
    path = _ledger_path(state_dir)
    ledger: dict = {}
    if not path.exists():
        return ledger
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
            key = record.get("claude_idempotency_key")
            if key:
                ledger[key] = record
        except json.JSONDecodeError:
            pass
    return ledger


def save_ledger(state_dir: Path, ledger: dict) -> None:
    """Atomically rewrite the ledger JSONL from the in-memory dict."""
    path = _ledger_path(state_dir)
    tmp_fd, tmp_path = tempfile.mkstemp(dir=state_dir, suffix=".tmp")
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
            for record in ledger.values():
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def upsert_ledger_entry(state_dir: Path, ledger: dict, record: dict) -> None:
    """Update ledger dict and persist atomically."""
    key = record["claude_idempotency_key"]
    ledger[key] = record
    save_ledger(state_dir, ledger)


def reconcile_stale_inflight(state_dir: Path, ledger: dict, ttl_seconds: int) -> int:
    """Mark stale in-flight entries as failed_transient. Returns number reconciled."""
    now = datetime.now(timezone.utc)
    count = 0
    for key, record in ledger.items():
        if record.get("claude_status") != "in_flight":
            continue
        since_raw = record.get("claude_in_flight_since", "")
        if not since_raw:
            continue
        try:
            since_dt = datetime.fromisoformat(since_raw)
            if since_dt.tzinfo is None:
                since_dt = since_dt.replace(tzinfo=timezone.utc)
        except Exception:
            continue
        age = (now - since_dt).total_seconds()
        if age > ttl_seconds:
            record["claude_status"] = "failed_transient"
            record["claude_stale_reconciled_at"] = _now_iso()
            count += 1
            _log("ledger", f"reconciled stale in-flight key={key[:16]}… age={age:.0f}s")
    if count:
        save_ledger(state_dir, ledger)
    return count


# ---------------------------------------------------------------------------
# Run history
# ---------------------------------------------------------------------------

def _run_history_path(state_dir: Path) -> Path:
    return state_dir / RUN_HISTORY_FILENAME


def append_run_record(state_dir: Path, record: dict) -> None:
    path = _run_history_path(state_dir)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------------------
# Retry queue
# ---------------------------------------------------------------------------

def _retry_queue_path(state_dir: Path) -> Path:
    return state_dir / RETRY_QUEUE_FILENAME


def append_retry_queue(state_dir: Path, entry: dict) -> None:
    path = _retry_queue_path(state_dir)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def load_retry_queue(state_dir: Path) -> list[dict]:
    path = _retry_queue_path(state_dir)
    entries = []
    if not path.exists():
        return entries
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return entries


def clear_retry_queue(state_dir: Path) -> None:
    path = _retry_queue_path(state_dir)
    if path.exists():
        path.unlink()


# ---------------------------------------------------------------------------
# Core pipeline
# ---------------------------------------------------------------------------

class PipelineError(Exception):
    def __init__(self, message: str, exit_code: int, stage: str, kind: str):
        super().__init__(message)
        self.exit_code = exit_code
        self.stage = stage
        self.kind = kind


def _intent_exit_code(delivery_result: dict, dry_run: bool) -> tuple[str, int]:
    """Compute (delivery_status, exit_code) from a route_delivery result."""
    errors = delivery_result.get("errors", [])
    planned = delivery_result.get("planned_route", [])
    results_per_sink = delivery_result.get("results_per_sink", {})
    failed_sinks = [e["sink"] for e in errors]
    ok_sinks = [s for s in planned if results_per_sink.get(s, {}).get("ok")]

    if not planned or dry_run:
        return "succeeded", EXIT_SUCCESS
    if failed_sinks and ok_sinks:
        return "partial", EXIT_PARTIAL
    if failed_sinks and not ok_sinks:
        status = "failed_permanent" if all(
            "permission" in e.get("error", "").lower() or "disk" in e.get("error", "").lower()
            for e in errors
        ) else "failed_transient"
        return status, EXIT_DELIVERY_TRANSIENT
    return "succeeded", EXIT_SUCCESS


def resolve_wellness_dir(journal_dir: Path | None = None) -> Path | None:
    """Wellness notes root: $INTENT_WELLNESS_DIR or <journal_dir>/wellness."""
    raw = os.getenv("INTENT_WELLNESS_DIR", "").strip()
    if raw:
        return Path(raw).expanduser()
    if journal_dir is not None:
        return Path(journal_dir).expanduser() / "wellness"
    return None


def _run_nutrition_stage(
    note_text: str,
    source_path: Path,
    source_date: str,
    state_dir: Path,
    *,
    dry_run: bool,
    model: str,
    wellness_dir: Path | None = None,
) -> dict:
    """Log voice intake + wellness captures. Never changes the intent exit code."""
    empty = {"intake_logged": 0, "wellness_notes": 0, "nutrition_failed": 0}
    try:
        scripts_dir = Path(__file__).resolve().parent
        if str(scripts_dir) not in sys.path:
            sys.path.insert(0, str(scripts_dir))
        import nutrition_ledger
        journal_dir = source_path.parent
        result = nutrition_ledger.run_nutrition_stage(
            note_text,
            source_path,
            source_date,
            state_dir,
            dry_run=dry_run,
            journal_dir=journal_dir,
            model=model,
            wellness_dir=wellness_dir or resolve_wellness_dir(journal_dir),
        )
        if isinstance(result, dict):
            return {
                "intake_logged": int(result.get("intake_logged") or 0),
                "wellness_notes": int(result.get("wellness_notes") or 0),
                "nutrition_failed": int(result.get("nutrition_failed") or 0),
            }
        # Older return shape (int) — treat as intake-only.
        return {"intake_logged": int(result or 0), "wellness_notes": 0, "nutrition_failed": 0}
    except Exception as exc:
        _log("nutrition", f"stage failed: {exc}")
        return {"intake_logged": 0, "wellness_notes": 0, "nutrition_failed": 1}


def run_intent_pipeline(
    source_path: Path,
    *,
    gate_model: str,
    gate_style: str,
    routing_model: str,
    cortex_dir: Path,
    state_dir: Path,
    enrichment_mode: str,
    in_flight_ttl: int,
    dry_run: bool,
    verbose: bool,
    existing_idempotency_key: str | None = None,
    emit_payload: bool = True,
    wellness_dir: Path | None = None,
) -> int:
    """Run the full intent pipeline for one note. Returns an exit code."""
    summary = RunSummary(source_file=source_path.name)
    run_id = str(uuid.uuid4())
    created_at = _now_iso()
    _log("intent", f"run_id={run_id} file={source_path.name}")

    # Load and reconcile ledger
    ledger = load_ledger(state_dir)
    reconciled = reconcile_stale_inflight(state_dir, ledger, in_flight_ttl)
    if reconciled:
        _log("intent", f"reconciled {reconciled} stale in-flight ledger entries")

    # Read note
    try:
        note_text = source_path.read_text(encoding="utf-8")
    except Exception as exc:
        _log("intent", f"cannot read note: {exc}")
        append_run_record(state_dir, {
            "run_id": run_id, "created_at": created_at,
            "source_path": str(source_path), "status": "failed_permanent",
            "failure": {"stage": "read", "kind": "permanent", "detail": str(exc)},
        })
        summary.intents_failed = 1
        return _finalize_run(EXIT_PERMANENT, summary)

    # Stat for idempotency
    try:
        st = source_path.stat()
        source_stat_str = f"{st.st_mtime_ns}:{st.st_size}"
    except Exception as exc:
        _log("intent", f"cannot stat note: {exc}")
        summary.intents_failed = 1
        return _finalize_run(EXIT_PERMANENT, summary)

    journal_timestamp = infer_journal_timestamp(source_path)
    source_date = journal_timestamp[:10]  # YYYY-MM-DD

    if wellness_dir is None:
        wellness_dir = resolve_wellness_dir(source_path.parent)

    nutrition_counts = _run_nutrition_stage(
        note_text, source_path, source_date, state_dir,
        dry_run=dry_run, model=gate_model, wellness_dir=wellness_dir,
    )
    summary.nutrition_logged = nutrition_counts["intake_logged"]
    summary.wellness_notes = nutrition_counts["wellness_notes"]
    summary.nutrition_failed = nutrition_counts.get("nutrition_failed", 0)

    # ── Command stage (wake-word directives) ───────────────────────────────
    # Runs before the gate; executes recognized routes (e.g. hot_seat 10-K
    # fetch) and strips those spans so the intent gate does not re-handle them.
    command_exit, gate_text = run_command_stage(
        note_text, source_path, source_date, cortex_dir, state_dir, summary,
        dry_run=dry_run, verbose=verbose,
    )

    # ── Gate ──────────────────────────────────────────────────────────────
    gate_run_record: dict = {
        "run_id": run_id,
        "created_at": created_at,
        "source_path": str(source_path),
        "journal_timestamp": journal_timestamp,
        "source_stat": source_stat_str,
        "status": "in_progress",
    }
    append_run_record(state_dir, gate_run_record)

    try:
        intents = call_gate(gate_text, gate_model, gate_style)
    except Exception as exc:
        _log("gate", f"ERROR: {exc}")
        if verbose:
            traceback.print_exc(file=sys.stderr)
        gate_run_record["status"] = "failed_transient"
        gate_run_record["failure"] = {"stage": "gate", "kind": "transient", "detail": str(exc)}
        append_run_record(state_dir, gate_run_record)
        summary.intents_failed = 1
        return _finalize_run(EXIT_GATE_TRANSIENT, summary)

    summary.intents_gated = len(intents)
    _log("gate", f"found {len(intents)} intent(s)")
    if verbose:
        for item in intents:
            _log("gate", f"  [{item['category']}/{item.get('intent_class', 'task_intent')}] {item['intent_raw']!r}")

    gate_run_record["gate"] = {"model": gate_model, "style": gate_style, "intent_count": len(intents)}

    if not intents:
        _log("intent", "no intents detected — clean skip")
        gate_run_record["status"] = "skipped_no_intent"
        append_run_record(state_dir, gate_run_record)
        return _finalize_run(max(EXIT_SUCCESS, command_exit), summary)

    gate_run_record["status"] = "gate_complete"
    append_run_record(state_dir, gate_run_record)

    # ── Per-intent loop ───────────────────────────────────────────────────
    worst_exit = max(EXIT_SUCCESS, command_exit)

    for intent_index, intent_item in enumerate(intents):
        intent_raw = intent_item["intent_raw"]
        category = intent_item["category"]
        intent_class = intent_item.get("intent_class", _fallback_intent_class(category))
        claude_idempotency_key = compute_idempotency_key(
            source_path, source_date,
            intent_raw, category,
            gate_model, gate_style,
            intent_class=intent_class,
        )
        equivalent_key = find_equivalent_ledger_key(ledger, source_path, intent_raw)
        if equivalent_key and equivalent_key != claude_idempotency_key:
            _log(
                "intent",
                f"[{intent_index + 1}/{len(intents)}] same intent as "
                f"{equivalent_key[:16]}… (raw={ledger[equivalent_key].get('intent_raw')!r}) — reusing key",
            )
            claude_idempotency_key = equivalent_key
            # Remember this span so later fragments of it ("the cleaning") match too.
            canon = ledger[equivalent_key]
            aliases = list(canon.get("intent_raw_aliases") or [])
            if intent_raw != canon.get("intent_raw") and intent_raw not in aliases and not dry_run:
                canon["intent_raw_aliases"] = (aliases + [intent_raw])[-20:]
                upsert_ledger_entry(state_dir, ledger, canon)

        _log(
            "intent",
            f"[{intent_index + 1}/{len(intents)}] category={category!r} "
            f"intent_class={intent_class!r} raw={intent_raw!r}",
        )

        # If retrying with a specific key, skip intents that don't match
        if existing_idempotency_key and existing_idempotency_key != claude_idempotency_key:
            continue

        suppression = _suppression_match(state_dir, intent_class, intent_raw)
        if suppression:
            _log(
                "intent",
                f"[{intent_index + 1}/{len(intents)}] suppressed by feedback pattern={suppression['pattern']!r}",
            )
            ledger_entry = ledger.get(claude_idempotency_key, {})
            prior_delivery_attempts = list(ledger_entry.get("delivery_attempts") or [])
            prior_feedback_fields = {
                k: ledger_entry[k]
                for k in ("feedback_signal", "feedback_received_at", "defer_count")
                if k in ledger_entry
            }
            suppressed_entry = {
                "claude_idempotency_key": claude_idempotency_key,
                "source_path": str(source_path),
                "journal_timestamp": journal_timestamp,
                "source_stat": source_stat_str,
                "intent_raw": intent_raw,
                "category": category,
                "intent_class": intent_class,
                "claude_status": "skipped_suppressed",
                "claude_in_flight_since": "",
                "claude_response": {},
                "delivery_status": "suppressed_by_feedback",
                "delivery_attempts": prior_delivery_attempts,
                "latest_run_id": run_id,
                "suppression": suppression,
            }
            suppressed_entry.update(prior_feedback_fields)
            upsert_ledger_entry(state_dir, ledger, suppressed_entry)
            append_run_record(state_dir, {
                "run_id": run_id,
                "intent_index": intent_index,
                "intent_total": len(intents),
                "claude_idempotency_key": claude_idempotency_key,
                "created_at": created_at,
                "source_path": str(source_path),
                "journal_timestamp": journal_timestamp,
                "source_stat": source_stat_str,
                "intent_raw": intent_raw,
                "category": category,
                "intent_class": intent_class,
                "status": "skipped_suppressed",
                "suppression": suppression,
            })
            summary.intents_suppressed += 1
            continue

        envelope = build_envelope(
            source_path, journal_timestamp, source_stat_str,
            intent_raw, category, enrichment_mode,
            intent_class=intent_class,
            note_text=gate_text,
        )
        if enrichment_mode in {"llmlib", "mcp"}:
            envelope = enrich_envelope(envelope)
        feedback_ctx = _feedback_summary(state_dir)
        if feedback_ctx:
            envelope["feedback_context"] = feedback_ctx

        _log("intent", f"idempotency_key={claude_idempotency_key[:16]}…")

        ledger_entry = ledger.get(claude_idempotency_key, {})

        # Per-intent run record
        run_record: dict = {
            "run_id": run_id,
            "intent_index": intent_index,
            "intent_total": len(intents),
            "claude_idempotency_key": claude_idempotency_key,
            "created_at": created_at,
            "source_path": str(source_path),
            "journal_timestamp": journal_timestamp,
            "source_stat": source_stat_str,
            "intent_raw": intent_raw,
            "category": category,
            "intent_class": intent_class,
            "status": "in_progress_claude",
            "envelope": {
                "intent_class": intent_class,
                "related_silo_hits": envelope.get("related_silo_hits", []),
                "recurrence_signal": envelope.get("recurrence_signal", False),
                "_enrichment_error": envelope.get("_enrichment_error", ""),
                "_enrichment_error_reason": envelope.get("_enrichment_error_reason", ""),
            },
        }

        # ── Claude call (with dedup) ──────────────────────────────────────
        claude_response: dict | None = None

        if ledger_entry.get("claude_status") == "succeeded":
            stored = ledger_entry.get("claude_response", {})
            claude_response = stored.get("parsed_json")
            _log("claude", "reusing stored response from ledger (delivery retry)")
        else:
            append_run_record(state_dir, run_record)
            prior_delivery_attempts = list(ledger_entry.get("delivery_attempts") or [])
            prior_delivery_status = str(ledger_entry.get("delivery_status") or "pending")
            prior_feedback_fields = {
                k: ledger_entry[k]
                for k in (
                    "feedback_signal",
                    "feedback_received_at",
                    "defer_count",
                    "title",
                    "urgency",
                    "format",
                    "action",
                    "intent_raw_aliases",
                )
                if k in ledger_entry
            }
            ledger_entry = {
                "claude_idempotency_key": claude_idempotency_key,
                "source_path": str(source_path),
                "journal_timestamp": journal_timestamp,
                "source_stat": source_stat_str,
                "intent_raw": intent_raw,
                "category": category,
                "intent_class": intent_class,
                "claude_status": "in_flight",
                "claude_in_flight_since": _now_iso(),
                "claude_response": {},
                "delivery_status": prior_delivery_status,
                "delivery_attempts": prior_delivery_attempts,
                "latest_run_id": run_id,
            }
            ledger_entry.update(prior_feedback_fields)
            upsert_ledger_entry(state_dir, ledger, ledger_entry)

            try:
                claude_response = call_routing_model(envelope, routing_model, dry_run=dry_run)
            except Exception as exc:
                _log("claude", f"ERROR (intent {intent_index + 1}): {exc}")
                if verbose:
                    traceback.print_exc(file=sys.stderr)
                ledger_entry["claude_status"] = "failed"
                ledger_entry["claude_response"] = {"error": str(exc)}
                upsert_ledger_entry(state_dir, ledger, ledger_entry)
                run_record["status"] = "failed_transient"
                run_record["failure"] = {"stage": "claude", "kind": "transient", "detail": str(exc)}
                append_run_record(state_dir, run_record)
                append_retry_queue(state_dir, {
                    "run_id": run_id, "claude_idempotency_key": claude_idempotency_key,
                    "source_path": str(source_path), "stage": "claude",
                    "kind": "transient", "enqueued_at": _now_iso(),
                })
                worst_exit = max(worst_exit, EXIT_CLAUDE_TRANSIENT)
                summary.intents_failed += 1
                continue

            run_record["claude"] = {
                "model": routing_model,
                "response_message_id": claude_response.get("_message_id", ""),
                "stop_reason": claude_response.get("_stop_reason", ""),
            }
            ledger_entry["claude_status"] = "succeeded"
            ledger_entry["claude_response"] = {
                "message_id": claude_response.get("_message_id", ""),
                "raw_text": "",
                "parsed_json": {k: v for k, v in claude_response.items() if not k.startswith("_")},
                "error": "",
            }
            upsert_ledger_entry(state_dir, ledger, ledger_entry)

        if claude_response is None:
            _log("intent", f"no Claude response for intent {intent_index + 1} — skipping")
            worst_exit = max(worst_exit, EXIT_PERMANENT)
            summary.intents_failed += 1
            continue

        clean_response = {k: v for k, v in claude_response.items() if not k.startswith("_")}
        if verbose:
            _log("claude", f"response: {json.dumps(clean_response)}")

        # ── Delivery ──────────────────────────────────────────────────────
        ledger_entry = ledger.get(claude_idempotency_key, ledger_entry)
        delivery_result = route_delivery(
            clean_response, envelope, cortex_dir, state_dir,
            claude_idempotency_key, dry_run=dry_run, ledger_entry=ledger_entry,
        )

        delivery_status, intent_exit = _intent_exit_code(delivery_result, dry_run)
        errors = delivery_result.get("errors", [])
        planned = delivery_result.get("planned_route", [])
        results_per_sink = delivery_result.get("results_per_sink", {})

        run_record["delivery"] = {
            "planned_route": planned,
            "results_per_sink": results_per_sink,
            "errors": errors,
        }
        run_record["status"] = (
            "success" if intent_exit == EXIT_SUCCESS else
            "partial" if intent_exit == EXIT_PARTIAL else
            "failed_transient"
        )
        append_run_record(state_dir, run_record)

        ledger_entry["delivery_status"] = delivery_status
        ledger_entry["title"] = clean_response.get("title", "")
        ledger_entry["urgency"] = clean_response.get("urgency", "")
        ledger_entry["format"] = clean_response.get("format", "")
        ledger_entry["intent_class"] = intent_class
        ledger_entry["action"] = normalize_action(clean_response)
        ledger_entry["enrichment"] = {
            "mode": enrichment_mode,
            "related_silo_hits": envelope.get("related_silo_hits", []),
            "recurrence_signal": envelope.get("recurrence_signal", False),
            "_enrichment_error": envelope.get("_enrichment_error", ""),
            "_enrichment_error_reason": envelope.get("_enrichment_error_reason", ""),
        }
        ledger_entry["delivery_attempts"].append({
            "run_id": run_id,
            "intent_index": intent_index,
            "attempted_at": _now_iso(),
            "results": results_per_sink,
            "errors": errors,
        })
        ledger_entry["latest_run_id"] = run_id
        upsert_ledger_entry(state_dir, ledger, ledger_entry)

        if intent_exit in (EXIT_PARTIAL, EXIT_DELIVERY_TRANSIENT):
            append_retry_queue(state_dir, {
                "run_id": run_id, "claude_idempotency_key": claude_idempotency_key,
                "source_path": str(source_path), "stage": "delivery",
                "kind": "transient", "enqueued_at": _now_iso(),
            })

        if intent_exit == EXIT_SUCCESS:
            summary.intents_delivered += 1
        else:
            summary.intents_failed += 1
        worst_exit = max(worst_exit, intent_exit)

    _log("intent", f"done exit_code={worst_exit}")
    if emit_payload:
        return _finalize_run(worst_exit, summary)
    return worst_exit


# ---------------------------------------------------------------------------
# Retry mode
# ---------------------------------------------------------------------------

def run_retry(
    *,
    gate_model: str,
    gate_style: str,
    routing_model: str,
    cortex_dir: Path,
    state_dir: Path,
    enrichment_mode: str,
    in_flight_ttl: int,
    dry_run: bool,
    verbose: bool,
    wellness_dir: Path | None = None,
) -> int:
    """Replay pending transient failures from the retry queue."""
    entries = load_retry_queue(state_dir)
    summary = RunSummary(retry_queue_in=len(entries))
    if not entries:
        _log("retry", "no entries in retry queue")
        return _finalize_run(EXIT_SUCCESS, summary)

    _log("retry", f"{len(entries)} entr{'y' if len(entries)==1 else 'ies'} in retry queue")
    # Deduplicate: only latest entry per idempotency key
    seen: dict[str, dict] = {}
    for entry in entries:
        key = entry.get("claude_idempotency_key", "")
        if key:
            seen[key] = entry

    clear_retry_queue(state_dir)

    worst_exit = EXIT_SUCCESS
    for key, entry in seen.items():
        source_path = Path(entry.get("source_path", "")).expanduser()
        if not source_path.exists():
            _log("retry", f"source gone, skipping key={key[:16]}… path={source_path}")
            continue
        _log("retry", f"replaying key={key[:16]}… stage={entry.get('stage')} source={source_path.name}")
        exit_code = run_intent_pipeline(
            source_path,
            gate_model=gate_model,
            gate_style=gate_style,
            routing_model=routing_model,
            cortex_dir=cortex_dir,
            state_dir=state_dir,
            enrichment_mode=enrichment_mode,
            in_flight_ttl=in_flight_ttl,
            dry_run=dry_run,
            verbose=verbose,
            existing_idempotency_key=key,
            emit_payload=False,
            wellness_dir=wellness_dir,
        )
        if exit_code == EXIT_SUCCESS:
            summary.retry_queue_out += 1
        else:
            worst_exit = exit_code

    return _finalize_run(worst_exit, summary)


# ---------------------------------------------------------------------------
# Ledger maintenance
# ---------------------------------------------------------------------------

def cmd_reset_ledger(state_dir: Path) -> int:
    for fname in (
        LEDGER_FILENAME,
        RUN_HISTORY_FILENAME,
        RETRY_QUEUE_FILENAME,
        DIGEST_QUEUE_FILENAME,
        FEEDBACK_QUEUE_FILENAME,
        ACTION_QUEUE_FILENAME,
        COMMAND_LEDGER_FILENAME,
        CONSENT_FILENAME,
        "intent_feedback_reply_trace.jsonl",
        "intent_feedback_reaction_spike.jsonl",
        "intent_feedback_reaction_audit.jsonl",
    ):
        p = state_dir / fname
        if p.exists():
            p.unlink()
            _log("ledger", f"removed {p.name}")
    _log("ledger", "reset complete")
    return EXIT_SUCCESS


def cmd_prune_ledger(state_dir: Path, older_than_days: int) -> int:
    ledger = load_ledger(state_dir)
    cutoff = datetime.now(timezone.utc) - timedelta(days=older_than_days)
    before = len(ledger)
    pruned = {
        k: v for k, v in ledger.items()
        if not _entry_older_than(v, cutoff)
    }
    removed = before - len(pruned)
    if removed:
        save_ledger(state_dir, pruned)
        _log("ledger", f"pruned {removed} entries older than {older_than_days}d")
    else:
        _log("ledger", f"nothing to prune (all entries within {older_than_days}d)")
    command_removed = _prune_jsonl_records(state_dir / COMMAND_LEDGER_FILENAME, cutoff)
    history_removed = _prune_jsonl_records(state_dir / RUN_HISTORY_FILENAME, cutoff)
    if command_removed:
        _log("ledger", f"pruned {command_removed} command ledger entries older than {older_than_days}d")
    if history_removed:
        _log("ledger", f"pruned {history_removed} run history entries older than {older_than_days}d")
    return EXIT_SUCCESS


def _entry_older_than(entry: dict, cutoff: datetime) -> bool:
    seen_timestamp = False
    for field in (
        "created_at",
        "updated_at",
        "executed_at",
        "enqueued_at",
        "attempted_at",
        "journal_timestamp",
        "claude_in_flight_since",
    ):
        raw = entry.get(field, "")
        if raw:
            try:
                dt = datetime.fromisoformat(raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                seen_timestamp = True
                if dt >= cutoff:
                    return False
            except Exception:
                pass
    return seen_timestamp


def _prune_jsonl_records(path: Path, cutoff: datetime) -> int:
    if not path.exists():
        return 0
    kept: list[str] = []
    removed = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            record = json.loads(stripped)
        except json.JSONDecodeError:
            kept.append(line)
            continue
        if isinstance(record, dict) and _entry_older_than(record, cutoff):
            removed += 1
            continue
        kept.append(json.dumps(record, ensure_ascii=False) if isinstance(record, dict) else line)
    if removed:
        tmp_fd, tmp_path = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
                for line in kept:
                    fh.write(line + "\n")
            os.replace(tmp_path, path)
        finally:
            try:
                Path(tmp_path).unlink()
            except FileNotFoundError:
                pass
    return removed


def _generated_log_root(state_dir: Path) -> Path:
    return state_dir.parent if state_dir.name == "intents" else state_dir


def cmd_prune_generated_logs(state_dir: Path, older_than_days: int, *, dry_run: bool = False) -> int:
    """Delete only known timestamped wrapper logs; never touch latest logs or journal content."""
    log_root = _generated_log_root(state_dir)
    if not log_root.exists():
        _log("cleanup", f"log root not found: {log_root}")
        return EXIT_SUCCESS
    cutoff_ts = (datetime.now(timezone.utc) - timedelta(days=older_than_days)).timestamp()
    removed = 0
    for path in sorted(log_root.iterdir()):
        if not path.is_file() or not GENERATED_RUN_LOG_RE.fullmatch(path.name):
            continue
        try:
            if path.stat().st_mtime >= cutoff_ts:
                continue
        except OSError:
            continue
        removed += 1
        if dry_run:
            _log("cleanup", f"would delete {path.name}")
            continue
        try:
            path.unlink()
            _log("cleanup", f"deleted {path.name}")
        except FileNotFoundError:
            pass
    action = "would delete" if dry_run else "deleted"
    _log("cleanup", f"{action} {removed} generated log(s) older than {older_than_days}d")
    return EXIT_SUCCESS


def _parse_older_than(value: str) -> int:
    """Parse '30d', '7d', etc. into an integer number of days."""
    m = re.fullmatch(r"(\d+)d?", value.strip().lower())
    if not m:
        raise ValueError(f"Cannot parse --older-than value: {value!r} (expected e.g. '30d')")
    return int(m.group(1))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_cli() -> argparse.Namespace:
    repo_root = Path(__file__).resolve().parents[1]
    bootstrap_env(repo_root)

    parser = argparse.ArgumentParser(
        description="Intent-capture pipeline: gate → package → Claude → deliver.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--file",
        metavar="PATH",
        help="Run pipeline on a single note file.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print envelope + planned route without side effects.",
    )
    parser.add_argument(
        "--retry",
        action="store_true",
        help="Replay transient failures from the retry queue.",
    )
    parser.add_argument(
        "--reset-ledger",
        action="store_true",
        help="Delete local state files (ledger, run history, retry queue). Dangerous.",
    )
    parser.add_argument(
        "--prune-ledger",
        action="store_true",
        help="Remove generated ledger/run-history entries older than --older-than.",
    )
    parser.add_argument(
        "--prune-generated-logs",
        action="store_true",
        help="Remove timestamped generated run logs older than --older-than; preserves *-latest.log.",
    )
    parser.add_argument(
        "--older-than",
        default="30d",
        metavar="DAYS",
        help="TTL for --prune-ledger (e.g. 30d). Default: 30d.",
    )
    parser.add_argument(
        "--gate-model",
        default=os.getenv("INTENT_GATE_MODEL", DEFAULT_GATE_MODEL),
        help=f"Ollama gate model (default: $INTENT_GATE_MODEL or {DEFAULT_GATE_MODEL}).",
    )
    parser.add_argument(
        "--model",
        default=os.getenv("INTENT_ROUTING_MODEL", DEFAULT_ROUTING_MODEL),
        help=f"OpenAI model ID (default: $INTENT_ROUTING_MODEL or {DEFAULT_ROUTING_MODEL}).",
    )
    parser.add_argument(
        "--journal-dir",
        default=os.getenv("SCRIBE_JOURNAL_DIR"),
        help="Journal directory (default: $SCRIBE_JOURNAL_DIR).",
    )
    parser.add_argument(
        "--cortex-dir",
        default=os.getenv("INTENT_CORTEX_DIR"),
        help="Obsidian intent-note write target (default: $INTENT_CORTEX_DIR or <journal_dir>/intents).",
    )
    parser.add_argument(
        "--wellness-dir",
        default=os.getenv("INTENT_WELLNESS_DIR"),
        help=(
            "Voice wellness note target "
            "(default: $INTENT_WELLNESS_DIR or <journal_dir>/wellness)."
        ),
    )
    parser.add_argument(
        "--state-dir",
        default=os.getenv("INTENT_STATE_DIR"),
        help="Local state directory (default: $INTENT_STATE_DIR or ~/.local/state/journal-linker/intents).",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Print detailed diagnostics.")
    return parser.parse_args()


def main() -> int:
    args = parse_cli()

    # State dir
    if args.state_dir:
        state_dir = Path(args.state_dir).expanduser()
        state_dir.mkdir(parents=True, exist_ok=True)
    else:
        state_dir = get_state_dir()

    # Maintenance modes
    if args.reset_ledger:
        return cmd_reset_ledger(state_dir)

    if args.prune_ledger:
        try:
            days = _parse_older_than(args.older_than)
        except ValueError as exc:
            print(f"[intent] {exc}", file=sys.stderr)
            return EXIT_PERMANENT
        return cmd_prune_ledger(state_dir, days)

    if args.prune_generated_logs:
        try:
            days = _parse_older_than(args.older_than)
        except ValueError as exc:
            print(f"[intent] {exc}", file=sys.stderr)
            return EXIT_PERMANENT
        return cmd_prune_generated_logs(state_dir, days, dry_run=args.dry_run)

    # Resolve parameters
    gate_model = args.gate_model
    gate_style = resolve_gate_style(gate_model)
    routing_model = args.model
    enrichment_mode = resolve_enrichment_mode()

    try:
        in_flight_ttl = int(os.getenv("INTENT_CLAUDE_IN_FLIGHT_TTL", str(DEFAULT_IN_FLIGHT_TTL)))
    except Exception:
        in_flight_ttl = DEFAULT_IN_FLIGHT_TTL

    # Cortex dir
    if args.cortex_dir:
        cortex_dir = Path(args.cortex_dir).expanduser()
    elif args.journal_dir:
        cortex_dir = Path(args.journal_dir).expanduser() / "intents"
    else:
        cortex_dir = Path.home() / "intents"

    # Wellness dir (sibling of daily notes; never under intents/)
    if args.wellness_dir:
        wellness_dir = Path(args.wellness_dir).expanduser()
    else:
        journal_for_wellness = Path(args.journal_dir).expanduser() if args.journal_dir else None
        wellness_dir = resolve_wellness_dir(journal_for_wellness)

    pipeline_kwargs = dict(
        gate_model=gate_model,
        gate_style=gate_style,
        routing_model=routing_model,
        cortex_dir=cortex_dir,
        state_dir=state_dir,
        enrichment_mode=enrichment_mode,
        in_flight_ttl=in_flight_ttl,
        dry_run=args.dry_run,
        verbose=args.verbose,
        wellness_dir=wellness_dir,
    )

    # Retry mode
    if args.retry:
        return run_retry(**pipeline_kwargs)

    # Single-file mode
    if args.file:
        source_path = Path(args.file).expanduser()
        if not source_path.exists():
            print(f"[intent] file not found: {source_path}", file=sys.stderr)
            return EXIT_PERMANENT
        return run_intent_pipeline(source_path, **pipeline_kwargs)

    print(
        "[intent] No action specified. Use --file PATH or --retry. See --help.",
        file=sys.stderr,
    )
    return EXIT_PERMANENT


if __name__ == "__main__":
    sys.exit(main())
