import sys
import os
import io
import socket
import hashlib
import zipfile

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import streamlit as st
from utils import (
    check_and_handle_pipeline_completion,
    navigate_to_page,
    render_completion_card,
    render_resume_selector,
    combine_selected_resumes,
)

from database import extract_indeed_job_key
from webhook import INBOX_FILE, load_inbox_jobs, save_inbox_jobs, remove_inbox_job_by_url, get_or_create_webhook_token
from pipeline import pipeline_manager


def _is_indeed_inbox_job(job: dict) -> bool:
    return "indeed" in str(job.get("source") or "").lower() or bool(extract_indeed_job_key(str(job.get("url") or "")))


def _resolve_inbox_batch_source(jobs: list[dict]) -> str:
    if not jobs:
        return "Extension Inbox"
    indeed_flags = [_is_indeed_inbox_job(j) for j in jobs]
    if all(indeed_flags):
        return "Indeed"
    if not any(indeed_flags):
        return "LinkedIn"
    return "Extension Inbox"

WEBHOOK_PORT = int(os.environ.get("SKIPPY_WEBHOOK_PORT", "8000"))

# --- Helper: Check if FastAPI is running ---
def is_backend_live(port=WEBHOOK_PORT):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(('127.0.0.1', port)) == 0

st.title("🔗 Extension Inbox")
col_desc, col_back = st.columns([4, 1.4])
with col_desc:
    st.markdown(
        "**Send Jobs from LinkedIn or Indeed:** Use the Skippy browser extension to capture listings straight from LinkedIn or Indeed with a right-click or toolbar click. "
        "They'll wait in this inbox until you're ready to review them with AI."
    )
with col_back:
    if st.button("⬅️ Back to Job Search", width="stretch"):
        navigate_to_page("pages/1_scraper.py")
render_resume_selector(key_suffix="linkedin_page", in_sidebar=False)
st.markdown("---")

# Accessible Completion Card displayed if a run just completed
if "completion_batch" in st.session_state:
    render_completion_card(
        st.session_state["completion_batch"]["jobs"],
        source_label=st.session_state["completion_batch"]["source"]
    )
    st.markdown("---")

@st.cache_data
def _get_extension_zip_bytes(zip_mtime: float | None = None) -> bytes | None:
    if os.path.exists("skippy_extension.zip"):
        try:
            with open("skippy_extension.zip", "rb") as f:
                return f.read()
        except OSError:
            pass
    if os.path.exists("skippy-extension"):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False) as zf:
            for root, _, files in os.walk("skippy-extension"):
                for file in files:
                    full_path = os.path.join(root, file)
                    arcname = os.path.relpath(full_path, ".")
                    zf.write(full_path, arcname)
        return buf.getvalue()
    return None


@st.cache_data(max_entries=4)
def _load_inbox_by_stat(inbox_stat: tuple[int, int]):
    return load_inbox_jobs()


@st.fragment(run_every="8s")
def render_auto_inbox():
    check_and_handle_pipeline_completion()
    status = pipeline_manager.get_status()
    if getattr(load_inbox_jobs, "__module__", "") == "webhook":
        try:
            st_info = os.stat(INBOX_FILE)
            inbox_stat = (st_info.st_mtime_ns, st_info.st_size)
        except OSError:
            inbox_stat = (0, 0)
        pending_jobs = _load_inbox_by_stat(inbox_stat)
    else:
        pending_jobs = load_inbox_jobs()
            
    if pending_jobs:
        st.info(f"You have **{len(pending_jobs)}** job(s) waiting in your inbox.")
        
        for i, job in enumerate(pending_jobs):
            title = job.get('title', 'Unknown Title')
            company = job.get('company', 'Unknown Company')
            location = str(job.get('location') or '').strip()
            loc_suffix = f" · {location}" if location else ""
            
            with st.expander(f"💼 {title} at {company}{loc_suffix}", expanded=False):
                raw_url = str(job.get('url', '')).strip()
                if raw_url.startswith(("http://", "https://")):
                    st.markdown(f"**URL:** [{raw_url}]({raw_url})")
                else:
                    st.text(f"URL: {raw_url}")
                
                raw_text = str(job.get('raw_text') or '')
                clean_text = raw_text.replace('\n', ' ').replace('\r', '').strip()
                while '  ' in clean_text:
                    clean_text = clean_text.replace('  ', ' ')

                if clean_text:
                    snippet = clean_text[:500] + "..." if len(clean_text) > 500 else clean_text
                    st.markdown(f"**Description Snippet:**\n> {snippet}")
                else:
                    if _is_indeed_inbox_job(job):
                        st.caption(
                            "⚠️ Indeed description was not captured — open the posting on Indeed "
                            "and re-capture so Skippy can review it."
                        )
                    else:
                        st.caption(
                            "⚡ Captured from LinkedIn search results — full job description will be fetched automatically "
                            "when you click **Review All Inbox Jobs**."
                        )
                
                url_digest = hashlib.sha256(raw_url.encode("utf-8", errors="ignore")).hexdigest()[:12]
                if st.button("🗑️ Remove from Queue", key=f"remove_job_{i}_{url_digest}"):
                    if raw_url:
                        remove_inbox_job_by_url(raw_url)
                    else:
                        current_jobs = load_inbox_jobs()
                        if i < len(current_jobs):
                            current_jobs.pop(i)
                            save_inbox_jobs(current_jobs)
                    _load_inbox_by_stat.clear()
                    st.rerun(scope="app")
        
        st.markdown("---")
        
        if status.get("is_running"):
            st.button("⚙️ Review Running in Background...", disabled=True, width="stretch")
        else:
            c_rev, c_clr = st.columns([3.5, 1.2])
            with c_rev:
                if st.button("🚀 Review All Inbox Jobs", type="primary", width="stretch"):
                    chosen_resumes = st.session_state.get("selected_resumes", ["Master Resume"])
                    combined_resume = combine_selected_resumes(chosen_resumes)
                    st.session_state.resume_text = combined_resume
                    started = pipeline_manager.start_inbox_pipeline(
                        pending_jobs=pending_jobs,
                        resume_text=combined_resume,
                        system_instructions=st.session_state.system_instructions,
                        model_choice=st.session_state.get("model_choice", "Google Gemini"),
                        api_key=st.session_state.get("user_api_key", ""),
                        local_base_url=st.session_state.get("local_base_url", ""),
                        local_model_name=st.session_state.get("local_model_name", ""),
                        source=_resolve_inbox_batch_source(pending_jobs),
                        matched_resumes=", ".join(chosen_resumes),
                    )
                    if started:
                        if "completion_batch" in st.session_state:
                            del st.session_state["completion_batch"]
                        st.session_state["pipeline_scroll_to_banner_nonce"] = st.session_state.get("pipeline_scroll_to_banner_nonce", 0) + 1
                        st.toast("🚀 Evaluation pipeline started! Scrolling to live progress...", icon="⚡")
                        st.rerun(scope="app")
            with c_clr:
                if st.button("🧹 Clear Inbox", key="btn_clear_linkedin_inbox", width="stretch"):
                    save_inbox_jobs([])
                    _load_inbox_by_stat.clear()
                    st.toast("🧹 Cleared Extension Inbox.", icon="✅")
                    st.rerun(scope="app")
            
    else:
        # --- NEW EMPTY STATE ONBOARDING ---
        with st.container(border=True):
            st.subheader("⚡ Install the Browser Extension")
            st.write("Send jobs directly from your browser to this inbox in one click.")
            
            if is_backend_live():
                st.caption(f"🟢 Local Extension Listener: **Active** (Port {WEBHOOK_PORT})")
            else:
                st.error(f"🔴 Extension Listener Offline: Start Skippy with webhook enabled on port {WEBHOOK_PORT} to receive jobs.")
            
            col1, col2 = st.columns([1, 2])
            with col1:
                ext_mtime = os.path.getmtime("skippy_extension.zip") if os.path.exists("skippy_extension.zip") else None
                zip_data = _get_extension_zip_bytes(ext_mtime)

                if zip_data:
                    st.download_button(
                        "📦 Download Extension (.zip)",
                        data=zip_data,
                        file_name="skippy_extension.zip",
                        mime="application/zip",
                        type="primary",
                        width="stretch"
                    )
                else:
                    st.error("Missing `skippy-extension/` or `skippy_extension.zip` in project root.")
            with col2:
                with st.expander("🛠️ Setup Instructions", expanded=True):
                    st.markdown("""
                    1. **Download & Extract:** Download the ZIP and extract the `skippy-extension` folder onto your machine (keep it in a permanent folder like your Skippy project folder so it isn't deleted by cleanup tools).
                    2. **Chromium Browsers (Chrome, Brave, Edge, Vivaldi):**
                       - Open `chrome://extensions` (or `edge://extensions` / `vivaldi://extensions`).
                       - Toggle **Developer mode** in the top-right corner, click **Load unpacked**, and select the `skippy-extension` folder.
                    3. **Firefox Browsers (Firefox, Zen, LibreWolf, Waterfox):**
                       - Open `about:debugging#/runtime/this-firefox`.
                       - Click **Load Temporary Add-on...** and select `manifest.json` inside the `skippy-extension` folder.
                    4. **Authorize the Extension (One Time):** Click the **Skippy Job Catcher** icon in your browser toolbar, paste the **Extension Auth Token** shown below, and click **Save Token**.
                    5. **Capture Single or Full-Page Listings:** On a **LinkedIn** or **Indeed** Jobs page, right-click and choose **📋 Send All Listings on Page to Skippy** (or click **📋 Capture All Listings on This Page** in the extension popup) to queue listings at once, or choose **⚡ Send Listing to Skippy** for the active posting.
                    """)

    with st.expander("🔑 Extension Auth Token (Required by Skippy Job Catcher v1.5+)", expanded=not bool(pending_jobs)):
        st.caption(
            "Copy this local token and paste it into the **Skippy Job Catcher** extension popup in your browser toolbar. "
            "This prevents other local scripts or untrusted extensions from writing to your inbox."
        )
        webhook_token = get_or_create_webhook_token()
        st.code(webhook_token, language=None)

render_auto_inbox()