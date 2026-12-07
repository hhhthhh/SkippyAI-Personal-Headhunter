import time
import threading
import concurrent.futures
from datetime import datetime
from typing import Optional

from playwright.sync_api import sync_playwright

import database as db
from scraper import scrape_job_with_guard, normalize_linkedin_job_id
from posting_guard import guard as run_posting_guard
from evaluator import evaluate_job, scrub_secrets
from webhook import remove_inbox_job_by_url


def _format_friendly_error(err: Exception, model_choice: str = "", api_key: str = "") -> str:
    err_str = scrub_secrets(str(err), [api_key] if api_key else None)
    err_low = err_str.lower()
    is_gemini = "gemini" in (model_choice or "").lower() or "gemini" in err_low
    if any(x in err_low for x in ("rate_limit", "ratelimit", "429", "resource_exhausted", "quota")):
        if is_gemini:
            return "Rate limit reached (Free Tier). Add $5 credit to Google AI Studio for 1,000+ RPM with no limits."
        return "Rate limit reached on AI provider. Please check your billing or plan limits."
    if "api_key_invalid" in err_low or "401" in err_str:
        return "Invalid API key. Please check your key in settings."
    if "403" in err_str or "permission_denied" in err_low:
        if is_gemini:
            return "Permission denied (403). Make sure the Gemini API is enabled for this key."
        return "Permission denied (403). Please verify your API key permissions."
    return err_str[:120]


class PipelineManager:
    """Thread-safe singleton managing asynchronous background evaluations.
    Decouples the evaluation pipeline from Streamlit's page lifecycle so users
    can switch pages without killing the running jobs.
    """
    _instance = None
    _init_lock = threading.Lock()

    def __new__(cls):
        with cls._init_lock:
            if cls._instance is None:
                cls._instance = super(PipelineManager, cls).__new__(cls)
                cls._instance._initialized = False
            return cls._instance

    def __init__(self):
        if self._initialized:
            return
        self._initialized = True
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        # Shared caps so stopping and restarting a batch never stacks >4 LLM calls or concurrent LinkedIn guest scrapes
        self._llm_semaphore = threading.Semaphore(4)
        self._linkedin_scrape_semaphore = threading.Semaphore(1)

        # State attributes
        self.is_running: bool = False
        self.is_stopping: bool = False
        self.was_cancelled: bool = False
        self.total_jobs: int = 0
        self.completed_jobs: int = 0
        self.failed_jobs: int = 0
        self.current_job_name: str = ""
        self.source: str = ""  # "Scraper" or "LinkedIn"
        self.evaluated_jobs: list[dict] = []
        self.start_timestamp: Optional[float] = None
        self.finish_timestamp: Optional[float] = None
        self.has_unnotified_completion: bool = False
        self.last_error: Optional[str] = None

    def get_status(self) -> dict:
        """Returns a thread-safe snapshot of the current pipeline execution state."""
        with self._lock:
            return {
                "is_running": self.is_running,
                "is_stopping": self.is_stopping,
                "was_cancelled": self.was_cancelled,
                "total": self.total_jobs,
                "completed": self.completed_jobs,
                "failed": self.failed_jobs,
                "current_job": self.current_job_name,
                "source": self.source,
                "has_unnotified_completion": self.has_unnotified_completion,
                "last_error": self.last_error,
                "evaluated_count": len(self.evaluated_jobs),
            }

    def cancel(self):
        """Signals the background worker to halt gracefully and immediately."""
        with self._lock:
            if self.is_running:
                self.is_stopping = True
                self.current_job_name = "Stopping review..."
        self._stop_event.set()

    def consume_completed_batch(self) -> Optional[dict]:
        """Consumes the completed batch for UI notification and resets the notification flag.
        Returns a dict suitable for st.session_state['completion_batch'].
        """
        with self._lock:
            if not self.has_unnotified_completion:
                return None
            self.has_unnotified_completion = False
            return {
                "source": self.source,
                "jobs": list(self.evaluated_jobs),
                "failed": self.failed_jobs,
                "last_error": self.last_error,
                "timestamp": self.finish_timestamp or time.time(),
                "was_cancelled": self.was_cancelled,
            }

    def dismiss_latest_run(self):
        """Clears completed batch memory once acknowledged by the user."""
        with self._lock:
            self.evaluated_jobs = []
            self.has_unnotified_completion = False
            self.was_cancelled = False
            self.is_stopping = False

    def _start_worker_thread(self, target_fn, items, resume_text, system_instructions, model_choice,
                             api_key, local_base_url, local_model_name, source, matched_resumes, initial_msg,
                             on_item_saved=None):
        with self._lock:
            if self.is_running:
                return False
            self.is_running = True
            self.is_stopping = False
            self.was_cancelled = False
            self.total_jobs = len(items)
            self.completed_jobs = 0
            self.failed_jobs = 0
            self.current_job_name = initial_msg
            self.source = source
            self.evaluated_jobs = []
            self.start_timestamp = time.time()
            self.finish_timestamp = None
            self.has_unnotified_completion = False
            self.last_error = None
            run_stop_event = threading.Event()
            self._stop_event = run_stop_event

        self._thread = threading.Thread(
            target=target_fn,
            args=(items, resume_text, system_instructions, model_choice,
                  api_key, local_base_url, local_model_name, source, matched_resumes, on_item_saved, run_stop_event),
            daemon=True
        )
        self._thread.start()
        return True

    def start_url_pipeline(
        self,
        urls: list[str],
        resume_text: str,
        system_instructions: str,
        model_choice: str,
        api_key: str,
        local_base_url: str = "",
        local_model_name: str = "",
        source: str = "Scraper",
        matched_resumes: str = "",
    ) -> bool:
        """Launches a background thread to scrape and evaluate a list of URLs."""
        return self._start_worker_thread(
            self._run_url_worker, urls, resume_text, system_instructions, model_choice,
            api_key, local_base_url, local_model_name, source, matched_resumes,
            "Initializing job evaluation pipeline..."
        )

    def start_inbox_pipeline(
        self,
        pending_jobs: list[dict],
        resume_text: str,
        system_instructions: str,
        model_choice: str,
        api_key: str,
        local_base_url: str = "",
        local_model_name: str = "",
        source: str = "LinkedIn",
        matched_resumes: str = "",
    ) -> bool:
        """Launches a background thread to evaluate jobs from the LinkedIn extension inbox."""
        return self._start_worker_thread(
            self._run_url_worker, pending_jobs, resume_text, system_instructions, model_choice,
            api_key, local_base_url, local_model_name, source, matched_resumes,
            "Initializing inbox evaluation...", on_item_saved=remove_inbox_job_by_url
        )

    def _persist_evaluation_result(
        self,
        *,
        result,
        url: str,
        job_text: str,
        source: str,
        preset_title: str = "",
        preset_company: str = "",
        matched_resumes: str = "",
    ) -> dict:
        """Saves evaluation results to SQLite and records the run metrics."""
        clean_preset_company = "" if (preset_company or "").strip() in ("", "Unknown Company") else preset_company.strip()
        clean_result_company = "" if (result.company_name or "").strip() in ("", "Unknown Company") else result.company_name.strip()
        resolved_company = clean_preset_company or clean_result_company or ""

        clean_preset_title = "" if (preset_title or "").strip() in ("", "Unknown Title", "LinkedIn Job", "Indeed Job", "Job Post Details") else preset_title.strip()
        resolved_position = result.position_name or clean_preset_title or "Unknown Role"
        if clean_preset_title and resolved_position in ("Unknown Role", "Unknown Position", "(Untitled Role)"):
            resolved_position = clean_preset_title

        match_data = {
            "Timestamp": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "Position": resolved_position,
            "Company": resolved_company,
            "Deadline": result.application_deadline or "",
            "URL": url,
            "Eligible": result.is_eligible,
            "Disqualification Reason": result.disqualification_reason,
            "Score": result.match_score,
            "Technical Score": result.technical_score,
            "Experience Score": result.experience_score,
            "Behavioral Score": result.behavioral_score,
            "Career Score": result.career_alignment_score,
            "Location Gate": result.location_gate,
            "Eligibility Gate": result.eligibility_gate,
            "Summary": result.summary,
            "Matching Skills": ", ".join(result.matching_skills),
            "Missing Skills": ", ".join(result.missing_skills),
            "Red Flags": " | ".join(result.red_flags_or_caveats),
            "Job Text": job_text,
            "Application Status": "Not Applied",
            "Matched Resumes": matched_resumes,
            "Source": source,
        }
        db.save_job_result(match_data)
        with self._lock:
            self.evaluated_jobs.append(match_data)
            self.completed_jobs += 1
        return match_data

    @staticmethod
    def _resolve_item_source(url: str, item_raw_source: str, default_source: str) -> str:
        """Resolves per-item board source so mixed inbox batches still tag LinkedIn/Indeed individually."""
        raw_low = (item_raw_source or "").lower()
        if "indeed" in raw_low or db.extract_indeed_job_key(url):
            return "Indeed"
        if "linkedin" in raw_low or normalize_linkedin_job_id(url):
            return "LinkedIn"
        return default_source

    def _run_url_worker(
        self, urls, resume_text, system_instructions, model_choice,
        api_key, local_base_url, local_model_name, source, matched_resumes="",
        on_item_saved=None, run_stop_event=None
    ):
        stop_evt = run_stop_event if run_stop_event is not None else self._stop_event
        playwright_ctx = None
        browser = None
        shared_page = None
        # Cloud LLM calls are network-bound; local models (Ollama) stay serial.
        max_workers = 1 if "Local" in (model_choice or "") else 4
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
        pending = {}

        def _merge_security_flags(pre_list, sec_list):
            merged = []
            for fl in (pre_list or []) + (sec_list or []):
                if fl and fl not in merged:
                    merged.append(fl)
            return merged

        def _evaluate_guarded(**eval_kwargs):
            if stop_evt.is_set():
                return None, ""
            with self._llm_semaphore:
                if stop_evt.is_set():
                    return None, ""
                return evaluate_job(**eval_kwargs), eval_kwargs["job_text"]

        def _scrape_and_evaluate_linkedin(url_: str, pre_flags_: list, **eval_kwargs):
            if stop_evt.is_set():
                return None, ""
            with self._linkedin_scrape_semaphore:
                if stop_evt.is_set():
                    return None, ""
                scraped_text, scraped_flags = scrape_job_with_guard(url_, page=None)
            if stop_evt.is_set():
                return None, ""
            if scraped_text.startswith("Error"):
                return scraped_text, ""
            with self._llm_semaphore:
                if stop_evt.is_set():
                    return None, ""
                eval_kwargs["job_text"] = scraped_text
                eval_kwargs["pre_security_flags"] = _merge_security_flags(pre_flags_, scraped_flags)
                return evaluate_job(**eval_kwargs), scraped_text

        def _drain(block: bool):
            done, _ = concurrent.futures.wait(
                list(pending), timeout=0.15 if block else 0, return_when=concurrent.futures.FIRST_COMPLETED
            )
            for fut in done:
                url_, p_title, p_company, item_source_ = pending.pop(fut)
                if stop_evt.is_set():
                    continue
                try:
                    eval_result, job_text_ = fut.result()
                    if eval_result is None or stop_evt.is_set():
                        continue
                    if isinstance(eval_result, str):
                        print(f"[Pipeline Warning] Skipped {url_}: {eval_result}")
                        with self._lock:
                            self.failed_jobs += 1
                            self.last_error = eval_result
                        continue
                    self._persist_evaluation_result(
                        result=eval_result, url=url_, job_text=job_text_, source=item_source_,
                        preset_title=p_title, preset_company=p_company, matched_resumes=matched_resumes,
                    )
                    if on_item_saved:
                        on_item_saved(url_)
                except Exception as e:
                    friendly_err = _format_friendly_error(e, model_choice, api_key=api_key)
                    print(f"[Pipeline Error] {url_}: {friendly_err}")
                    with self._lock:
                        self.failed_jobs += 1
                        self.last_error = friendly_err

        try:
            for i, item in enumerate(urls):
                if stop_evt.is_set():
                    break

                if isinstance(item, dict):
                    url = item.get("url", "")
                    preset_title = item.get("title", "")
                    preset_company = item.get("company", "")
                    raw_text = item.get("raw_text") or item.get("description", "")
                    pre_flags = list(item.get("security_flags") or [])
                    item_source = self._resolve_item_source(url, str(item.get("source") or ""), source)
                    display_label = f"{preset_title} ({preset_company})" if preset_title and preset_company else (preset_title or url)
                else:
                    url = str(item)
                    preset_title = ""
                    preset_company = ""
                    raw_text = ""
                    pre_flags = []
                    item_source = self._resolve_item_source(url, "", source)
                    display_label = url

                with self._lock:
                    self.current_job_name = display_label

                # Immediate check before scraping
                if stop_evt.is_set():
                    break

                eval_common = dict(
                    resume_text=resume_text,
                    system_instructions=system_instructions,
                    model_choice=model_choice,
                    api_key=api_key,
                    local_base_url=local_base_url,
                    local_model_name=local_model_name,
                    skip_guard=True,
                )

                if raw_text and len(raw_text.strip()) > 50:
                    if isinstance(item, dict) and "security_flags" in item:
                        job_text = raw_text
                        sec_flags = pre_flags
                    else:
                        job_text, guard_res = run_posting_guard(raw_text, mode="auto")
                        sec_flags = list(guard_res.get("security_flags") or [])
                elif normalize_linkedin_job_id(url):
                    # Overlap LinkedIn Guest API scrapes concurrently with LLM calls
                    pending[executor.submit(
                        _scrape_and_evaluate_linkedin,
                        url,
                        pre_flags,
                        **eval_common,
                    )] = (url, preset_title, preset_company, item_source)
                    while len(pending) >= max_workers and not stop_evt.is_set():
                        _drain(block=True)
                    _drain(block=False)
                    continue
                elif db.extract_indeed_job_key(url):
                    job_text = "Error: Indeed posting description was not captured in the browser. Open the posting on Indeed and re-capture with the Skippy extension."
                    sec_flags = []
                else:
                    # Try fast static fetch first; lazily launch shared Playwright browser only when JS rendering is needed
                    if shared_page is not None:
                        job_text, sec_flags = scrape_job_with_guard(url, page=shared_page)
                    else:
                        job_text, sec_flags = scrape_job_with_guard(url, page=None, allow_browser_fallback=False)
                        if job_text.startswith("Error: Static fetch returned insufficient content"):
                            try:
                                playwright_ctx = sync_playwright().start()
                                browser = playwright_ctx.chromium.launch(headless=True)
                                shared_page = browser.new_page()
                                job_text, sec_flags = scrape_job_with_guard(url, page=shared_page)
                            except Exception as pw_err:
                                if browser is not None:
                                    try:
                                        browser.close()
                                    except Exception:
                                        pass
                                    browser = None
                                if playwright_ctx is not None:
                                    try:
                                        playwright_ctx.stop()
                                    except Exception:
                                        pass
                                    playwright_ctx = None
                                shared_page = None
                                job_text = f"Error launching browser fallback: {scrub_secrets(str(pw_err), [api_key] if api_key else None)}"

                # Immediate check right after scraping
                if stop_evt.is_set():
                    break

                all_sec_flags = _merge_security_flags(pre_flags, sec_flags)

                if not job_text.startswith("Error"):
                    pending[executor.submit(
                        _evaluate_guarded,
                        job_text=job_text,
                        pre_security_flags=all_sec_flags,
                        **eval_common,
                    )] = (url, preset_title, preset_company, item_source)
                    # Keep at most max_workers evaluations in flight
                    while len(pending) >= max_workers and not stop_evt.is_set():
                        _drain(block=True)
                else:
                    print(f"[Pipeline Warning] Skipped {url}: {job_text}")
                    with self._lock:
                        self.failed_jobs += 1
                        self.last_error = job_text
                _drain(block=False)

            while pending and not stop_evt.is_set():
                _drain(block=True)
        except Exception as e:
            friendly_err = _format_friendly_error(e, model_choice, api_key=api_key)
            print(f"[Pipeline Fatal Error]: {friendly_err}")
            with self._lock:
                self.last_error = friendly_err
        finally:
            try:
                executor.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass
            if playwright_ctx is not None:
                try:
                    playwright_ctx.stop()
                except Exception:
                    pass
            with self._lock:
                if self._stop_event is stop_evt:
                    self.is_running = False
                    self.is_stopping = False
                    self.was_cancelled = stop_evt.is_set()
                    self.finish_timestamp = time.time()
                    self.has_unnotified_completion = True


# Global singleton instance
pipeline_manager = PipelineManager()
