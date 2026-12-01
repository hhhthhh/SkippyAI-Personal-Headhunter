import os
os.environ.setdefault("LITELLM_DISABLE_REDACT_SECRETS", "true")
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

import streamlit as st
from auth import is_authenticated, render_login_page, sync_session_cookie
from utils import (
    setup_sidebar,
    enforce_onboarding,
    inject_interactive_hover_halo_effects,
    render_global_top_pipeline_banner,
)
from webhook import start_background_listener

# 1. Global Page Configuration (Must be the very first Streamlit command)
st.set_page_config(page_title="Skippy - AI Job CRM", layout="wide")

# 2. Interactive Hover & Halo Effects (Preserving 100% native theme/colors)
inject_interactive_hover_halo_effects()

@st.cache_data(max_entries=4)
def _inbox_count(inbox_stat: tuple[int, int]) -> int:
    from webhook import load_inbox_jobs
    return len(load_inbox_jobs())


def get_extension_inbox_title() -> str:
    try:
        from webhook import INBOX_FILE, load_inbox_jobs
        if getattr(load_inbox_jobs, "__module__", "") != "webhook":
            count = len(load_inbox_jobs())
        elif os.path.exists(INBOX_FILE):
            # Re-parse inbox.json only when mtime_ns or byte size changes
            st_info = os.stat(INBOX_FILE)
            count = _inbox_count((st_info.st_mtime_ns, st_info.st_size))
        else:
            count = len(load_inbox_jobs())
        return f"Extension Inbox ({count})" if count > 0 else "Extension Inbox"
    except Exception:
        return "Extension Inbox"

# 3. Router Navigation Definition
pages = [
    st.Page("pages/1_scraper.py", title="Job Search", icon="🔍"),
    st.Page("pages/5_linkedin.py", title=get_extension_inbox_title(), icon="🔗"),
    st.Page("pages/2_history.py", title="Evaluations", icon="📁"),
    st.Page("pages/6_gallery.py", title="Saved Documents", icon="🖼️"),
    st.Page("pages/8_pipeline_funnel.py", title="Application Tracker", icon="🌊"),
    st.Page("pages/3_metrics.py", title="Skills & Insights", icon="📊"),
    st.Page("pages/4_editors.py", title="Resume Library", icon="📄"),
    st.Page("pages/9_career_compass.py", title="Career Profile", icon="🧭"),
    st.Page("pages/0_about.py", title="About Skippy", icon="👋")
]

# 3. Authentication Gatekeeper & Router Initialization
authenticated = is_authenticated()
pg = st.navigation(pages, position="sidebar" if authenticated else "hidden")

if not authenticated:
    render_login_page()
    st.stop()

sync_session_cookie()

pending_page = st.session_state.pop("_pending_switch_page", None)
if pending_page:
    st.switch_page(pending_page)

# 4. Spin up the background webhook listener for the browser extension and pre-warm LiteLLM
@st.cache_resource
def init_webhook():
    start_background_listener()

    def _prewarm_llm():
        try:
            import evaluator
            evaluator._get_completion()
        except Exception:
            pass

    import threading
    threading.Thread(target=_prewarm_llm, name="skippy-llm-prewarm", daemon=True).start()
    return True

init_webhook()

# 5. Global Sidebar & Security
setup_sidebar()
enforce_onboarding()

# 6. Global Top Banner for Pipeline Execution / Completion
render_global_top_pipeline_banner()

pg.run()
