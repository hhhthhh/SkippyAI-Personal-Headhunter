import sqlite3
import errno
import os
import json
import re
import threading
import time
from datetime import datetime
from functools import lru_cache
from urllib.parse import urlparse, parse_qs, parse_qsl, urlencode

_SETTINGS_FILE_LOCK = threading.Lock()
_ENV_FILE_LOCK = threading.Lock()
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_LINKEDIN_HOST_RE = re.compile(r"(^|\.)linkedin\.com$", re.I)
_INDEED_HOST_RE = re.compile(r"(^|\.)indeed\.[a-z]{2,3}(?:\.[a-z]{2})?$", re.I)
_JOB_ID_QUERY_PARAMS = frozenset({
    "gh_jid",
    "jobid",
    "job_id",
    "reqid",
    "req_id",
    "jid",
    "posting",
    "currentjobid",
    "jk",
    "vjk",
})

def get_data_path(filename: str) -> str:
    """Resolves persistence paths under SKIPPY_DATA_DIR when configured (e.g. Docker directory mount)."""
    data_dir = os.environ.get("SKIPPY_DATA_DIR", "").strip()
    if not data_dir:
        return filename
    os.makedirs(data_dir, exist_ok=True)
    return os.path.join(data_dir, filename)


_DEFAULT_DB_FILE = get_data_path("skippy.db")
DB_FILE = _DEFAULT_DB_FILE
DB_PATH = _DEFAULT_DB_FILE
PROFILE_JSON_FILE = get_data_path("profile_alignment.json")
SETTINGS_JSON_FILE = get_data_path("app_settings.json")
RESUMES_JSON_FILE = get_data_path("resumes.json")
PROMPT_PRESETS_JSON_FILE = get_data_path("prompt_presets.json")
SCHEMA_VERSION = 2

# Strict whitelist of allowable columns to completely eliminate SQL injection
ALLOWED_UPDATE_FIELDS = frozenset({
    "Timestamp",
    "Position",
    "Company",
    "Deadline",
    "Eligible",
    "Disqualification Reason",
    "Score",
    "Technical Score",
    "Experience Score",
    "Behavioral Score",
    "Career Score",
    "Location Gate",
    "Eligibility Gate",
    "Summary",
    "Matching Skills",
    "Missing Skills",
    "Red Flags",
    "Job Text",
    "Application Status",
    "Tailored Resume",
    "Cover Letter",
    "Interview Prep",
    "Application QA",
    "Followup Note",
    "Reviewer Audit",
    "Matched Resumes",
    "Status Updated",
    "Outreach Message",
    "Company Intel",
    "Applied Date",
    "Source"
})

def _resolve_db_path() -> str:
    """Resolves the active database path while maintaining compatibility with callers overriding DB_PATH or DB_FILE."""
    if DB_PATH != _DEFAULT_DB_FILE:
        return DB_PATH
    return DB_FILE


def secure_file_permissions(filepath: str):
    """Restricts file permissions to user-read/write only (0600)."""
    if os.path.exists(filepath):
        try:
            os.chmod(filepath, 0o600)
        except OSError:
            pass


def _secure_db_file_permissions():
    secure_file_permissions(_resolve_db_path())


def atomic_write_text(filepath: str, content: str) -> None:
    """Safely writes text to file atomically with 0600 permissions, handling Docker bind mounts."""
    tmp_file = f"{filepath}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp_file, "w", encoding="utf-8") as f:
            f.write(content)
        secure_file_permissions(tmp_file)
        try:
            os.replace(tmp_file, filepath)
        except OSError as replace_err:
            if replace_err.errno not in (errno.EBUSY, errno.EXDEV, errno.EPERM, errno.EACCES):
                raise
            # Fallback only when atomic rename is disallowed on a bind/cross-device mount
            with open(filepath, "w", encoding="utf-8") as f:
                f.write(content)
            secure_file_permissions(filepath)
            if os.path.exists(tmp_file):
                try:
                    os.remove(tmp_file)
                except OSError:
                    pass
    except Exception:
        if os.path.exists(tmp_file):
            try:
                os.remove(tmp_file)
            except OSError:
                pass
        raise


def atomic_write_json(filepath: str, data: any, indent: int = 2) -> None:
    """Safely dumps JSON to file atomically with 0600 permissions, handling Docker bind mounts."""
    atomic_write_text(filepath, json.dumps(data, indent=indent))


def set_env_var_safe(key: str, value: str, env_file: str = ".env") -> None:
    """Safely updates an environment variable in memory and persists to .env without newline injection."""
    from dotenv import set_key

    if not key or not _ENV_KEY_RE.match(key):
        raise ValueError(f"Invalid environment variable name: {key!r}")

    raw_val = str(value or "").replace("\x00", "").strip().strip("'\"")
    if "\n" in raw_val or "\r" in raw_val:
        if key == "USER_API_KEY":
            tokens = [t.strip().strip("'\"") for t in re.split(r"[\r\n]+", raw_val) if t.strip().strip("'\"")]
            clean_val = ",".join(tokens)
        else:
            raise ValueError(f"Environment variable {key!r} cannot contain newline characters.")
    else:
        clean_val = raw_val

    with _ENV_FILE_LOCK:
        try:
            set_key(env_file, key, clean_val, quote_mode="always")
        except OSError as set_err:
            if set_err.errno not in (errno.EBUSY, errno.EXDEV):
                raise
            lines: list[str] = []
            if os.path.exists(env_file):
                with open(env_file, "r", encoding="utf-8") as f:
                    lines = f.readlines()
            escaped_val = clean_val.replace("\\", "\\\\").replace("'", "\\'")
            new_line = f"{key}='{escaped_val}'\n"
            updated = False
            for i, line in enumerate(lines):
                if line.lstrip().startswith(f"{key}="):
                    lines[i] = new_line
                    updated = True
                    break
            if not updated:
                if lines and not lines[-1].endswith("\n"):
                    lines[-1] += "\n"
                lines.append(new_line)
            with open(env_file, "w", encoding="utf-8") as f:
                f.writelines(lines)
        os.environ[key] = clean_val
        secure_file_permissions(env_file)


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(_resolve_db_path(), timeout=30.0, check_same_thread=False)
    try:
        conn.execute("PRAGMA busy_timeout=30000;")
    except sqlite3.OperationalError:
        pass
    return conn


def init_db():
    conn = get_connection()
    try:
        try:
            # WAL keeps recent writes in side files (-wal/-shm); inside Docker only skippy.db is
            # bind-mounted, so compose sets SKIPPY_SQLITE_JOURNAL=DELETE to keep every write in that one file.
            journal = os.environ.get("SKIPPY_SQLITE_JOURNAL", "WAL").strip().upper()
            conn.execute(f"PRAGMA journal_mode={journal if journal in ('WAL', 'DELETE') else 'WAL'};")
        except sqlite3.OperationalError:
            pass
        c = conn.cursor()
        c.execute('''
            CREATE TABLE IF NOT EXISTS jobs (
                "URL" TEXT PRIMARY KEY,
                "Timestamp" TEXT,
                "Position" TEXT,
                "Company" TEXT DEFAULT "",
                "Deadline" TEXT DEFAULT "",
                "Eligible" BOOLEAN,
                "Disqualification Reason" TEXT,
                "Score" INTEGER,
                "Technical Score" INTEGER DEFAULT 0,
                "Experience Score" INTEGER DEFAULT 0,
                "Behavioral Score" INTEGER DEFAULT 0,
                "Career Score" INTEGER DEFAULT 0,
                "Location Gate" TEXT DEFAULT "PASS",
                "Eligibility Gate" TEXT DEFAULT "PASS",
                "Summary" TEXT,
                "Matching Skills" TEXT,
                "Missing Skills" TEXT,
                "Red Flags" TEXT,
                "Job Text" TEXT,
                "Application Status" TEXT,
                "Tailored Resume" TEXT,
                "Cover Letter" TEXT,
                "Interview Prep" TEXT,
                "Application QA" TEXT DEFAULT "",
                "Followup Note" TEXT DEFAULT "",
                "Reviewer Audit" TEXT DEFAULT "",
                "Matched Resumes" TEXT DEFAULT "",
                "Status Updated" TEXT DEFAULT "",
                "Outreach Message" TEXT DEFAULT "",
                "Company Intel" TEXT DEFAULT "",
                "Applied Date" TEXT DEFAULT "",
                "Source" TEXT
            )
        ''')

        c.execute('''
            CREATE TABLE IF NOT EXISTS seen_postings (
                "id" TEXT PRIMARY KEY,
                "url" TEXT DEFAULT "",
                "title" TEXT DEFAULT "",
                "company" TEXT DEFAULT "",
                "location" TEXT DEFAULT "",
                "date" TEXT DEFAULT "",
                "source" TEXT DEFAULT "",
                "seen_at" TEXT DEFAULT ""
            )
        ''')

        c.execute('''
            CREATE TABLE IF NOT EXISTS scraper_results (
                "id" TEXT PRIMARY KEY,
                "url" TEXT DEFAULT "",
                "title" TEXT DEFAULT "",
                "company" TEXT DEFAULT "",
                "location" TEXT DEFAULT "",
                "date" TEXT DEFAULT "",
                "source" TEXT DEFAULT "",
                "status" TEXT DEFAULT "new",
                "payload_json" TEXT DEFAULT "",
                "scraped_at" TEXT DEFAULT ""
            )
        ''')

        c.execute('''
            CREATE TABLE IF NOT EXISTS user_profile (
                "id" TEXT PRIMARY KEY,
                "primary_domain" TEXT DEFAULT "trades_construction",
                "secondary_domain" TEXT DEFAULT "",
                "primary_title" TEXT DEFAULT "",
                "secondary_title" TEXT DEFAULT "",
                "archetype_title" TEXT DEFAULT "",
                "archetype_description" TEXT DEFAULT "",
                "scores_json" TEXT DEFAULT "{}",
                "keywords_json" TEXT DEFAULT "[]",
                "custom_skills_json" TEXT DEFAULT "[]",
                "search_queries_json" TEXT DEFAULT "[]",
                "compliance_gates_json" TEXT DEFAULT "[]",
                "adapted_prompt" TEXT DEFAULT "",
                "updated_at" TEXT DEFAULT "",
                "ai_synthesized" INTEGER DEFAULT 0,
                "rubric_focus" TEXT DEFAULT "",
                "excluded_skills_json" TEXT DEFAULT "[]"
            )
        ''')

        c.execute('''
            CREATE TABLE IF NOT EXISTS app_settings (
                "key" TEXT PRIMARY KEY,
                "value" TEXT DEFAULT "",
                "updated_at" TEXT DEFAULT ""
            )
        ''')

        c.execute('''
            CREATE TABLE IF NOT EXISTS schema_meta (
                "key" TEXT PRIMARY KEY,
                "value" TEXT DEFAULT "",
                "updated_at" TEXT DEFAULT ""
            )
        ''')

        c.execute('''
            CREATE TABLE IF NOT EXISTS resumes (
                "name" TEXT PRIMARY KEY,
                "content" TEXT NOT NULL DEFAULT "",
                "sort_order" INTEGER DEFAULT 0,
                "updated_at" TEXT DEFAULT ""
            )
        ''')

        c.execute('''
            CREATE TABLE IF NOT EXISTS prompt_presets (
                "name" TEXT PRIMARY KEY,
                "prompt_text" TEXT NOT NULL DEFAULT "",
                "sort_order" INTEGER DEFAULT 0,
                "updated_at" TEXT DEFAULT ""
            )
        ''')

        now_ts = datetime.now().strftime("%Y-%m-%d %H:%M")
        c.execute('''
            INSERT INTO schema_meta ("key", "value", "updated_at")
            VALUES ('schema_version', ?, ?)
            ON CONFLICT("key") DO UPDATE SET
                "value" = excluded."value",
                "updated_at" = excluded."updated_at"
        ''', (str(SCHEMA_VERSION), now_ts))
        
        # Gracefully upgrade existing databases to include new columns (checking schema first to avoid repeated exception overhead)
        c.execute('PRAGMA table_info(jobs)')
        existing_job_cols = {row[1] for row in c.fetchall()}
        c.execute('PRAGMA table_info(user_profile)')
        existing_prof_cols = {row[1] for row in c.fetchall()}

        migrations = [
            ("jobs", "Source", 'ALTER TABLE jobs ADD COLUMN "Source" TEXT DEFAULT "Manual"'),
            ("jobs", "Company", 'ALTER TABLE jobs ADD COLUMN "Company" TEXT DEFAULT ""'),
            ("jobs", "Deadline", 'ALTER TABLE jobs ADD COLUMN "Deadline" TEXT DEFAULT ""'),
            ("jobs", "Technical Score", 'ALTER TABLE jobs ADD COLUMN "Technical Score" INTEGER DEFAULT 0'),
            ("jobs", "Experience Score", 'ALTER TABLE jobs ADD COLUMN "Experience Score" INTEGER DEFAULT 0'),
            ("jobs", "Behavioral Score", 'ALTER TABLE jobs ADD COLUMN "Behavioral Score" INTEGER DEFAULT 0'),
            ("jobs", "Career Score", 'ALTER TABLE jobs ADD COLUMN "Career Score" INTEGER DEFAULT 0'),
            ("jobs", "Location Gate", 'ALTER TABLE jobs ADD COLUMN "Location Gate" TEXT DEFAULT "PASS"'),
            ("jobs", "Eligibility Gate", 'ALTER TABLE jobs ADD COLUMN "Eligibility Gate" TEXT DEFAULT "PASS"'),
            ("jobs", "Application QA", 'ALTER TABLE jobs ADD COLUMN "Application QA" TEXT DEFAULT ""'),
            ("jobs", "Followup Note", 'ALTER TABLE jobs ADD COLUMN "Followup Note" TEXT DEFAULT ""'),
            ("jobs", "Reviewer Audit", 'ALTER TABLE jobs ADD COLUMN "Reviewer Audit" TEXT DEFAULT ""'),
            ("jobs", "Matched Resumes", 'ALTER TABLE jobs ADD COLUMN "Matched Resumes" TEXT DEFAULT ""'),
            ("jobs", "Status Updated", 'ALTER TABLE jobs ADD COLUMN "Status Updated" TEXT DEFAULT ""'),
            ("jobs", "Outreach Message", 'ALTER TABLE jobs ADD COLUMN "Outreach Message" TEXT DEFAULT ""'),
            ("jobs", "Company Intel", 'ALTER TABLE jobs ADD COLUMN "Company Intel" TEXT DEFAULT ""'),
            ("jobs", "Applied Date", 'ALTER TABLE jobs ADD COLUMN "Applied Date" TEXT DEFAULT ""'),
            ("user_profile", "ai_synthesized", 'ALTER TABLE user_profile ADD COLUMN "ai_synthesized" INTEGER DEFAULT 0'),
            ("user_profile", "rubric_focus", 'ALTER TABLE user_profile ADD COLUMN "rubric_focus" TEXT DEFAULT ""'),
            ("user_profile", "custom_skills_json", 'ALTER TABLE user_profile ADD COLUMN "custom_skills_json" TEXT DEFAULT "[]"'),
            ("user_profile", "excluded_skills_json", 'ALTER TABLE user_profile ADD COLUMN "excluded_skills_json" TEXT DEFAULT "[]"'),
        ]
        for tbl, col, stmt in migrations:
            cols = existing_prof_cols if tbl == "user_profile" else existing_job_cols
            if col not in cols:
                try:
                    c.execute(stmt)
                except sqlite3.OperationalError:
                    pass

        # Secondary indexes for fast filtering, history sorting, and repost lookups
        indexes = [
            'CREATE INDEX IF NOT EXISTS idx_jobs_company_lower ON jobs(LOWER("Company"));',
            'CREATE INDEX IF NOT EXISTS idx_jobs_timestamp ON jobs("Timestamp" DESC);',
            'CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs("Application Status");',
            'CREATE INDEX IF NOT EXISTS idx_seen_company_lower ON seen_postings(LOWER("company"));',
            'CREATE INDEX IF NOT EXISTS idx_scraper_company_lower ON scraper_results(LOWER("company"));',
            'CREATE INDEX IF NOT EXISTS idx_seen_url ON seen_postings("url");',
        ]
        for idx_stmt in indexes:
            try:
                c.execute(idx_stmt)
            except sqlite3.OperationalError:
                pass
            
        conn.commit()
        clear_repost_cache()
    finally:
        conn.close()
    _secure_db_file_permissions()

DOC_COLUMNS = (
    "Tailored Resume",
    "Cover Letter",
    "Application QA",
    "Interview Prep",
    "Followup Note",
    "Outreach Message",
    "Company Intel",
    "Reviewer Audit",
)
PROTECTED_STATUSES = frozenset({"Applied", "Interviewing", "Waitlisted", "Offer"})

SUMMARY_COLUMNS = (
    '"URL", "Timestamp", "Position", "Company", "Deadline", "Eligible", '
    '"Disqualification Reason", "Score", "Technical Score", "Experience Score", '
    '"Behavioral Score", "Career Score", "Location Gate", "Eligibility Gate", '
    '"Summary", "Matching Skills", "Missing Skills", "Red Flags", '
    '"Application Status", "Matched Resumes", "Status Updated", "Applied Date", "Source", '
    'CASE WHEN ' + ' OR '.join(
        f'COALESCE(TRIM("{c}"), \'\') != \'\''
        for c in DOC_COLUMNS
    ) + ' THEN 1 ELSE 0 END AS "_has_docs"'
)

def load_job_details(urls: list[str]) -> dict[str, dict]:
    """Loads full job rows (including documents and Job Text) for a batch of URLs in one DB connection."""
    clean_urls = list(dict.fromkeys((u or "").strip() for u in (urls or []) if (u or "").strip()))
    if not clean_urls:
        return {}
    conn = get_connection()
    results: dict[str, dict] = {}
    try:
        conn.row_factory = sqlite3.Row
        chunk_size = 500
        for i in range(0, len(clean_urls), chunk_size):
            chunk = clean_urls[i:i + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(f'SELECT * FROM jobs WHERE "URL" IN ({placeholders})', tuple(chunk)).fetchall()
            for row in rows:
                d = {k: ("" if v is None else v) for k, v in dict(row).items()}
                if d.get("URL"):
                    results[d["URL"]] = d
        return results
    except Exception as e:
        print(f"[Database Error] Batch job detail load failed: {e}")
        return results
    finally:
        conn.close()


def load_job_detail(url: str) -> dict:
    """Loads the full row (documents and Job Text included) for a single job URL."""
    clean = (url or "").strip()
    if not clean:
        return {}
    return load_job_details([clean]).get(clean, {})


def load_all_jobs(summary_only: bool = False):
    conn = get_connection()
    try:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        query = f'SELECT {SUMMARY_COLUMNS} FROM jobs ORDER BY rowid DESC' if summary_only else 'SELECT * FROM jobs ORDER BY rowid DESC'
        cur.execute(query)
        rows = cur.fetchall()
        int_cols = ("Score", "Technical Score", "Experience Score", "Behavioral Score", "Career Score")
        records = []
        for r in rows:
            d = dict(r)
            for k, v in d.items():
                if v is None:
                    d[k] = ""
            if "Eligible" in d:
                d["Eligible"] = bool(d["Eligible"]) if d["Eligible"] != "" else True
            for col in int_cols:
                if col in d:
                    try:
                        d[col] = int(d[col]) if d[col] != "" else 0
                    except (ValueError, TypeError):
                        d[col] = 0
            records.append(d)
    except Exception as e:
        print(f"[Database Error] History load failed: {e}")
        records = []
    finally:
        conn.close()
    return records


def save_user_profile(profile_data: dict) -> bool:
    """Persists the user's career compass profile to SQLite and local JSON backup."""
    if not profile_data or not isinstance(profile_data, dict):
        return False

    # Write JSON fallback
    try:
        atomic_write_json(PROFILE_JSON_FILE, profile_data)
    except Exception:
        pass

    conn = get_connection()
    try:
        now_ts = datetime.now().strftime("%Y-%m-%d %H:%M")
        arch_title = profile_data.get("industry_title") or profile_data.get("archetype_title", "")
        arch_desc = profile_data.get("industry_description") or profile_data.get("archetype_description", "")
        with conn:
            conn.execute('''
                INSERT INTO user_profile (
                    "id", "primary_domain", "secondary_domain", "primary_title", "secondary_title",
                    "archetype_title", "archetype_description", "scores_json", "keywords_json",
                    "custom_skills_json", "search_queries_json", "compliance_gates_json",
                    "adapted_prompt", "updated_at", "ai_synthesized", "rubric_focus", "excluded_skills_json"
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT("id") DO UPDATE SET
                    "primary_domain" = excluded."primary_domain",
                    "secondary_domain" = excluded."secondary_domain",
                    "primary_title" = excluded."primary_title",
                    "secondary_title" = excluded."secondary_title",
                    "archetype_title" = excluded."archetype_title",
                    "archetype_description" = excluded."archetype_description",
                    "scores_json" = excluded."scores_json",
                    "keywords_json" = excluded."keywords_json",
                    "custom_skills_json" = excluded."custom_skills_json",
                    "search_queries_json" = excluded."search_queries_json",
                    "compliance_gates_json" = excluded."compliance_gates_json",
                    "adapted_prompt" = excluded."adapted_prompt",
                    "updated_at" = excluded."updated_at",
                    "ai_synthesized" = excluded."ai_synthesized",
                    "rubric_focus" = excluded."rubric_focus",
                    "excluded_skills_json" = excluded."excluded_skills_json"
            ''', (
                "default_user",
                profile_data.get("primary_domain", ""),
                profile_data.get("secondary_domain", "") or "",
                profile_data.get("primary_title", ""),
                profile_data.get("secondary_title", ""),
                arch_title,
                arch_desc,
                json.dumps(profile_data.get("scores", {})),
                json.dumps(profile_data.get("keywords", [])),
                json.dumps(profile_data.get("custom_skills", [])),
                json.dumps(profile_data.get("search_queries", [])),
                json.dumps(profile_data.get("compliance_gates", [])),
                profile_data.get("adapted_prompt", ""),
                now_ts,
                1 if profile_data.get("ai_synthesized") else 0,
                profile_data.get("rubric_focus", ""),
                json.dumps(profile_data.get("excluded_skills", []))
            ))
        return True
    except Exception as e:
        print(f"[Database Error] User profile save failed: {e}")
        return False
    finally:
        conn.close()


def _has_valid_profile_data(data: any) -> bool:
    """Returns True only when a profile dict contains a real title or domain (ignores empty `{}` Docker stubs)."""
    if not isinstance(data, dict):
        return False
    return bool(
        str(data.get("industry_title") or "").strip()
        or str(data.get("archetype_title") or "").strip()
        or str(data.get("primary_domain") or "").strip()
    )


def load_user_profile() -> dict | None:
    """Loads the user's career compass profile from SQLite, falling back to local JSON if present."""
    conn = get_connection()
    try:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute('SELECT * FROM user_profile WHERE "id" = ?', ("default_user",))
        row = cur.fetchone()
        if row:
            d = dict(row)
            arch_title = d.get("archetype_title", "")
            arch_desc = d.get("archetype_description", "")
            return {
                "primary_domain": d.get("primary_domain", ""),
                "secondary_domain": d.get("secondary_domain", "") or None,
                "primary_title": d.get("primary_title", ""),
                "secondary_title": d.get("secondary_title", ""),
                "industry_title": arch_title,
                "archetype_title": arch_title,
                "industry_description": arch_desc,
                "archetype_description": arch_desc,
                "scores": json.loads(d.get("scores_json") or "{}"),
                "keywords": json.loads(d.get("keywords_json") or "[]"),
                "custom_skills": json.loads(d.get("custom_skills_json") or "[]"),
                "search_queries": json.loads(d.get("search_queries_json") or "[]"),
                "compliance_gates": json.loads(d.get("compliance_gates_json") or "[]"),
                "adapted_prompt": d.get("adapted_prompt", ""),
                "updated_at": d.get("updated_at", ""),
                "ai_synthesized": bool(d.get("ai_synthesized", 0)),
                "rubric_focus": d.get("rubric_focus", ""),
                "excluded_skills": json.loads(d["excluded_skills_json"]) if "excluded_skills_json" in d.keys() and d["excluded_skills_json"] else [],
            }
    except Exception as e:
        print(f"[Database Warning] Profile load from DB failed, trying JSON fallback: {e}")
    finally:
        conn.close()

    if os.path.exists(PROFILE_JSON_FILE):
        try:
            with open(PROFILE_JSON_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if _has_valid_profile_data(data):
                    data.setdefault("custom_skills", [])
                    data.setdefault("excluded_skills", [])
                    # Self-heal SQLite database if row was missing or cleared
                    try:
                        save_user_profile(data)
                    except Exception:
                        pass
                    return data
        except Exception:
            pass
    return None


def get_setting(key: str, default: str = "") -> str:
    """Retrieves an application setting from SQLite, falling back to app_settings.json if present."""
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute('SELECT "value" FROM app_settings WHERE "key" = ?', (key,))
        row = cur.fetchone()
        if row is not None and row[0] is not None:
            return str(row[0])
    except Exception as e:
        print(f"[Database Warning] Error loading setting '{key}' from DB: {e}")
    finally:
        conn.close()

    # JSON fallback
    if os.path.exists(SETTINGS_JSON_FILE):
        try:
            with open(SETTINGS_JSON_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict) and key in data:
                    return str(data[key])
        except Exception:
            pass

    return default


def set_setting(key: str, value: str) -> bool:
    """Persists an application setting to SQLite and app_settings.json atomically."""
    clean_val = str(value)
    now_ts = datetime.now().strftime("%Y-%m-%d %H:%M")

    # Update JSON fallback under lock so concurrent writes cannot drop keys
    with _SETTINGS_FILE_LOCK:
        settings_data = {}
        if os.path.exists(SETTINGS_JSON_FILE):
            try:
                with open(SETTINGS_JSON_FILE, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    if isinstance(loaded, dict):
                        settings_data = loaded
            except Exception:
                settings_data = {}
        settings_data[key] = clean_val
        try:
            atomic_write_json(SETTINGS_JSON_FILE, settings_data)
        except Exception:
            pass

    conn = get_connection()
    try:
        with conn:
            conn.execute('''
                INSERT INTO app_settings ("key", "value", "updated_at")
                VALUES (?, ?, ?)
                ON CONFLICT("key") DO UPDATE SET
                    "value" = excluded."value",
                    "updated_at" = excluded."updated_at"
            ''', (key, clean_val, now_ts))
        return True
    except Exception as e:
        print(f"[Database Error] Error saving setting '{key}': {e}")
        return False
    finally:
        conn.close()


def get_schema_version() -> int:
    """Returns the persisted schema version from `schema_meta` (or SCHEMA_VERSION fallback)."""
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute('SELECT "value" FROM schema_meta WHERE "key" = ?', ("schema_version",))
        row = cur.fetchone()
        if row and row[0]:
            return int(str(row[0]).strip())
    except Exception:
        pass
    finally:
        conn.close()
    return SCHEMA_VERSION


def get_all_settings() -> dict[str, str]:
    """Returns all key/value pairs from `app_settings`."""
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute('SELECT "key", "value" FROM app_settings ORDER BY "key" ASC')
        return {str(r[0]): ("" if r[1] is None else str(r[1])) for r in cur.fetchall() if r[0]}
    except Exception as e:
        print(f"[Database Warning] Error loading all settings: {e}")
        return {}
    finally:
        conn.close()


def load_resumes_db() -> dict[str, str]:
    """Loads ordered named resumes from the SQLite `resumes` table."""
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute('SELECT "name", "content" FROM resumes ORDER BY "sort_order" ASC, "name" ASC')
        resumes: dict[str, str] = {}
        for name, content in cur.fetchall():
            clean_name = str(name or "").strip()
            clean_content = str(content or "")
            if clean_name and clean_content.strip():
                resumes[clean_name] = clean_content
        return resumes
    except Exception as e:
        print(f"[Database Warning] Error loading resumes from DB: {e}")
        return {}
    finally:
        conn.close()


def save_resumes_db(resumes_dict: dict[str, str]) -> bool:
    """Persists the ordered named resumes mapping into the SQLite `resumes` table."""
    now_ts = datetime.now().strftime("%Y-%m-%d %H:%M")
    clean_items = [
        (str(k).strip(), str(v))
        for k, v in (resumes_dict or {}).items()
        if str(k).strip() and str(v).strip()
    ]
    conn = get_connection()
    try:
        with conn:
            conn.execute("DELETE FROM resumes")
            for idx, (name, content) in enumerate(clean_items):
                conn.execute(
                    '''
                    INSERT INTO resumes ("name", "content", "sort_order", "updated_at")
                    VALUES (?, ?, ?, ?)
                    ''',
                    (name, content, idx, now_ts),
                )
        return True
    except Exception as e:
        print(f"[Database Error] Error saving resumes to DB: {e}")
        return False
    finally:
        conn.close()


def load_prompt_presets_db() -> dict[str, str]:
    """Loads ordered saved prompt presets from the SQLite `prompt_presets` table."""
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute('SELECT "name", "prompt_text" FROM prompt_presets ORDER BY "sort_order" ASC, "name" ASC')
        presets: dict[str, str] = {}
        for name, prompt_text in cur.fetchall():
            clean_name = str(name or "").strip()
            if clean_name:
                presets[clean_name] = str(prompt_text or "")
        return presets
    except Exception as e:
        print(f"[Database Warning] Error loading prompt presets from DB: {e}")
        return {}
    finally:
        conn.close()


def save_prompt_presets_db(presets_dict: dict[str, str]) -> bool:
    """Persists saved prompt presets into the SQLite `prompt_presets` table."""
    now_ts = datetime.now().strftime("%Y-%m-%d %H:%M")
    clean_items = [
        (str(k).strip(), str(v or ""))
        for k, v in (presets_dict or {}).items()
        if str(k).strip()
    ]
    conn = get_connection()
    try:
        with conn:
            conn.execute("DELETE FROM prompt_presets")
            for idx, (name, prompt_text) in enumerate(clean_items):
                conn.execute(
                    '''
                    INSERT INTO prompt_presets ("name", "prompt_text", "sort_order", "updated_at")
                    VALUES (?, ?, ?, ?)
                    ''',
                    (name, prompt_text, idx, now_ts),
                )
        return True
    except Exception as e:
        print(f"[Database Error] Error saving prompt presets to DB: {e}")
        return False
    finally:
        conn.close()


def is_onboarding_completed() -> bool:
    """
    Returns True if onboarding was previously marked completed,
    or if user has existing profile or job records.
    Automatically marks onboarding completed if existing data is detected.
    """
    flag = get_setting("onboarding_completed", "")
    if flag.lower() in ("true", "1", "yes"):
        return True
    if flag.lower() in ("false", "0", "no"):
        return False

    # Retroactive detection for existing users: profile or jobs present
    try:
        prof_file = globals().get("PROFILE_JSON_FILE", "profile_alignment.json")
        if os.path.exists(prof_file):
            try:
                with open(prof_file, "r", encoding="utf-8") as pf:
                    prof_data = json.load(pf)
                if _has_valid_profile_data(prof_data):
                    mark_onboarding_completed()
                    return True
            except Exception:
                pass
        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM jobs")
            row = cur.fetchone()
            if row and row[0] > 0:
                mark_onboarding_completed()
                return True
            cur.execute("SELECT COUNT(*) FROM user_profile WHERE archetype_title != ''")
            row = cur.fetchone()
            if row and row[0] > 0:
                mark_onboarding_completed()
                return True
        finally:
            conn.close()
    except Exception:
        pass

    return False


def mark_onboarding_completed() -> bool:
    """Persists onboarding_completed flag to SQLite and app_settings.json."""
    return set_setting("onboarding_completed", "true")


def reset_onboarding_status() -> bool:
    """Allows a user to explicitly reset their onboarding status if they want to re-run setup."""
    return set_setting("onboarding_completed", "false")


def extract_linkedin_job_id(input_str: any) -> str | None:
    """Extracts numeric LinkedIn job ID from any URL, URN, or slug format."""
    if not input_str or not isinstance(input_str, str):
        return None
    trimmed = input_str.strip()
    if not trimmed:
        return None
    urn_match = re.search(r"urn:li:(?:fsd_)?jobPosting:(\d{6,})", trimmed)
    if urn_match:
        return urn_match.group(1)
    if re.match(r"^\d{6,}$", trimmed):
        return trimmed
    has_scheme = bool(re.match(r"^https?://", trimmed, re.I))
    if has_scheme or re.match(r"^[a-z0-9.-]+\.[a-z]{2,}(/|$)", trimmed, re.I):
        try:
            parsed = urlparse(trimmed if has_scheme else f"https://{trimmed}")
        except Exception:
            return None
        hostname = parsed.hostname or ""
        if not _LINKEDIN_HOST_RE.search(hostname):
            return None
        path_match = re.search(r"/jobs/view/(?:[^/]*-)?(\d{6,})/?$", parsed.path)
        if path_match:
            return path_match.group(1)
        qs_lower = {k.lower(): v for k, v in parse_qs(parsed.query).items()}
        for param_name in ("currentjobid", "jobid"):
            vals = qs_lower.get(param_name)
            if vals:
                cid = vals[0].strip()
                if re.match(r"^\d{6,}$", cid):
                    return cid
        return None
    slug_match = re.match(r"^[a-z0-9-]*-(\d{6,})$", trimmed, re.I)
    return slug_match.group(1) if slug_match else None


def extract_indeed_job_key(input_str: any) -> str | None:
    """Extracts canonical Indeed job key (`jk` / `vjk`) from an Indeed URL."""
    if not input_str or not isinstance(input_str, str):
        return None
    trimmed = input_str.strip()
    if not trimmed:
        return None
    has_scheme = bool(re.match(r"^https?://", trimmed, re.I))
    if not (has_scheme or re.match(r"^[a-z0-9.-]+\.[a-z]{2,}(/|$)", trimmed, re.I)):
        return None
    try:
        parsed = urlparse(trimmed if has_scheme else f"https://{trimmed}")
    except Exception:
        return None
    hostname = parsed.hostname or ""
    if not _INDEED_HOST_RE.search(hostname):
        return None
    qs_lower = {k.lower(): v for k, v in parse_qs(parsed.query).items()}
    for param_name in ("vjk", "jk"):
        vals = qs_lower.get(param_name)
        if vals:
            key = vals[0].strip()
            if re.match(r"^[a-zA-Z0-9_-]{8,32}$", key):
                return key.lower()
    return None


def normalize_job_url(url: any) -> str:
    """Normalizes a job URL by stripping tracking params and trailing slashes while preserving job-ID query params."""
    if not url or not isinstance(url, str):
        return ""
    clean = url.strip()
    if not clean:
        return ""
    indeed_jk = extract_indeed_job_key(clean)
    if indeed_jk:
        try:
            has_scheme = bool(re.match(r"^https?://", clean, re.I))
            parsed = urlparse(clean if has_scheme else f"https://{clean}")
            host = (parsed.hostname or "www.indeed.com").lower()
            if host.startswith("indeed."):
                host = f"www.{host}"
            elif host.startswith("m.indeed."):
                host = f"www.{host[2:]}"
            return f"https://{host}/viewjob?jk={indeed_jk}"
        except Exception:
            pass
    base, _, rest = clean.partition("?")
    base = base.split("#")[0].rstrip("/").lower()
    if not rest:
        return base
    query_part = rest.split("#")[0]
    kept = sorted(
        (k.lower(), v.strip())
        for k, v in parse_qsl(query_part, keep_blank_values=False)
        if k.lower() in _JOB_ID_QUERY_PARAMS
        and v.strip()
        and not base.endswith(f"/{v.strip().lower()}")
    )
    return f"{base}?{urlencode(kept)}" if kept else base


def load_evaluated_job_identifiers() -> tuple[set, set]:
    """Returns (normalized_urls_set, linkedin_job_ids_set) for all evaluated jobs in `jobs`."""
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute('SELECT "URL" FROM jobs')
        raw_urls = [row[0] for row in cursor.fetchall() if row[0]]
    except Exception:
        raw_urls = []
    finally:
        conn.close()

    normalized_urls = set()
    linkedin_ids = set()
    for u in raw_urls:
        norm = normalize_job_url(u)
        if norm:
            normalized_urls.add(norm)
        lid = extract_linkedin_job_id(u)
        if lid:
            linkedin_ids.add(lid)
    return normalized_urls, linkedin_ids


def load_seen_job_identifiers() -> tuple[set, set]:
    """Returns (normalized_urls_set, linkedin_job_ids_set) for all seen postings in `seen_postings`."""
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute('SELECT "id", "url" FROM seen_postings')
        rows = cursor.fetchall()
    except Exception:
        rows = []
    finally:
        conn.close()

    normalized_urls = set()
    linkedin_ids = set()
    for pid, u in rows:
        if pid:
            lid = extract_linkedin_job_id(pid)
            if lid:
                linkedin_ids.add(lid)
            else:
                norm_pid = normalize_job_url(pid)
                if norm_pid:
                    normalized_urls.add(norm_pid)
        if u:
            norm = normalize_job_url(u)
            if norm:
                normalized_urls.add(norm)
            lid = extract_linkedin_job_id(u)
            if lid:
                linkedin_ids.add(lid)
    return normalized_urls, linkedin_ids


def record_seen_postings(postings: list[dict]) -> bool:
    """Persists a batch of discovered postings to `seen_postings`. Returns True on success."""
    if not postings:
        return True
    conn = None
    try:
        conn = get_connection()
        now_ts = datetime.now().isoformat()
        records = []
        for p in postings:
            if not isinstance(p, dict):
                continue
            raw_url = p.get("url") or p.get("original_url") or ""
            lid = extract_linkedin_job_id(p.get("id") or raw_url)
            pid = lid or p.get("id") or normalize_job_url(raw_url)
            if not pid:
                continue
            records.append((
                str(pid),
                str(raw_url),
                str(p.get("title") or ""),
                str(p.get("company") or ""),
                str(p.get("location") or ""),
                str(p.get("date") or ""),
                str(p.get("source_board") or p.get("source") or ""),
                now_ts
            ))
        with conn:
            conn.executemany('''
                INSERT OR REPLACE INTO seen_postings
                ("id", "url", "title", "company", "location", "date", "source", "seen_at")
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ''', records)
        clear_repost_cache()
        return True
    except Exception as e:
        print(f"[Database Error] Failed to record seen postings: {e}")
        return False
    finally:
        if conn is not None:
            conn.close()


def classify_posting(
    job_or_url: any,
    eval_urls: set,
    eval_li_ids: set,
    seen_urls: set,
    seen_li_ids: set
) -> str:
    """Classifies a job posting or URL as 'evaluated', 'seen', or 'new'."""
    raw_url = ""
    job_id = None
    if isinstance(job_or_url, dict):
        raw_url = job_or_url.get("url") or job_or_url.get("original_url") or ""
        job_id = job_or_url.get("id")
    elif isinstance(job_or_url, str):
        raw_url = job_or_url

    lid = extract_linkedin_job_id(job_id or raw_url)
    norm_url = normalize_job_url(raw_url)

    # 1. Evaluated check has top priority
    if lid and lid in eval_li_ids:
        return "evaluated"
    if norm_url and norm_url in eval_urls:
        return "evaluated"

    # 2. Seen check
    if lid and lid in seen_li_ids:
        return "seen"
    if norm_url and norm_url in seen_urls:
        return "seen"

    # 3. Otherwise new
    return "new"


def save_scraper_results(postings: list[dict], source_label: str = "", clear_existing: bool = False) -> bool:
    """Persists or appends active scraper results to `scraper_results`. Returns True on success."""
    conn = None
    try:
        conn = get_connection()
        now_ts = datetime.now().isoformat()
        records = []
        for p in postings:
            if not isinstance(p, dict):
                continue
            raw_url = p.get("url") or p.get("original_url") or ""
            lid = extract_linkedin_job_id(p.get("id") or raw_url)
            pid = lid or p.get("id") or normalize_job_url(raw_url)
            if not pid:
                continue
            payload = json.dumps(p)
            records.append((
                str(pid),
                str(raw_url),
                str(p.get("title") or ""),
                str(p.get("company") or ""),
                str(p.get("location") or ""),
                str(p.get("date") or ""),
                str(source_label or p.get("source_board") or p.get("source") or ""),
                str(p.get("status") or "new"),
                payload,
                now_ts
            ))
        with conn:
            if clear_existing:
                conn.execute("DELETE FROM scraper_results")
            conn.executemany('''
                INSERT INTO scraper_results
                ("id", "url", "title", "company", "location", "date", "source", "status", "payload_json", "scraped_at")
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT("id") DO UPDATE SET
                    "url" = excluded."url",
                    "title" = excluded."title",
                    "company" = excluded."company",
                    "location" = excluded."location",
                    "date" = excluded."date",
                    "source" = excluded."source",
                    "payload_json" = excluded."payload_json",
                    "scraped_at" = excluded."scraped_at",
                    "status" = CASE
                        WHEN scraper_results."status" IN ('evaluated', 'seen') THEN scraper_results."status"
                        ELSE excluded."status"
                    END
            ''', records)
        clear_repost_cache()
        return True
    except Exception as e:
        print(f"[Database Error] Failed to save scraper results: {e}")
        return False
    finally:
        if conn is not None:
            conn.close()


def load_scraper_results() -> list[dict]:
    """Loads the persisted active scraper results from `scraper_results`."""
    conn = get_connection()
    try:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute('SELECT "id", "url", "title", "company", "location", "date", "source", "status", "payload_json" FROM scraper_results ORDER BY rowid ASC')
        rows = cursor.fetchall()
        results = []
        for r in rows:
            payload_json = r["payload_json"]
            if payload_json:
                try:
                    d = json.loads(payload_json)
                    if r["status"]:
                        d["status"] = r["status"]
                    if r["source"] and "source" not in d:
                        d["source"] = r["source"]
                    results.append(d)
                    continue
                except Exception:
                    pass
            results.append({
                "id": r["id"],
                "url": r["url"],
                "title": r["title"] or "(Untitled Role)",
                "company": r["company"] or "Unknown Company",
                "location": r["location"] or "",
                "date": r["date"] or "",
                "source": r["source"] or "LinkedIn",
                "source_board": r["source"] or "LinkedIn",
                "status": r["status"] or "new"
            })
        return results
    except Exception as e:
        print(f"[Database Error] Failed to load scraper results: {e}")
        return []
    finally:
        conn.close()


def clear_scraper_results(source: str | None = None) -> None:
    """Wipes the active scraper results queue from `scraper_results`, optionally filtered by source."""
    conn = get_connection()
    try:
        with conn:
            if source:
                conn.execute('DELETE FROM scraper_results WHERE "source" = ?', (source,))
            else:
                conn.execute("DELETE FROM scraper_results")
        clear_repost_cache()
    except Exception as e:
        print(f"[Database Error] Failed to clear scraper results: {e}")
    finally:
        conn.close()

def _resolve_canonical_job_url(conn: sqlite3.Connection, raw_url: str) -> str:
    """Resolves an incoming job URL to an existing matching key (by normalized URL or LinkedIn ID) to avoid duplicate rows."""
    clean = (raw_url or "").strip()
    if not clean:
        return ""
    incoming_lid = extract_linkedin_job_id(clean)
    incoming_norm = normalize_job_url(clean)

    # Check exact match first via PRIMARY KEY index
    cur = conn.execute('SELECT "URL" FROM jobs WHERE "URL" = ?', (clean,))
    exact = cur.fetchone()
    if exact:
        return exact[0]

    # Check existing rows for normalized URL or LinkedIn job ID match
    if incoming_norm or incoming_lid:
        for (existing_url,) in conn.execute('SELECT "URL" FROM jobs'):
            if not existing_url:
                continue
            if incoming_lid and extract_linkedin_job_id(existing_url) == incoming_lid:
                return existing_url
            if incoming_norm and normalize_job_url(existing_url) == incoming_norm:
                return existing_url

    if incoming_lid:
        return f"https://www.linkedin.com/jobs/view/{incoming_lid}"
    if extract_indeed_job_key(clean) and incoming_norm:
        return incoming_norm
    if clean.lower().startswith(("http://", "https://")):
        return clean.rstrip("/")
    return clean


def save_job_result(match_data):
    """
    Persists or updates an evaluated job posting using a non-destructive UPSERT.
    If the URL already exists in the database (including query-param or trailing-slash
    variants), updates the evaluation scores and metadata while preserving any existing
    generated documents and non-default 'Application Status'.
    """
    conn = get_connection()
    try:
        with conn:
            resolved_url = _resolve_canonical_job_url(conn, str(match_data.get("URL") or ""))
            conn.execute('''
                INSERT INTO jobs (
                    "Timestamp", "Position", "Company", "Deadline", "URL",
                    "Eligible", "Disqualification Reason", "Score",
                    "Technical Score", "Experience Score", "Behavioral Score", "Career Score",
                    "Location Gate", "Eligibility Gate",
                    "Summary", "Matching Skills", "Missing Skills", "Red Flags",
                    "Job Text", "Application Status", "Matched Resumes", "Source"
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT("URL") DO UPDATE SET
                    "Timestamp" = excluded."Timestamp",
                    "Position" = excluded."Position",
                    "Company" = CASE WHEN excluded."Company" != '' THEN excluded."Company" ELSE jobs."Company" END,
                    "Deadline" = CASE WHEN excluded."Deadline" != '' THEN excluded."Deadline" ELSE jobs."Deadline" END,
                    "Eligible" = excluded."Eligible",
                    "Disqualification Reason" = excluded."Disqualification Reason",
                    "Score" = excluded."Score",
                    "Technical Score" = excluded."Technical Score",
                    "Experience Score" = excluded."Experience Score",
                    "Behavioral Score" = excluded."Behavioral Score",
                    "Career Score" = excluded."Career Score",
                    "Location Gate" = excluded."Location Gate",
                    "Eligibility Gate" = excluded."Eligibility Gate",
                    "Summary" = excluded."Summary",
                    "Matching Skills" = excluded."Matching Skills",
                    "Missing Skills" = excluded."Missing Skills",
                    "Red Flags" = excluded."Red Flags",
                    "Job Text" = excluded."Job Text",
                    "Application Status" = CASE
                        WHEN jobs."Application Status" IS NOT NULL
                             AND jobs."Application Status" != ''
                             AND jobs."Application Status" != 'Not Applied'
                        THEN jobs."Application Status"
                        ELSE excluded."Application Status"
                    END,
                    "Matched Resumes" = CASE
                        WHEN excluded."Matched Resumes" != '' THEN excluded."Matched Resumes"
                        ELSE jobs."Matched Resumes"
                    END,
                    "Source" = excluded."Source"
            ''', (
                match_data.get("Timestamp"),
                match_data.get("Position"),
                match_data.get("Company", ""),
                match_data.get("Deadline", ""),
                resolved_url,
                match_data.get("Eligible"),
                match_data.get("Disqualification Reason"),
                int(match_data.get("Score") or 0),
                int(match_data.get("Technical Score") or 0),
                int(match_data.get("Experience Score") or 0),
                int(match_data.get("Behavioral Score") or 0),
                int(match_data.get("Career Score") or 0),
                match_data.get("Location Gate", "PASS"),
                match_data.get("Eligibility Gate", "PASS"),
                match_data.get("Summary"),
                match_data.get("Matching Skills"),
                match_data.get("Missing Skills"),
                match_data.get("Red Flags"),
                match_data.get("Job Text"),
                match_data.get("Application Status", "Not Applied"),
                match_data.get("Matched Resumes", ""),
                match_data.get("Source", "Manual")
            ))
            # Keep any matching scraper_results queue row in sync with evaluated status
            raw_url = str(match_data.get("URL") or "").strip()
            lid = extract_linkedin_job_id(resolved_url or raw_url)
            url_variants = {u for u in (resolved_url, raw_url, resolved_url.rstrip("/"), raw_url.rstrip("/")) if u}
            conds = []
            upd_params = []
            if lid:
                conds.append('"id" = ?')
                upd_params.append(str(lid))
            for uv in sorted(url_variants):
                conds.append('"url" = ?')
                upd_params.append(uv)
            if conds:
                conn.execute(
                    f'UPDATE scraper_results SET "status" = \'evaluated\' WHERE {" OR ".join(conds)}',
                    tuple(upd_params),
                )
        clear_repost_cache()
    finally:
        conn.close()

def update_job_field(url: str, field: str, value: str, max_retries: int = 3) -> bool:
    if field not in ALLOWED_UPDATE_FIELDS:
        raise ValueError(f"Unauthorized field update attempt: '{field}'")
    clean_url = (url or "").strip()
    last_err = None
    for attempt in range(max_retries):
        try:
            conn = get_connection()
            try:
                updated = False
                candidate_urls = [clean_url] if clean_url else []
                if clean_url:
                    alt_url = clean_url.rstrip("/") if clean_url.endswith("/") else clean_url + "/"
                    if alt_url != clean_url:
                        candidate_urls.append(alt_url)
                with conn:
                    for target_url in candidate_urls:
                        if field == "Application Status":
                            now_ts = datetime.now().strftime("%Y-%m-%d %H:%M")
                            if value == "Applied":
                                cur = conn.execute(
                                    'UPDATE jobs SET "Application Status" = ?, "Status Updated" = ?, '
                                    '"Applied Date" = CASE WHEN "Applied Date" IS NULL OR "Applied Date" = \'\' THEN ? ELSE "Applied Date" END '
                                    'WHERE "URL" = ?',
                                    (value, now_ts, now_ts, target_url)
                                )
                            else:
                                cur = conn.execute(
                                    'UPDATE jobs SET "Application Status" = ?, "Status Updated" = ? WHERE "URL" = ?',
                                    (value, now_ts, target_url)
                                )
                        else:
                            cur = conn.execute(f'UPDATE jobs SET "{field}" = ? WHERE "URL" = ?', (value, target_url))
                        if cur.rowcount > 0:
                            updated = True
                            break
                if updated and field in ("Application Status", "Company", "Position"):
                    clear_repost_cache()
                return updated
            finally:
                conn.close()
        except sqlite3.OperationalError as e:
            last_err = e
            if "locked" in str(e).lower() and attempt < max_retries - 1:
                time.sleep(0.05 * (2 ** attempt))
                continue
            raise
    if last_err:
        raise last_err
    return False


def _parse_doc_audits_map(raw_audit: str) -> dict[str, str]:
    """Parses the `Reviewer Audit` column into a per-document-type mapping (backward-compatible with plain Markdown)."""
    text = str(raw_audit or "").strip()
    if not text or text.lower() == "nan":
        return {}
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return {str(k): str(v) for k, v in parsed.items() if v and str(v).strip()}
        except (ValueError, TypeError):
            pass
    first_line = text.splitlines()[0].lower() if text.splitlines() else ""
    inferred_key = "Cover Letter" if "cover letter" in first_line else "Tailored Resume"
    return {inferred_key: text}


def get_doc_audit(raw_audit: str, doc_type: str) -> str:
    """Returns the fact-check audit report for a specific document type (`Tailored Resume` or `Cover Letter`)."""
    return _parse_doc_audits_map(raw_audit).get(doc_type, "")


def set_doc_audit(raw_audit: str, doc_type: str, audit_md: str) -> str:
    """Updates or clears the fact-check audit report for `doc_type` while preserving other document audits."""
    mapping = _parse_doc_audits_map(raw_audit)
    clean_md = str(audit_md or "").strip()
    if clean_md:
        mapping[doc_type] = clean_md
    else:
        mapping.pop(doc_type, None)
    if not mapping:
        return ""
    return json.dumps(mapping, ensure_ascii=False)


def format_all_doc_audits(raw_audit: str) -> str:
    """Formats a stored `Reviewer Audit` column (JSON map or legacy plain Markdown) into readable Markdown."""
    mapping = _parse_doc_audits_map(raw_audit)
    if not mapping:
        return ""
    ordered = []
    for k in ("Tailored Resume", "Cover Letter"):
        if k in mapping:
            ordered.append(mapping[k])
    for k, v in mapping.items():
        if k not in ("Tailored Resume", "Cover Letter"):
            ordered.append(v)
    return "\n\n---\n\n".join(ordered)


def parse_date_safely(ts_str: any) -> datetime | None:
    """Robustly parses timestamps across diverse ISO and human-readable formats."""
    if not ts_str or not isinstance(ts_str, str):
        return None
    s = ts_str.strip()
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%Y/%m/%d %H:%M",
        "%Y/%m/%d",
        "%m/%d/%Y",
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%dT%H:%M:%S",
    ):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass
    m = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", s)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    return None


_parse_timestamp_to_dt = parse_date_safely


_TITLE_STOPWORDS = frozenset({
    "senior", "sr", "junior", "jr", "lead", "staff", "principal", "associate",
    "ii", "iii", "iv", "level", "1", "2", "3", "remote", "hybrid", "onsite",
    "full-time", "part-time", "full", "part", "time", "contract", "intern", "internship",
    "the", "and", "or", "of", "in", "at", "for", "to", "with"
})


def _extract_title_tokens(title: str) -> set[str]:
    """Extracts distinctive role title tokens for repost matching."""
    clean = re.sub(r"[^\w\s-]", " ", (title or "").lower())
    words = set(re.findall(r"\b[a-z]{3,}\b", clean))
    return words - _TITLE_STOPWORDS


_COMPANY_POSTING_INDEX_CACHE: dict[str, list[dict]] | None = None


def _load_company_posting_index() -> dict[str, list[dict]]:
    """Loads all lightweight posting metadata once and indexes by lowercase company name.
    Only caches successful reads so transient database errors never poison repost detection.
    """
    global _COMPANY_POSTING_INDEX_CACHE
    if _COMPANY_POSTING_INDEX_CACHE is not None:
        return _COMPANY_POSTING_INDEX_CACHE

    index: dict[str, list[dict]] = {}
    conn = None
    try:
        conn = get_connection()
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()

        cur.execute(
            'SELECT "URL", "Position", "Company", "Timestamp", "Deadline", "Application Status" FROM jobs WHERE "Company" != \'\''
        )
        for r in cur.fetchall():
            comp = (r["Company"] or "").strip()
            if comp:
                index.setdefault(comp.lower(), []).append({
                    "source_table": "jobs",
                    "url": r["URL"] or "",
                    "title": r["Position"] or "",
                    "company": comp,
                    "date_str": (r["Timestamp"] or "") or (r["Deadline"] or ""),
                    "status": r["Application Status"] or "",
                })

        cur.execute(
            'SELECT "url", "title", "company", "date", "scraped_at" FROM scraper_results WHERE "company" != \'\''
        )
        for r in cur.fetchall():
            comp = (r["company"] or "").strip()
            if comp:
                index.setdefault(comp.lower(), []).append({
                    "source_table": "scraper_results",
                    "url": r["url"] or "",
                    "title": r["title"] or "",
                    "company": comp,
                    "date_str": (r["date"] or "") or (r["scraped_at"] or ""),
                    "status": "Scraped",
                })

        cur.execute(
            'SELECT "url", "title", "company", "date", "seen_at" FROM seen_postings WHERE "company" != \'\''
        )
        for r in cur.fetchall():
            comp = (r["company"] or "").strip()
            if comp:
                index.setdefault(comp.lower(), []).append({
                    "source_table": "seen_postings",
                    "url": r["url"] or "",
                    "title": r["title"] or "",
                    "company": comp,
                    "date_str": (r["date"] or "") or (r["seen_at"] or ""),
                    "status": "Discovered",
                })
        _COMPANY_POSTING_INDEX_CACHE = index
        return index
    except Exception as e:
        print(f"[Database Error] _load_company_posting_index query failed: {e}")
        return {}
    finally:
        if conn is not None:
            conn.close()


def detect_job_reposts(
    company: str,
    role: str,
    current_url: str = "",
    window_days: int = 90
) -> list[dict]:
    """
    Scans evaluated jobs, scraper queue, and seen postings to identify historical
    repostings or stale relistings of the same requisition from the same employer.
    Distinguishes concurrent multiple-openings from temporal relistings (requiring span >= 7 days).
    """
    company_clean = (company or "").strip()
    if not company_clean or company_clean.lower() in ("unknown", "unknown company", "confidential"):
        return []

    role_tokens = _extract_title_tokens(role)
    if not role_tokens:
        return []

    now = datetime.now()

    candidates = _load_company_posting_index().get(company_clean.lower(), [])

    by_posting_key: dict[str, dict] = {}

    for cand in candidates:
        cand_url = cand.get("url", "")
        norm_url = normalize_job_url(cand_url)
        cand_li_id = extract_linkedin_job_id(cand_url)

        cand_tokens = _extract_title_tokens(cand.get("title", ""))
        if not cand_tokens:
            continue
        overlap = role_tokens.intersection(cand_tokens)

        min_role = 1 if len(role_tokens) == 1 else max(2, (len(role_tokens) + 1) // 2)
        min_cand = 1 if len(cand_tokens) == 1 else max(2, (len(cand_tokens) + 1) // 2)
        if len(overlap) >= min_role and len(overlap) >= min_cand:
            dt = _parse_timestamp_to_dt(cand.get("date_str", ""))
            if dt:
                days_ago = (now - dt).days
                if 0 <= days_ago <= window_days:
                    posting_key = cand_li_id or norm_url or cand_url or f"{cand.get('title', '')}_{dt.strftime('%Y-%m-%d')}"
                    event_obj = {
                        "url": cand_url,
                        "title": cand.get("title", ""),
                        "company": cand.get("company", ""),
                        "date": dt.strftime("%Y-%m-%d %H:%M"),
                        "dt": dt,
                        "days_ago": days_ago,
                        "status": cand.get("status", ""),
                        "source_table": cand.get("source_table", ""),
                    }
                    existing = by_posting_key.get(posting_key)
                    if existing is None:
                        by_posting_key[posting_key] = event_obj
                    else:
                        # Same posting across tables (e.g. scraped earlier, evaluated later):
                        # preserve the earliest discovery/posting date and evaluated status
                        if dt < existing["dt"]:
                            existing["dt"] = dt
                            existing["date"] = event_obj["date"]
                            existing["days_ago"] = days_ago
                        if cand.get("source_table") == "jobs" and existing.get("source_table") != "jobs":
                            existing["status"] = event_obj["status"]
                            existing["source_table"] = "jobs"

    matched_events = list(by_posting_key.values())
    if len(matched_events) < 2:
        return []

    matched_events.sort(key=lambda x: x["dt"])
    earliest = matched_events[0]["dt"]
    latest = matched_events[-1]["dt"]
    days_span = (latest - earliest).days

    # Temporal relisting verification requires spanning at least 7 days
    if days_span < 7:
        return []

    reposts = []
    for ev in matched_events:
        reposts.append({
            "url": ev["url"],
            "title": ev["title"],
            "company": ev["company"],
            "date": ev["date"],
            "days_ago": ev["days_ago"],
            "status": ev["status"],
            "days_span": days_span,
            "is_ghost_risk": days_span >= 14,
        })
    return reposts


def clear_repost_cache():
    global _COMPANY_POSTING_INDEX_CACHE
    _COMPANY_POSTING_INDEX_CACHE = None
    try:
        check_repost_risk.cache_clear()
    except Exception:
        pass


@lru_cache(maxsize=512)
def check_repost_risk(company: str, role: str, current_url: str = "", window_days: int = 90) -> dict | None:
    """
    Returns a high-level summary dict if a role is identified as a repost / ghost risk,
    or None if no repost patterns were detected.
    """
    reposts = detect_job_reposts(company, role, current_url, window_days)
    if not reposts:
        return None
    days_span = reposts[0]["days_span"]
    count = len(reposts)
    is_ghost = days_span >= 14 or count >= 3
    return {
        "count": count,
        "days_span": days_span,
        "first_seen": reposts[0]["date"],
        "last_seen": reposts[-1]["date"],
        "is_ghost_risk": is_ghost,
        "badge_text": f"👻 Relisted {count}x over {days_span}d" if is_ghost else f"🔄 Relisted {count}x ({days_span}d span)",
        "reposts": reposts,
    }


def get_pipeline_turnaround_metrics(stale_days: int = 14, jobs: list[dict] | None = None) -> dict:
    """
    Computes turnaround latencies and employer responsiveness metrics across evaluated jobs:
    - Average days to interview invite
    - Average days to rejection
    - Fast responders (< 7 days)
    - Stale / Ghosted applications (> stale_days with no response)
    """
    all_jobs = jobs if jobs is not None else load_all_jobs(summary_only=True)
    interview_latencies = []
    rejection_latencies = []
    ghosted_count = 0
    now = datetime.now()

    for j in all_jobs:
        status = (j.get("Application Status") or "").strip()
        status_lower = status.lower()
        applied_str = j.get("Applied Date", "")
        status_up_str = j.get("Status Updated", "") or j.get("Timestamp", "")

        app_dt = _parse_timestamp_to_dt(applied_str)
        if not app_dt and any(k in status_lower for k in ("applied", "interview", "offer", "waitlist", "reject")):
            if status_lower != "not applied":
                app_dt = _parse_timestamp_to_dt(j.get("Timestamp", ""))

        if app_dt:
            up_dt = _parse_timestamp_to_dt(status_up_str) or now
            delta_days = max(0, (up_dt - app_dt).days)

            if "reject" in status_lower:
                rejection_latencies.append(delta_days)
            elif any(k in status_lower for k in ("interview", "offer", "waitlist")):
                interview_latencies.append(delta_days)
            elif status == "Applied":
                wait_days = (now - app_dt).days
                if wait_days >= stale_days:
                    ghosted_count += 1

    avg_interview = sum(interview_latencies) / len(interview_latencies) if interview_latencies else 0.0
    avg_rejection = sum(rejection_latencies) / len(rejection_latencies) if rejection_latencies else 0.0

    return {
        "avg_interview_days": round(avg_interview, 1),
        "avg_rejection_days": round(avg_rejection, 1),
        "total_interviewed": len(interview_latencies),
        "total_rejected": len(rejection_latencies),
        "ghosted_14d_count": ghosted_count,
    }

def clear_all_history():
    conn = get_connection()
    try:
        with conn:
            conn.execute("DELETE FROM jobs")
            conn.execute("UPDATE scraper_results SET status = 'new' WHERE status = 'evaluated'")
        clear_repost_cache()
    finally:
        conn.close()


def job_has_saved_documents(job: dict) -> bool:
    """Returns True if the job has any generated document content."""
    if job.get("_has_docs"):
        return True
    for col in DOC_COLUMNS:
        val = job.get(col)
        if val and str(val).strip() and str(val).strip().lower() != "nan":
            return True
    return False


def job_has_saved_work(job: dict) -> bool:
    """Returns True if the job has an active application status or any generated documents."""
    if (job.get("Application Status") or "").strip() in PROTECTED_STATUSES:
        return True
    return job_has_saved_documents(job)


def delete_jobs_by_urls(urls: list[str], keep_seen: bool = True) -> int:
    """
    Deletes specified job URLs from `jobs` (with trailing-slash resilience).
    When keep_seen=True, records deleted postings in `seen_postings` and sets their
    `scraper_results` status to 'seen' so future searches skip them.
    """
    candidate_urls = set()
    for u in urls or []:
        clean = (u or "").strip()
        if clean:
            candidate_urls.add(clean)
            candidate_urls.add(clean.rstrip("/") if clean.endswith("/") else clean + "/")
    if not candidate_urls:
        return 0

    candidate_list = list(candidate_urls)
    chunk_size = 500
    conn = get_connection()
    matched_rows = []
    try:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        seen_exact_urls = set()
        for i in range(0, len(candidate_list), chunk_size):
            chunk = candidate_list[i:i + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            cur.execute(
                f'SELECT "URL", "Position", "Company", "Timestamp", "Source" FROM jobs WHERE "URL" IN ({placeholders})',
                tuple(chunk),
            )
            for r in cur.fetchall():
                row_dict = dict(r)
                row_url = row_dict.get("URL")
                if row_url and row_url not in seen_exact_urls:
                    seen_exact_urls.add(row_url)
                    matched_rows.append(row_dict)
        if not matched_rows:
            return 0

        exact_urls = [r["URL"] for r in matched_rows if r.get("URL")]
        target_scraper_status = "seen" if keep_seen else "new"

        with conn:
            for i in range(0, len(exact_urls), chunk_size):
                chunk = exact_urls[i:i + chunk_size]
                del_placeholders = ",".join("?" for _ in chunk)
                conn.execute(f'DELETE FROM jobs WHERE "URL" IN ({del_placeholders})', tuple(chunk))
            for u in exact_urls:
                lid = extract_linkedin_job_id(u)
                norm_u = normalize_job_url(u)
                conditions = ['"url" = ?']
                upd_params = [target_scraper_status, u]
                if norm_u and norm_u != u:
                    conditions.append('"url" = ?')
                    upd_params.append(norm_u)
                if lid:
                    conditions.append('"id" = ?')
                    upd_params.append(lid)
                if norm_u and norm_u != lid:
                    conditions.append('"id" = ?')
                    upd_params.append(norm_u)
                conn.execute(
                    f'UPDATE scraper_results SET "status" = ? WHERE {" OR ".join(conditions)}',
                    tuple(upd_params),
                )
        clear_repost_cache()
    finally:
        conn.close()

    if keep_seen and matched_rows:
        seen_batch = [
            {
                "url": r["URL"],
                "title": r.get("Position") or "",
                "company": r.get("Company") or "",
                "date": r.get("Timestamp") or "",
                "source": r.get("Source") or "",
            }
            for r in matched_rows
            if r.get("URL") and not str(r["URL"]).startswith("Manual_Paste_")
        ]
        if seen_batch:
            record_seen_postings(seen_batch)

    return len(matched_rows)


def delete_job_by_url(url: str, keep_seen: bool = True) -> bool:
    """Deletes a single evaluated job by URL."""
    return delete_jobs_by_urls([url], keep_seen=keep_seen) > 0


def preview_bulk_delete(
    jobs: list[dict],
    *,
    mode: str = "low_score",
    max_score: int = 60,
    include_disqualified: bool = True,
    statuses: list[str] | None = None,
    protect_active_and_docs: bool = True,
) -> tuple[list[dict], list[dict]]:
    """
    Partitions `jobs` matching a bulk-cleanup rule into `(to_delete, protected)`.
    """
    status_set = set(statuses or [])
    to_delete = []
    protected = []
    for j in jobs or []:
        eligible = bool(j.get("Eligible", True))
        score = int(j.get("Score", 0) or 0)
        curr_status = (j.get("Application Status") or "Not Applied").strip()

        if mode == "low_score":
            matches = (score < max_score) or (include_disqualified and not eligible)
        elif mode == "disqualified":
            matches = not eligible
        elif mode == "status":
            matches = curr_status in status_set
        else:
            matches = False

        if not matches:
            continue

        if protect_active_and_docs and job_has_saved_work(j):
            protected.append(j)
        else:
            to_delete.append(j)

    return to_delete, protected


def delete_jobs_bulk(
    *,
    mode: str = "low_score",
    max_score: int = 60,
    include_disqualified: bool = True,
    statuses: list[str] | None = None,
    protect_active_and_docs: bool = True,
    keep_seen: bool = True,
) -> int:
    """Deletes evaluated jobs matching the specified bulk cleanup criteria."""
    all_jobs = load_all_jobs(summary_only=True)
    to_delete, _ = preview_bulk_delete(
        all_jobs,
        mode=mode,
        max_score=max_score,
        include_disqualified=include_disqualified,
        statuses=statuses,
        protect_active_and_docs=protect_active_and_docs,
    )
    urls = [j["URL"] for j in to_delete if j.get("URL")]
    return delete_jobs_by_urls(urls, keep_seen=keep_seen)


init_db()
