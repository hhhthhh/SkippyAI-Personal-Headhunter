import hashlib
import hmac
import io
import json
import os
import posixpath
import re
import sqlite3
import zipfile
from datetime import datetime

from dotenv import dotenv_values

import database
from database import DOC_COLUMNS
import pipeline
import webhook

BACKUP_FORMAT_VERSION = 1
MAX_BACKUP_ZIP_BYTES = 50 * 1024 * 1024
MAX_BACKUP_UNCOMPRESSED_BYTES = 150 * 1024 * 1024

ALLOWED_SECRET_KEYS = ("USER_API_KEY", "SKIPPY_WEBHOOK_TOKEN")
EXCLUDED_SECRET_KEYS = ("SKIPPY_AUTH_USERNAME", "SKIPPY_AUTH_PASSWORD", "SKIPPY_AUTH_PASSWORD_HASH")

_SCORE_COLUMNS = frozenset({
    "Score",
    "Technical Score",
    "Experience Score",
    "Behavioral Score",
    "Career Score",
})
_DEFAULT_EMPTY_STATUSES = frozenset({"", "not applied"})

CUSTOM_PROMPT_FILE = database.get_data_path("custom_prompt.txt")
CUSTOM_USER_PROMPT_FILE = database.get_data_path("custom_user_prompt.txt")
RESUME_MD_FILE = database.get_data_path("resume.md")
ENV_FILE = database.get_data_path(".env")


def _read_legacy_resumes_disk() -> dict[str, str]:
    """Reads legacy flat-file resumes (`resumes.json` or `resume.md`) if present."""
    resumes: dict[str, str] = {}
    resumes_file = getattr(database, "RESUMES_JSON_FILE", "resumes.json")
    if os.path.exists(resumes_file):
        try:
            with open(resumes_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                resumes = {str(k).strip(): str(v) for k, v in data.items() if str(k).strip() and str(v).strip()}
        except Exception:
            resumes = {}

    if not resumes and os.path.exists(RESUME_MD_FILE):
        try:
            with open(RESUME_MD_FILE, "r", encoding="utf-8") as f:
                content = f.read().strip()
            if content:
                resumes["Master Resume"] = content
        except Exception:
            pass
    return resumes


def _read_legacy_presets_disk() -> dict[str, str]:
    """Reads legacy `prompt_presets.json` if present."""
    presets_file = getattr(database, "PROMPT_PRESETS_JSON_FILE", "prompt_presets.json")
    if os.path.exists(presets_file):
        try:
            with open(presets_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return {str(k).strip(): str(v or "") for k, v in data.items() if str(k).strip()}
        except Exception:
            pass
    return {}


def _read_legacy_custom_prompt_disk() -> str:
    """Reads legacy `custom_user_prompt.txt` if present."""
    if os.path.exists(CUSTOM_USER_PROMPT_FILE):
        try:
            with open(CUSTOM_USER_PROMPT_FILE, "r", encoding="utf-8") as f:
                return f.read().strip()
        except Exception:
            pass
    return ""


def _collect_secrets(env_file: str = ENV_FILE) -> dict[str, str]:
    """Collects explicitly allowed API/webhook secrets without ever touching auth credentials."""
    file_vals: dict[str, str] = {}
    if os.path.exists(env_file):
        try:
            loaded = dotenv_values(env_file)
            file_vals = {k: str(v or "") for k, v in loaded.items() if k}
        except Exception:
            file_vals = {}

    secrets_out: dict[str, str] = {}
    for key in ALLOWED_SECRET_KEYS:
        val = (os.environ.get(key) or file_vals.get(key) or "").strip().strip("'\"")
        if val:
            secrets_out[key] = val
    return secrets_out


def _get_table_columns(conn: sqlite3.Connection, table_name: str) -> list[str]:
    """Returns column names currently defined on `table_name`."""
    cur = conn.cursor()
    cur.execute(f"PRAGMA table_info({table_name})")
    return [str(row[1]) for row in cur.fetchall() if row[1]]


_has_any_saved_doc = database.job_has_saved_documents


def _is_safe_zip_member(name: str) -> bool:
    """Rejects absolute paths, null bytes, drive prefixes, and directory traversal segments."""
    if not name or "\x00" in name:
        return False
    if name.startswith(("/", "\\")):
        return False
    if len(name) >= 2 and name[1] == ":":
        return False
    parts = [p for p in re.split(r"[\\/]+", name) if p]
    if any(p == ".." for p in parts):
        return False
    norm = posixpath.normpath(name.replace("\\", "/"))
    return not norm.startswith("../") and norm != ".."


def _read_zip_member_bounded(zf: zipfile.ZipFile, info: zipfile.ZipInfo, remaining_budget: int) -> tuple[bytes, int]:
    """Decompresses one zip member incrementally while enforcing `MAX_BACKUP_UNCOMPRESSED_BYTES`."""
    chunks: list[bytes] = []
    total_read = 0
    with zf.open(info, "r") as stream:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            total_read += len(chunk)
            if total_read > remaining_budget:
                raise ValueError("Backup archive exceeds the maximum allowed uncompressed size (150 MB).")
            chunks.append(chunk)
    return b"".join(chunks), total_read


def _normalize_resumes_payload(raw_resumes: object) -> list[dict[str, str]]:
    """Normalizes backup resumes into an ordered list of `{name, content}` items."""
    normalized: list[dict[str, str]] = []
    if isinstance(raw_resumes, list):
        for item in raw_resumes:
            if isinstance(item, dict):
                name = str(item.get("name") or "").strip()
                content = str(item.get("content") or "")
                if name and content.strip():
                    normalized.append({"name": name, "content": content})
    elif isinstance(raw_resumes, dict):
        for k, v in raw_resumes.items():
            name = str(k or "").strip()
            content = str(v or "")
            if name and content.strip():
                normalized.append({"name": name, "content": content})
    return normalized


def _normalize_presets_payload(raw_presets: object) -> list[dict[str, str]]:
    """Normalizes backup prompt presets into an ordered list of `{name, prompt_text}` items."""
    normalized: list[dict[str, str]] = []
    if isinstance(raw_presets, list):
        for item in raw_presets:
            if isinstance(item, dict):
                name = str(item.get("name") or "").strip()
                prompt_text = str(item.get("prompt_text") or "")
                if name:
                    normalized.append({"name": name, "prompt_text": prompt_text})
    elif isinstance(raw_presets, dict):
        for k, v in raw_presets.items():
            name = str(k or "").strip()
            if name:
                normalized.append({"name": name, "prompt_text": str(v or "")})
    return normalized


def get_current_data_summary() -> dict:
    """Returns live counts of all restorable Skippy data items without mutating secrets or auth state."""
    database.init_db()
    resumes = database.load_resumes_db() or _read_legacy_resumes_disk()
    presets = database.load_prompt_presets_db() or _read_legacy_presets_disk()
    profile = database.load_user_profile()
    settings = database.get_all_settings()
    inbox_jobs = webhook.load_inbox_jobs()
    secrets_map = _collect_secrets()

    conn = database.get_connection()
    jobs_count = 0
    saved_docs_jobs_count = 0
    scraper_results_count = 0
    seen_postings_count = 0
    try:
        cur = conn.cursor()
        jobs_count = int(cur.execute("SELECT COUNT(*) FROM jobs").fetchone()[0])
        doc_checks = " OR ".join(f'COALESCE(TRIM("{c}"), \'\') != \'\'' for c in DOC_COLUMNS)
        saved_docs_jobs_count = int(cur.execute(f"SELECT COUNT(*) FROM jobs WHERE {doc_checks}").fetchone()[0])
        scraper_results_count = int(cur.execute("SELECT COUNT(*) FROM scraper_results").fetchone()[0])
        seen_postings_count = int(cur.execute("SELECT COUNT(*) FROM seen_postings").fetchone()[0])
    finally:
        conn.close()

    return {
        "jobs_count": jobs_count,
        "saved_docs_jobs_count": saved_docs_jobs_count,
        "resumes_count": len(resumes),
        "prompt_presets_count": len(presets),
        "has_user_profile": bool(profile and database._has_valid_profile_data(profile)),
        "app_settings_count": len(settings),
        "scraper_results_count": scraper_results_count,
        "seen_postings_count": seen_postings_count,
        "inbox_jobs_count": len(inbox_jobs),
        "has_api_key": bool(secrets_map.get("USER_API_KEY")),
        "has_webhook_token": bool(secrets_map.get("SKIPPY_WEBHOOK_TOKEN")),
    }


def create_backup_zip(include_secrets: bool = False, env_file: str = ENV_FILE) -> tuple[bytes, str, dict]:
    """
    Exports all canonical Skippy user data into a portable compressed `.zip` bundle
    (`manifest.json` + SHA-256 verified `data.json`). Never exports `auth_credentials`.
    """
    database.init_db()

    conn = database.get_connection()
    try:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        jobs_rows = [dict(r) for r in cur.execute("SELECT * FROM jobs").fetchall()]
        scraper_rows = [dict(r) for r in cur.execute("SELECT * FROM scraper_results").fetchall()]
        seen_rows = [dict(r) for r in cur.execute("SELECT * FROM seen_postings").fetchall()]
    finally:
        conn.close()

    resumes_map = database.load_resumes_db() or _read_legacy_resumes_disk()
    resumes_list = [{"name": k, "content": v} for k, v in resumes_map.items()]

    presets_map = database.load_prompt_presets_db() or _read_legacy_presets_disk()
    presets_list = [{"name": k, "prompt_text": v} for k, v in presets_map.items()]

    custom_prompt = database.get_setting("custom_user_prompt", "").strip() or _read_legacy_custom_prompt_disk()
    app_settings = {
        k: v
        for k, v in database.get_all_settings().items()
        if k not in EXCLUDED_SECRET_KEYS
    }
    if custom_prompt and not app_settings.get("custom_user_prompt"):
        app_settings["custom_user_prompt"] = custom_prompt

    user_profile = database.load_user_profile()
    if user_profile and not database._has_valid_profile_data(user_profile):
        user_profile = None

    inbox_jobs = webhook.load_inbox_jobs()
    secrets_dict = _collect_secrets(env_file=env_file) if include_secrets else {}

    data_payload = {
        "jobs": jobs_rows,
        "resumes": resumes_list,
        "user_profile": user_profile,
        "prompt_presets": presets_list,
        "custom_user_prompt": custom_prompt,
        "app_settings": app_settings,
        "scraper_results": scraper_rows,
        "seen_postings": seen_rows,
        "inbox_jobs": inbox_jobs,
    }
    if secrets_dict:
        data_payload["secrets"] = secrets_dict

    data_bytes = json.dumps(data_payload, ensure_ascii=False, indent=2).encode("utf-8")
    data_sha256 = hashlib.sha256(data_bytes).hexdigest()

    saved_docs_count = sum(1 for j in jobs_rows if _has_any_saved_doc(j))
    counts = {
        "jobs": len(jobs_rows),
        "saved_docs_jobs": saved_docs_count,
        "resumes": len(resumes_list),
        "prompt_presets": len(presets_list),
        "has_user_profile": bool(user_profile),
        "app_settings": len(app_settings),
        "scraper_results": len(scraper_rows),
        "seen_postings": len(seen_rows),
        "inbox_jobs": len(inbox_jobs),
    }

    now_dt = datetime.now()
    manifest = {
        "format_version": BACKUP_FORMAT_VERSION,
        "skippy_schema_version": database.get_schema_version(),
        "created_at": now_dt.isoformat(timespec="seconds"),
        "includes_secrets": bool(secrets_dict),
        "secret_keys": sorted(secrets_dict.keys()),
        "counts": counts,
        "sha256": data_sha256,
    }
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", manifest_bytes)
        zf.writestr("data.json", data_bytes)

    filename = f"skippy_backup_{now_dt.strftime('%Y-%m-%d_%H%M')}.zip"
    return buf.getvalue(), filename, manifest


def _parse_and_validate_backup(zip_bytes: bytes) -> tuple[dict, dict]:
    """Validates zip safety, size limits, schema version, and SHA-256 digest; returns `(manifest, data_payload)`."""
    if not zip_bytes:
        raise ValueError("The uploaded backup file is empty.")
    if len(zip_bytes) > MAX_BACKUP_ZIP_BYTES:
        raise ValueError("Backup file exceeds the maximum allowed archive size (50 MB).")

    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes), "r")
    except (zipfile.BadZipFile, OSError) as exc:
        raise ValueError(f"File is not a valid ZIP archive: {exc}") from exc

    with zf:
        infos = zf.infolist()
        if not infos:
            raise ValueError("Backup archive contains no files.")

        total_declared = 0
        by_name: dict[str, zipfile.ZipInfo] = {}
        for info in infos:
            if not _is_safe_zip_member(info.filename):
                raise ValueError(f"Unsafe file path detected in archive: {info.filename!r}")
            total_declared += max(0, int(info.file_size or 0))
            if total_declared > MAX_BACKUP_UNCOMPRESSED_BYTES:
                raise ValueError("Backup archive exceeds the maximum allowed uncompressed size (150 MB).")
            by_name[info.filename] = info

        if "manifest.json" not in by_name or "data.json" not in by_name:
            raise ValueError("Archive is not a Skippy backup (missing manifest.json or data.json).")

        remaining = MAX_BACKUP_UNCOMPRESSED_BYTES
        manifest_bytes, used = _read_zip_member_bounded(zf, by_name["manifest.json"], remaining)
        remaining -= used
        data_bytes, _ = _read_zip_member_bounded(zf, by_name["data.json"], remaining)

    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"Could not parse manifest.json: {exc}") from exc

    if not isinstance(manifest, dict):
        raise ValueError("Invalid manifest.json structure.")

    fmt_ver = manifest.get("format_version")
    if not isinstance(fmt_ver, int) or fmt_ver < 1:
        raise ValueError("Invalid or missing backup format_version.")
    if fmt_ver > BACKUP_FORMAT_VERSION:
        raise ValueError(
            f"Backup format version {fmt_ver} is newer than this Skippy version supports "
            f"(max {BACKUP_FORMAT_VERSION}). Please update Skippy first."
        )

    expected_sha = str(manifest.get("sha256") or "").strip().lower()
    if not expected_sha:
        raise ValueError("Backup manifest is missing the SHA-256 integrity checksum.")
    actual_sha = hashlib.sha256(data_bytes).hexdigest().lower()
    if not hmac.compare_digest(expected_sha, actual_sha):
        raise ValueError("Backup integrity check failed (SHA-256 mismatch — file may be corrupted or modified).")

    try:
        data_payload = json.loads(data_bytes.decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"Could not parse data.json: {exc}") from exc

    if not isinstance(data_payload, dict):
        raise ValueError("Invalid data.json structure.")

    return manifest, data_payload


def inspect_backup_zip(zip_bytes: bytes) -> dict:
    """Validates a Skippy `.zip` backup and returns verified metadata & item counts for UI preview."""
    manifest, data_payload = _parse_and_validate_backup(zip_bytes)

    jobs_list = [j for j in (data_payload.get("jobs") or []) if isinstance(j, dict)]
    resumes_list = _normalize_resumes_payload(data_payload.get("resumes"))
    presets_list = _normalize_presets_payload(data_payload.get("prompt_presets"))
    profile = data_payload.get("user_profile")
    has_profile = bool(isinstance(profile, dict) and database._has_valid_profile_data(profile))
    settings_dict = data_payload.get("app_settings")
    app_settings_count = len(settings_dict) if isinstance(settings_dict, dict) else 0
    scraper_list = [s for s in (data_payload.get("scraper_results") or []) if isinstance(s, dict)]
    seen_list = [s for s in (data_payload.get("seen_postings") or []) if isinstance(s, dict)]
    inbox_list = [i for i in (data_payload.get("inbox_jobs") or []) if isinstance(i, dict)]

    raw_secrets = data_payload.get("secrets")
    filtered_secrets = {}
    if isinstance(raw_secrets, dict):
        for k in ALLOWED_SECRET_KEYS:
            val = str(raw_secrets.get(k) or "").strip()
            if val:
                filtered_secrets[k] = val

    counts = {
        "jobs": len(jobs_list),
        "saved_docs_jobs": sum(1 for j in jobs_list if _has_any_saved_doc(j)),
        "resumes": len(resumes_list),
        "prompt_presets": len(presets_list),
        "has_user_profile": has_profile,
        "app_settings": app_settings_count,
        "scraper_results": len(scraper_list),
        "seen_postings": len(seen_list),
        "inbox_jobs": len(inbox_list),
    }

    return {
        "manifest": manifest,
        "counts": counts,
        "includes_secrets": bool(filtered_secrets),
        "secret_keys": sorted(filtered_secrets.keys()),
        "created_at": str(manifest.get("created_at") or ""),
        "schema_version": manifest.get("skippy_schema_version", 1),
    }


def _merge_job_row(existing: dict, incoming: dict, valid_cols: list[str]) -> dict:
    """Merges an incoming backup job row into an existing local job row without losing saved work."""
    merged = dict(existing)
    for col in valid_cols:
        if col == "URL":
            continue
        inc_val = incoming.get(col)
        cur_val = existing.get(col)

        if col in DOC_COLUMNS:
            if not str(cur_val or "").strip() and str(inc_val or "").strip():
                merged[col] = inc_val
        elif col == "Application Status":
            cur_status = str(cur_val or "").strip()
            inc_status = str(inc_val or "").strip()
            if cur_status.lower() in _DEFAULT_EMPTY_STATUSES and inc_status:
                merged[col] = inc_status
        elif col in ("Status Updated", "Applied Date"):
            if not str(cur_val or "").strip() and str(inc_val or "").strip():
                merged[col] = inc_val
        elif col in _SCORE_COLUMNS:
            try:
                cur_num = int(cur_val or 0)
            except (TypeError, ValueError):
                cur_num = 0
            if cur_num <= 0 and inc_val not in (None, ""):
                try:
                    merged[col] = int(inc_val)
                except (TypeError, ValueError):
                    pass
        elif col == "Eligible":
            if cur_val in (None, "") and inc_val not in (None, ""):
                merged[col] = inc_val
        else:
            if not str(cur_val or "").strip() and str(inc_val or "").strip():
                merged[col] = inc_val
    return merged


def _build_profile_insert_tuple(profile_data: dict) -> tuple:
    """Converts a user_profile dict to the exact column tuple expected by `user_profile`."""
    arch_title = profile_data.get("archetype_title") or profile_data.get("industry_title", "")
    arch_desc = profile_data.get("archetype_description") or profile_data.get("industry_description", "")
    updated_at = str(profile_data.get("updated_at") or datetime.now().strftime("%Y-%m-%d %H:%M"))
    return (
        "default_user",
        profile_data.get("primary_domain", "") or "",
        profile_data.get("secondary_domain") or "",
        profile_data.get("primary_title", "") or "",
        profile_data.get("secondary_title", "") or "",
        arch_title or "",
        arch_desc or "",
        json.dumps(profile_data.get("scores", {})),
        json.dumps(profile_data.get("keywords", [])),
        json.dumps(profile_data.get("custom_skills", [])),
        json.dumps(profile_data.get("search_queries", [])),
        json.dumps(profile_data.get("compliance_gates", [])),
        profile_data.get("adapted_prompt", "") or "",
        updated_at,
        1 if profile_data.get("ai_synthesized") else 0,
        profile_data.get("rubric_focus", "") or "",
        json.dumps(profile_data.get("excluded_skills", [])),
    )


def _db_has_user_profile() -> bool:
    """Checks SQLite `user_profile` directly without triggering flat-file fallback/self-heal."""
    conn = database.get_connection()
    try:
        row = conn.execute('SELECT "primary_domain", "archetype_title" FROM user_profile WHERE "id" = ?', ("default_user",)).fetchone()
        return bool(row and (str(row[0] or "").strip() or str(row[1] or "").strip()))
    except Exception:
        return False
    finally:
        conn.close()


def _sync_flat_file_mirrors(clear_empty: bool = False) -> None:
    """Best-effort mirror sync so legacy/Docker flat files reflect the restored SQLite database."""
    resumes_file = getattr(database, "RESUMES_JSON_FILE", "resumes.json")
    presets_file = getattr(database, "PROMPT_PRESETS_JSON_FILE", "prompt_presets.json")

    resumes_map = database.load_resumes_db()
    if resumes_map or clear_empty:
        try:
            database.atomic_write_json(resumes_file, resumes_map or {}, indent=2)
        except OSError:
            pass
        try:
            first_resume = next(iter(resumes_map.values())) if resumes_map else ""
            database.atomic_write_text(RESUME_MD_FILE, first_resume)
        except OSError:
            pass

    presets_map = database.load_prompt_presets_db()
    if presets_map or clear_empty:
        try:
            database.atomic_write_json(presets_file, presets_map or {}, indent=4)
        except OSError:
            pass

    all_settings = database.get_all_settings()
    custom_prompt = str(all_settings.get("custom_user_prompt") or "").strip()
    if custom_prompt or clear_empty:
        try:
            database.atomic_write_text(CUSTOM_USER_PROMPT_FILE, custom_prompt)
        except OSError:
            pass

    profile = database.load_user_profile() if (_db_has_user_profile() or not clear_empty) else None
    if profile or clear_empty:
        try:
            database.atomic_write_json(database.PROFILE_JSON_FILE, profile or {})
        except OSError:
            pass

    if clear_empty and not custom_prompt and not profile:
        try:
            database.atomic_write_text(CUSTOM_PROMPT_FILE, "")
        except OSError:
            pass

    if all_settings or clear_empty:
        try:
            database.atomic_write_json(database.SETTINGS_JSON_FILE, all_settings or {})
        except OSError:
            pass


def _restore_id_table_rows(conn: sqlite3.Connection, table_name: str, rows: list[dict], mode: str) -> int:
    """Restores `id`-keyed rows into `table_name` using dynamic column intersection."""
    valid_cols = _get_table_columns(conn, table_name)
    verb = "INSERT OR REPLACE" if mode == "replace" else "INSERT OR IGNORE"
    imported = 0
    for row in rows:
        row_id = str(row.get("id") or "").strip()
        if not row_id:
            continue
        insert_cols = [c for c in valid_cols if c in row]
        if "id" not in insert_cols:
            insert_cols.insert(0, "id")
        col_sql = ", ".join(f'"{c}"' for c in insert_cols)
        placeholders = ", ".join("?" for _ in insert_cols)
        cur = conn.execute(
            f"{verb} INTO {table_name} ({col_sql}) VALUES ({placeholders})",
            tuple(row_id if c == "id" else row.get(c) for c in insert_cols),
        )
        if cur.rowcount > 0:
            imported += 1
    return imported


def _restore_post_commit_artifacts(
    *,
    mode: str,
    inbox_in: list[dict],
    data_payload: dict,
    restore_secrets: bool,
    env_file: str,
) -> tuple[int, list[str]]:
    """Refreshes caches, flat-file mirrors, inbox queue, and optional secrets after SQLite commit."""
    database.clear_repost_cache()
    try:
        import evaluator
        evaluator.clear_model_caches()
    except Exception:
        pass
    database._secure_db_file_permissions()
    _sync_flat_file_mirrors(clear_empty=(mode == "replace"))

    inbox_imported = 0
    if mode == "replace":
        webhook.save_inbox_jobs(inbox_in)
        inbox_imported = min(len(inbox_in), webhook.MAX_INBOX_SIZE)
    elif inbox_in:
        inbox_imported = webhook.merge_inbox_jobs(inbox_in)

    secrets_restored: list[str] = []
    if restore_secrets and isinstance(data_payload.get("secrets"), dict):
        raw_secrets = data_payload["secrets"]
        for key in ALLOWED_SECRET_KEYS:
            val = str(raw_secrets.get(key) or "").replace("\x00", "").strip().strip("'\"")
            if not val:
                continue
            if "\n" in val or "\r" in val:
                if key == "USER_API_KEY":
                    tokens = [t.strip().strip("'\"") for t in re.split(r"[\r\n]+", val) if t.strip().strip("'\"")]
                    val = ",".join(tokens)
                    if not val:
                        continue
                else:
                    continue
            current_val = (os.environ.get(key) or "").strip().strip("'\"")
            if mode == "merge" and current_val:
                continue
            database.set_env_var_safe(key, val, env_file=env_file)
            secrets_restored.append(key)
        if secrets_restored:
            try:
                import evaluator
                evaluator.clear_model_caches()
            except Exception:
                pass

    return inbox_imported, secrets_restored


def restore_backup_zip(
    zip_bytes: bytes,
    mode: str = "merge",
    restore_secrets: bool = False,
    env_file: str = ENV_FILE,
) -> dict:
    """
    Validates and restores a Skippy `.zip` backup atomically into SQLite and mirrors.
    - `mode="merge"`: preserves existing local data and adds/fills missing entries.
    - `mode="replace"`: wipes user tables inside one atomic transaction and restores backup verbatim.
    Never modifies `auth_credentials` or `auth_security_state`.
    """
    if mode not in ("merge", "replace"):
        raise ValueError(f"Unsupported restore mode: {mode!r}")

    if pipeline.pipeline_manager.is_running:
        raise RuntimeError(
            "Cannot restore while an evaluation pipeline is running. Wait for it to finish or stop it first."
        )

    _, data_payload = _parse_and_validate_backup(zip_bytes)
    database.init_db()

    jobs_in = [j for j in (data_payload.get("jobs") or []) if isinstance(j, dict)]
    resumes_in = _normalize_resumes_payload(data_payload.get("resumes"))
    presets_in = _normalize_presets_payload(data_payload.get("prompt_presets"))
    profile_in = data_payload.get("user_profile")
    has_valid_profile = bool(isinstance(profile_in, dict) and database._has_valid_profile_data(profile_in))
    settings_in = dict(data_payload.get("app_settings") or {}) if isinstance(data_payload.get("app_settings"), dict) else {}
    custom_prompt_in = str(data_payload.get("custom_user_prompt") or "").strip()
    if custom_prompt_in and not settings_in.get("custom_user_prompt"):
        settings_in["custom_user_prompt"] = custom_prompt_in

    scraper_in = [s for s in (data_payload.get("scraper_results") or []) if isinstance(s, dict)]
    seen_in = [s for s in (data_payload.get("seen_postings") or []) if isinstance(s, dict)]
    inbox_in = [dict(i) for i in (data_payload.get("inbox_jobs") or []) if isinstance(i, dict)]

    now_ts = datetime.now().strftime("%Y-%m-%d %H:%M")

    jobs_imported = 0
    jobs_merged = 0
    resumes_imported = 0
    presets_imported = 0
    profile_restored = False
    settings_imported = 0
    scraper_imported = 0
    seen_imported = 0

    conn = database.get_connection()
    try:
        conn.row_factory = sqlite3.Row
        with conn:
            if mode == "replace":
                for tbl in (
                    "jobs",
                    "resumes",
                    "prompt_presets",
                    "user_profile",
                    "app_settings",
                    "scraper_results",
                    "seen_postings",
                ):
                    conn.execute(f"DELETE FROM {tbl}")

            # 1. Jobs (with dynamic column intersection for cross-version safety)
            valid_job_cols = _get_table_columns(conn, "jobs")
            valid_job_col_set = set(valid_job_cols)

            existing_jobs_by_url: dict[str, dict] = {}
            norm_to_existing_url: dict[str, str] = {}
            if mode == "merge":
                for row in conn.execute("SELECT * FROM jobs").fetchall():
                    d = dict(row)
                    u = str(d.get("URL") or "").strip()
                    if u:
                        existing_jobs_by_url[u] = d
                        nu = database.normalize_job_url(u)
                        if nu:
                            norm_to_existing_url.setdefault(nu, u)

            for job in jobs_in:
                raw_url = str(job.get("URL") or "").strip()
                if not raw_url:
                    continue

                if mode == "merge":
                    target_url = raw_url if raw_url in existing_jobs_by_url else norm_to_existing_url.get(
                        database.normalize_job_url(raw_url), ""
                    )
                    if target_url:
                        merged = _merge_job_row(existing_jobs_by_url[target_url], job, valid_job_cols)
                        update_cols = [c for c in valid_job_cols if c != "URL"]
                        assignments = ", ".join(f'"{c}" = ?' for c in update_cols)
                        conn.execute(
                            f'UPDATE jobs SET {assignments} WHERE "URL" = ?',
                            tuple(merged.get(c) for c in update_cols) + (target_url,),
                        )
                        existing_jobs_by_url[target_url] = merged
                        jobs_merged += 1
                        continue

                insert_cols = [c for c in valid_job_cols if c in job]
                if "URL" not in insert_cols:
                    insert_cols.insert(0, "URL")
                col_sql = ", ".join(f'"{c}"' for c in insert_cols)
                placeholders = ", ".join("?" for _ in insert_cols)
                vals = tuple(raw_url if c == "URL" else job.get(c) for c in insert_cols)
                conn.execute(f"INSERT OR REPLACE INTO jobs ({col_sql}) VALUES ({placeholders})", vals)
                if mode == "merge":
                    saved_copy = {c: job.get(c) for c in valid_job_col_set if c in job}
                    saved_copy["URL"] = raw_url
                    existing_jobs_by_url[raw_url] = saved_copy
                    nu = database.normalize_job_url(raw_url)
                    if nu:
                        norm_to_existing_url.setdefault(nu, raw_url)
                jobs_imported += 1

            # 2. Resumes
            existing_resume_names = {
                str(r[0]) for r in conn.execute('SELECT "name" FROM resumes').fetchall()
            } if mode == "merge" else set()
            max_resume_order_row = conn.execute('SELECT COALESCE(MAX("sort_order"), -1) FROM resumes').fetchone()
            next_resume_order = int(max_resume_order_row[0]) + 1 if max_resume_order_row else 0

            for item in resumes_in:
                name = item["name"]
                content = item["content"]
                if mode == "merge" and name in existing_resume_names:
                    continue
                conn.execute(
                    '''
                    INSERT OR REPLACE INTO resumes ("name", "content", "sort_order", "updated_at")
                    VALUES (?, ?, ?, ?)
                    ''',
                    (name, content, next_resume_order, now_ts),
                )
                existing_resume_names.add(name)
                next_resume_order += 1
                resumes_imported += 1

            # 3. Prompt presets
            existing_preset_names = {
                str(r[0]) for r in conn.execute('SELECT "name" FROM prompt_presets').fetchall()
            } if mode == "merge" else set()
            max_preset_order_row = conn.execute('SELECT COALESCE(MAX("sort_order"), -1) FROM prompt_presets').fetchone()
            next_preset_order = int(max_preset_order_row[0]) + 1 if max_preset_order_row else 0

            for item in presets_in:
                name = item["name"]
                prompt_text = item["prompt_text"]
                if mode == "merge" and name in existing_preset_names:
                    continue
                conn.execute(
                    '''
                    INSERT OR REPLACE INTO prompt_presets ("name", "prompt_text", "sort_order", "updated_at")
                    VALUES (?, ?, ?, ?)
                    ''',
                    (name, prompt_text, next_preset_order, now_ts),
                )
                existing_preset_names.add(name)
                next_preset_order += 1
                presets_imported += 1

            # 4. User profile
            if has_valid_profile:
                has_existing_profile = False
                if mode == "merge":
                    prof_row = conn.execute('SELECT "primary_domain", "archetype_title" FROM user_profile WHERE "id" = ?', ("default_user",)).fetchone()
                    has_existing_profile = bool(prof_row and (str(prof_row[0] or "").strip() or str(prof_row[1] or "").strip()))
                if mode == "replace" or not has_existing_profile:
                    conn.execute(
                        '''
                        INSERT OR REPLACE INTO user_profile (
                            "id", "primary_domain", "secondary_domain", "primary_title", "secondary_title",
                            "archetype_title", "archetype_description", "scores_json", "keywords_json",
                            "custom_skills_json", "search_queries_json", "compliance_gates_json",
                            "adapted_prompt", "updated_at", "ai_synthesized", "rubric_focus", "excluded_skills_json"
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ''',
                        _build_profile_insert_tuple(profile_in),
                    )
                    profile_restored = True

            # 5. App settings
            for raw_k, raw_v in settings_in.items():
                key = str(raw_k or "").strip()
                if not key or key in EXCLUDED_SECRET_KEYS:
                    continue
                val = "" if raw_v is None else str(raw_v)
                if mode == "replace":
                    conn.execute(
                        '''
                        INSERT OR REPLACE INTO app_settings ("key", "value", "updated_at")
                        VALUES (?, ?, ?)
                        ''',
                        (key, val, now_ts),
                    )
                    settings_imported += 1
                else:
                    cur = conn.execute(
                        '''
                        INSERT OR IGNORE INTO app_settings ("key", "value", "updated_at")
                        VALUES (?, ?, ?)
                        ''',
                        (key, val, now_ts),
                    )
                    if cur.rowcount > 0:
                        settings_imported += 1

            # Ensure restored installations behave seamlessly with onboarding:
            # - Ready provider (API key or Local Ollama) + restored data -> mark onboarding complete.
            # - Missing API key for a cloud provider -> prompt only Step 1 (API key), then launch straight in.
            if resumes_in or has_valid_profile or jobs_in:
                existing_model_row = conn.execute(
                    'SELECT "value" FROM app_settings WHERE "key" = ?',
                    ("model_choice",),
                ).fetchone()
                final_model_choice = str((existing_model_row[0] if existing_model_row else "") or settings_in.get("model_choice") or "Google Gemini")
                incoming_secrets = data_payload.get("secrets") if (restore_secrets and isinstance(data_payload.get("secrets"), dict)) else {}
                will_have_api_key = bool(
                    _collect_secrets(env_file=env_file).get("USER_API_KEY")
                    or str((incoming_secrets or {}).get("USER_API_KEY") or "").strip()
                )
                will_have_provider_ready = will_have_api_key or ("local" in final_model_choice.lower())
                onboarding_val = "true" if will_have_provider_ready else "false"
                conn.execute(
                    '''
                    INSERT INTO app_settings ("key", "value", "updated_at")
                    VALUES ('onboarding_completed', ?, ?)
                    ON CONFLICT("key") DO UPDATE SET
                        "value" = excluded."value",
                        "updated_at" = excluded."updated_at"
                    ''',
                    (onboarding_val, now_ts),
                )

            # 6. Scraper results & 7. Seen postings
            scraper_imported = _restore_id_table_rows(conn, "scraper_results", scraper_in, mode)
            seen_imported = _restore_id_table_rows(conn, "seen_postings", seen_in, mode)
    finally:
        conn.close()

    inbox_imported, secrets_restored = _restore_post_commit_artifacts(
        mode=mode,
        inbox_in=inbox_in,
        data_payload=data_payload,
        restore_secrets=restore_secrets,
        env_file=env_file,
    )

    return {
        "mode": mode,
        "jobs_imported": jobs_imported,
        "jobs_merged": jobs_merged,
        "resumes_imported": resumes_imported,
        "presets_imported": presets_imported,
        "profile_restored": profile_restored,
        "settings_imported": settings_imported,
        "scraper_results_imported": scraper_imported,
        "seen_postings_imported": seen_imported,
        "inbox_imported": inbox_imported,
        "secrets_restored": secrets_restored,
    }
