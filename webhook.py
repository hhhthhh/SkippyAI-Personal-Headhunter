import os
import hmac
import json
import secrets
import socket
import threading
import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Header
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from database import (
    atomic_write_json,
    extract_linkedin_job_id,
    get_data_path,
    load_evaluated_job_identifiers,
    normalize_job_url,
    secure_file_permissions,
    set_env_var_safe,
)

app = FastAPI(title="Skippy Ingestion API")

# Restrict CORS to browser extensions and local Streamlit instances
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:8501",
        "http://127.0.0.1:8501",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
    ],
    allow_origin_regex=r"^(chrome-extension://.*|moz-extension://.*|http://(localhost|127\.0\.0\.1)(:\d+)?)$",
    allow_methods=["POST", "OPTIONS"],
    allow_headers=["Content-Type", "X-Skippy-Token"],
)

INBOX_FILE = get_data_path("inbox.json")
ENV_FILE = get_data_path(".env")
MAX_INBOX_SIZE = 100
_inbox_lock = threading.Lock()
_server_lock = threading.Lock()
_token_lock = threading.Lock()
_server_thread = None


def get_or_create_webhook_token(env_file: str | None = None) -> str:
    """Returns `SKIPPY_WEBHOOK_TOKEN`, generating and persisting a strong random token into `.env` on first run."""
    existing = os.environ.get("SKIPPY_WEBHOOK_TOKEN", "").strip().strip("'\"")
    if existing:
        return existing
    target_env = env_file or ENV_FILE
    with _token_lock:
        existing = os.environ.get("SKIPPY_WEBHOOK_TOKEN", "").strip().strip("'\"")
        if existing:
            return existing
        if os.path.exists(target_env):
            try:
                load_dotenv(target_env, override=False)
            except Exception:
                pass
            existing = os.environ.get("SKIPPY_WEBHOOK_TOKEN", "").strip().strip("'\"")
            if existing:
                return existing
        token = secrets.token_urlsafe(32)
        set_env_var_safe("SKIPPY_WEBHOOK_TOKEN", token, env_file=target_env)
        return token

if os.path.exists(INBOX_FILE):
    secure_file_permissions(INBOX_FILE)

def _read_inbox_unlocked() -> list[dict]:
    if not os.path.exists(INBOX_FILE):
        return []
    try:
        with open(INBOX_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        return []


def _write_inbox_unlocked(jobs: list[dict]):
    atomic_write_json(INBOX_FILE, jobs, indent=4)


def load_inbox_jobs() -> list[dict]:
    """Thread-safe loader for inbox.json."""
    with _inbox_lock:
        return _read_inbox_unlocked()


def save_inbox_jobs(jobs: list[dict]) -> None:
    """Thread-safe writer for inbox.json (normalizing and bounding list length)."""
    clean_jobs = [dict(j) for j in (jobs or []) if isinstance(j, dict)][:MAX_INBOX_SIZE]
    with _inbox_lock:
        _write_inbox_unlocked(clean_jobs)


def _urls_match(existing_url: str, norm_target: str, li_target: str | None) -> bool:
    """Returns True if `existing_url` refers to the same posting by normalized URL or LinkedIn Job ID."""
    clean_ex = (existing_url or "").strip()
    if not clean_ex:
        return False
    norm_ex = normalize_job_url(clean_ex) or clean_ex
    if norm_target and norm_ex == norm_target:
        return True
    if li_target and extract_linkedin_job_id(clean_ex) == li_target:
        return True
    return False


def remove_inbox_job_by_url(url: str):
    """Atomically removes a job matching `url` (by normalized URL or LinkedIn Job ID) from inbox.json while holding _inbox_lock."""
    clean_target = (url or "").strip()
    norm_target = normalize_job_url(clean_target) or clean_target
    li_target = extract_linkedin_job_id(clean_target)
    with _inbox_lock:
        current = _read_inbox_unlocked()
        updated = []
        for j in current:
            existing_url = str(j.get("url") or "").strip()
            if existing_url == clean_target or _urls_match(existing_url, norm_target, li_target):
                continue
            updated.append(j)
        if len(updated) != len(current):
            _write_inbox_unlocked(updated)


def merge_inbox_jobs(incoming_jobs: list[dict]) -> int:
    """Atomically merges `incoming_jobs` into inbox.json under `_inbox_lock`, capping at `MAX_INBOX_SIZE`."""
    if not incoming_jobs:
        return 0
    added = 0
    with _inbox_lock:
        jobs = _read_inbox_unlocked()
        seen_norm: set[str] = set()
        seen_li: set[str] = set()
        for existing in jobs:
            ex_url = str(existing.get("url") or "").strip()
            if not ex_url:
                continue
            ex_norm = normalize_job_url(ex_url) or ex_url
            seen_norm.add(ex_norm)
            ex_li = extract_linkedin_job_id(ex_url)
            if ex_li:
                seen_li.add(ex_li)

        for item in incoming_jobs:
            if len(jobs) >= MAX_INBOX_SIZE:
                break
            if not isinstance(item, dict):
                continue
            raw_url = str(item.get("url") or "").strip()
            norm_u = normalize_job_url(raw_url) or raw_url
            li_id = extract_linkedin_job_id(raw_url)
            if (norm_u and norm_u in seen_norm) or (li_id and li_id in seen_li):
                continue
            jobs.append(dict(item))
            if norm_u:
                seen_norm.add(norm_u)
            if li_id:
                seen_li.add(li_id)
            added += 1

        if added > 0:
            _write_inbox_unlocked(jobs)
    return added


class JobPayload(BaseModel):
    source: str = Field(default="linkedin_extension", max_length=100)
    url: str = Field(..., max_length=2048)
    title: str = Field(default="Unknown Title", max_length=500)
    company: str = Field(default="Unknown Company", max_length=500)
    location: str = Field(default="", max_length=200)
    raw_text: str = Field(default="", max_length=200_000)


class BatchJobPayload(BaseModel):
    jobs: list[JobPayload] = Field(..., max_length=100)


def _verify_webhook_token(x_skippy_token: str | None) -> None:
    expected_token = get_or_create_webhook_token()
    if not expected_token or not hmac.compare_digest((x_skippy_token or "").strip(), expected_token):
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing Skippy Webhook Token. Copy your token from Skippy -> Extension Inbox and paste it into the Skippy Job Catcher extension popup.",
        )


@app.post("/api/ingest")
async def ingest_job(
    job: JobPayload,
    x_skippy_token: str | None = Header(default=None),
):
    _verify_webhook_token(x_skippy_token)

    clean_url = job.url.strip()
    if not (clean_url.startswith("http://") or clean_url.startswith("https://")):
        raise HTTPException(status_code=400, detail="Invalid URL: Only HTTP and HTTPS schemes are supported.")

    norm_incoming = normalize_job_url(clean_url) or clean_url
    li_incoming = extract_linkedin_job_id(clean_url)
    payload_dict = job.model_dump()
    payload_dict["url"] = clean_url

    with _inbox_lock:
        jobs = _read_inbox_unlocked()
        for idx, existing in enumerate(jobs):
            existing_url = existing.get("url", "")
            if _urls_match(existing_url, norm_incoming, li_incoming):
                existing_raw = str(existing.get("raw_text") or "").strip()
                if existing_raw and not str(payload_dict.get("raw_text") or "").strip():
                    payload_dict["raw_text"] = existing_raw
                jobs[idx] = payload_dict
                _write_inbox_unlocked(jobs)
                return {"status": "success", "message": "Job updated in inbox"}

        if len(jobs) >= MAX_INBOX_SIZE:
            raise HTTPException(
                status_code=429,
                detail=f"Inbox queue capacity reached ({MAX_INBOX_SIZE} jobs). Please evaluate or clear pending jobs in Skippy."
            )
        jobs.append(payload_dict)
        _write_inbox_unlocked(jobs)

    return {"status": "success", "message": "Job added to inbox"}


@app.post("/api/ingest/batch")
async def ingest_jobs_batch(
    payload: BatchJobPayload,
    x_skippy_token: str | None = Header(default=None),
):
    """Ingests a batch of job cards captured from a search results page, deduplicating against inbox and evaluated DB."""
    _verify_webhook_token(x_skippy_token)

    try:
        eval_urls, eval_li_ids = load_evaluated_job_identifiers()
    except Exception:
        eval_urls, eval_li_ids = set(), set()

    added = 0
    updated = 0
    already_in_inbox = 0
    already_evaluated = 0
    capacity_skipped = 0
    invalid = 0

    with _inbox_lock:
        jobs = _read_inbox_unlocked()
        norm_map: dict[str, int] = {}
        li_map: dict[str, int] = {}
        for idx, existing in enumerate(jobs):
            ex_url = str(existing.get("url") or "").strip()
            if not ex_url:
                continue
            ex_norm = normalize_job_url(ex_url) or ex_url
            norm_map.setdefault(ex_norm, idx)
            ex_li = extract_linkedin_job_id(ex_url)
            if ex_li:
                li_map.setdefault(ex_li, idx)

        batch_seen_keys: set[str] = set()
        for item in payload.jobs:
            clean_url = (item.url or "").strip()
            if not clean_url.startswith(("http://", "https://")):
                invalid += 1
                continue

            norm_u = normalize_job_url(clean_url) or clean_url
            li_id = extract_linkedin_job_id(clean_url)
            dedup_keys = [f"url:{norm_u}"] + ([f"li:{li_id}"] if li_id else [])
            if any(k in batch_seen_keys for k in dedup_keys):
                already_in_inbox += 1
                continue
            batch_seen_keys.update(dedup_keys)

            if norm_u in eval_urls or (li_id and li_id in eval_li_ids):
                already_evaluated += 1
                continue

            existing_idx = norm_map.get(norm_u)
            if existing_idx is None and li_id:
                existing_idx = li_map.get(li_id)

            payload_dict = item.model_dump()
            payload_dict["url"] = clean_url

            if existing_idx is not None:
                ex_raw = str(jobs[existing_idx].get("raw_text") or "").strip()
                in_raw = str(payload_dict.get("raw_text") or "").strip()
                if len(ex_raw) <= 50 and len(in_raw) > 50:
                    jobs[existing_idx] = payload_dict
                    updated += 1
                else:
                    already_in_inbox += 1
                continue

            if len(jobs) >= MAX_INBOX_SIZE:
                capacity_skipped += 1
                continue

            new_idx = len(jobs)
            jobs.append(payload_dict)
            norm_map[norm_u] = new_idx
            if li_id:
                li_map[li_id] = new_idx
            added += 1

        if added > 0 or updated > 0:
            _write_inbox_unlocked(jobs)

        inbox_total = len(jobs)

    return {
        "status": "success",
        "added": added,
        "updated": updated,
        "already_in_inbox": already_in_inbox,
        "already_evaluated": already_evaluated,
        "capacity_skipped": capacity_skipped,
        "invalid": invalid,
        "inbox_total": inbox_total,
        "max_inbox_size": MAX_INBOX_SIZE,
    }

def _run_server():
    # Bind to 127.0.0.1 by default to prevent external LAN/Internet exposure.
    # When deployed inside Docker, SKIPPY_WEBHOOK_HOST=0.0.0.0 can be passed via environment.
    host = os.environ.get("SKIPPY_WEBHOOK_HOST", "127.0.0.1")
    port = int(os.environ.get("SKIPPY_WEBHOOK_PORT", "8000"))
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind((host, port))
    except OSError:
        print(
            f"[Skippy Webhook] Port {port} on {host} is already in use "
            "(another Skippy instance or service may be running). "
            f"Close the conflicting process on port {port} and restart Skippy so the browser extension can connect."
        )
        return

    try:
        uvicorn.run(app, host=host, port=port, log_level="warning")
    except (OSError, SystemExit):
        pass

def start_background_listener():
    """Spawns the FastAPI server in a background daemon thread (singleton)."""
    global _server_thread
    get_or_create_webhook_token()
    with _server_lock:
        if _server_thread is not None and _server_thread.is_alive():
            return _server_thread
        _server_thread = threading.Thread(target=_run_server, daemon=True)
        _server_thread.start()
        return _server_thread