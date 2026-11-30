import os
import json
import time
import requests
import streamlit as st
import streamlit.components.v1 as components
import pandas as pd

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from github import Github

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC


# ============================================================
# SETTINGS
# ============================================================

st.set_page_config(
    page_title="Team PBN Checker",
    page_icon="🚛",
    layout="centered"
)

ROS_URL = "https://www.ros.ie/customs-roro-control-web/ros/freight/lookup"
WATCHLIST_FILE = "watchlist.json"
DUBLIN_TZ = ZoneInfo("Europe/Dublin")


# ============================================================
# GOOGLE CHAT NOTIFICATION HELPER
# ============================================================

def get_webhook_url():
    """Retrieve the Google Chat webhook from Streamlit secrets or environment."""
    try:
        if "GOOGLE_CHAT_WEBHOOK" in st.secrets:
            return str(st.secrets["GOOGLE_CHAT_WEBHOOK"]).strip()
    except Exception:
        pass
    return os.environ.get("GOOGLE_CHAT_WEBHOOK", "").strip()


def send_google_chat_alert(trailer, pbn, status_text, subtitle="✅ Unit cleared."):
    """Send a formatted clearance or removal alert to Google Chat."""
    webhook_url = get_webhook_url()

    if not webhook_url:
        st.warning("⚠️ Google Chat webhook is not configured in Streamlit Secrets.")
        return False

    message = {
        "text": (
            "🟢 *PBN CLEARANCE ALERT*\n\n"
            f"🚛 *Trailer / Reg:* {trailer}\n"
            f"📄 *PBN:* {pbn}\n"
            f"📍 *Status:* *{status_text}*\n\n"
            f"{subtitle}"
        )
    }

    try:
        response = requests.post(webhook_url, json=message, timeout=15)
        response.raise_for_status()
        return True
    except Exception as e:
        st.error(f"Google Chat alert failed: {e}")
        return False


# ============================================================
# GITHUB FUNCTIONS
# ============================================================

def get_repo():
    """Connect to GitHub using Streamlit secrets."""

    token = st.secrets.get("GITHUB_TOKEN")
    repo_name = st.secrets.get("REPO_NAME")

    if not token or not repo_name:
        return None

    try:
        github = Github(token)
        return github.get_repo(repo_name)

    except Exception as e:
        st.error(f"GitHub connection error: {e}")
        return None


def load_data():
    """
    Load the watchlist from GitHub.
    Fall back to the local file if GitHub is unavailable.
    """

    repo = get_repo()

    if repo:
        try:
            file_data = repo.get_contents(
                WATCHLIST_FILE,
                ref="main"
            )

            raw = file_data.decoded_content.decode("utf-8")
            data = json.loads(raw)

            if not isinstance(data, list):
                raise ValueError("Watchlist must be a JSON list.")

            with open(WATCHLIST_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)

            return data

        except Exception:
            pass

    if os.path.exists(WATCHLIST_FILE):
        try:
            with open(WATCHLIST_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)

            return data if isinstance(data, list) else []

        except Exception:
            return []

    return []


def save_data(data):
    """Save the watchlist locally and synchronise it to GitHub."""

    with open(WATCHLIST_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)

    repo = get_repo()

    if not repo:
        st.warning(
            "Watchlist saved locally, but GitHub could not be reached."
        )
        return False

    try:
        file_data = repo.get_contents(
            WATCHLIST_FILE,
            ref="main"
        )

        repo.update_file(
            path=WATCHLIST_FILE,
            message="Update watchlist",
            content=json.dumps(data, indent=2),
            sha=file_data.sha,
            branch="main"
        )

        st.toast("Watchlist saved to GitHub!", icon="🚀")
        return True

    except Exception as e:
        st.error(f"GitHub sync error: {e}")
        return False


def sync_watchlist_from_results(results):
    """
    1. Automatically add PBNs returning CALL TO CUSTOMS to the GitHub watchlist.
    2. For any PBN returning EXIT THE PORT:
       - Send a Google Chat clearance alert immediately (whether on watchlist or not).
       - If it was on the active watchlist, remove it from GitHub.
    """

    customs_results = [
        result for result in results
        if result.get("Status") == "🛑 CALL TO CUSTOMS"
    ]

    cleared_results = [
        result for result in results
        if result.get("Status") == "✅ EXIT THE PORT"
    ]

    outcomes = {}

    if not customs_results and not cleared_results:
        return outcomes

    repo = get_repo()
    watchlist = []
    file_data = None

    if repo:
        try:
            file_data = repo.get_contents(WATCHLIST_FILE, ref="main")
            watchlist = json.loads(file_data.decoded_content.decode("utf-8"))
            if not isinstance(watchlist, list):
                watchlist = []
        except Exception as e:
            st.error(f"Could not read GitHub watchlist: {e}")
    else:
        watchlist = load_data()

    existing_by_pbn = {
        str(item.get("pbn", "")).strip().upper(): item
        for item in watchlist
        if isinstance(item, dict)
    }

    updated_watchlist = list(watchlist)
    changed = False

    # 1. Handle all EXIT THE PORT results
    cleared_pbns_to_remove = set()
    for result in cleared_results:
        pbn = str(result.get("PBN ID", "")).strip().upper()
        if not pbn:
            continue

        was_on_watchlist = pbn in existing_by_pbn
        trailer = str(result.get("Trailer", "Unknown")).strip()

        if (not trailer or trailer == "Unknown") and was_on_watchlist:
            trailer = str(existing_by_pbn[pbn].get("trailer", "Unknown")).strip() or "Unknown"

        if was_on_watchlist:
            cleared_pbns_to_remove.add(pbn)
            send_google_chat_alert(
                trailer,
                pbn,
                "EXIT THE PORT",
                "✅ Unit cleared and removed from active watchlist."
            )
            outcomes[pbn] = "🟢 Cleared — Removed from watchlist & alerted"
            changed = True
        else:
            send_google_chat_alert(
                trailer,
                pbn,
                "EXIT THE PORT",
                "✅ Unit cleared on manual check."
            )
            outcomes[pbn] = "🟢 Cleared — Alerted on Chat"

    if cleared_pbns_to_remove:
        updated_watchlist = [
            item for item in updated_watchlist
            if str(item.get("pbn", "")).strip().upper() not in cleared_pbns_to_remove
        ]

    # 2. Add new CALL TO CUSTOMS PBNs
    for result in customs_results:
        pbn = str(result.get("PBN ID", "")).strip().upper()
        trailer = (
            str(result.get("Trailer", "Unknown")).strip()
            or "Unknown"
        )

        if not pbn:
            outcomes[pbn] = "⚠️ Missing PBN — not added"

        elif pbn in existing_by_pbn:
            outcomes[pbn] = "👁️ Already on watchlist"

        else:
            new_item = {
                "pbn": pbn,
                "trailer": trailer,
                "added_at": datetime.now(DUBLIN_TZ).strftime(
                    "%d/%m/%Y %H:%M:%S"
                )
            }
            updated_watchlist.append(new_item)
            existing_by_pbn[pbn] = new_item
            outcomes[pbn] = "🟠 Called to customs — Added to watchlist"
            changed = True

    if changed:
        if repo and file_data:
            try:
                repo.update_file(
                    path=WATCHLIST_FILE,
                    message="Sync watchlist from batch check",
                    content=json.dumps(updated_watchlist, indent=2),
                    sha=file_data.sha,
                    branch="main"
                )
                with open(WATCHLIST_FILE, "w", encoding="utf-8") as f:
                    json.dump(updated_watchlist, f, indent=2)
            except Exception as e:
                st.error(f"GitHub could not save the watchlist update: {e}")
        else:
            save_data(updated_watchlist)

    return outcomes


# ============================================================
# QARGO EXCEL IMPORT
# ============================================================

def departure_to_utc(value):
    """
    Convert an Excel departure value to an aware UTC datetime.

    Timestamp values that already contain an offset keep that offset.
    Naive timestamps are interpreted as Europe/Dublin local time.
    """

    if pd.isna(value):
        return None

    try:
        departure = pd.Timestamp(value)

        if departure.tzinfo is None:
            departure = departure.tz_localize(
                DUBLIN_TZ,
                ambiguous="NaT",
                nonexistent="shift_forward"
            )

            if pd.isna(departure):
                return None

        else:
            departure = departure.tz_convert("UTC")

        return departure.tz_convert("UTC").to_pydatetime()

    except Exception:
        return None


def get_eligible_pbns_from_excel(uploaded_file):
    """
    Read PBN and Intermodal Departure from the uploaded Excel file.

    A PBN is eligible only once six full hours have passed after
    its scheduled Intermodal Departure.
    """

    try:
        dataframe = pd.read_excel(uploaded_file)
    except Exception as e:
        raise ValueError(
            f"Could not read this Excel file: {e}"
        ) from e

    # Ignore leading/trailing spaces in column headings.
    dataframe.columns = [
        str(column).strip()
        for column in dataframe.columns
    ]

    required_columns = {"PBN", "Intermodal Departure"}
    missing_columns = required_columns - set(dataframe.columns)

    if missing_columns:
        missing = ", ".join(sorted(missing_columns))
        raise ValueError(
            "The Excel file is missing the required column(s): "
            f"{missing}. The headings must include PBN and "
            "Intermodal Departure."
        )

    now_utc = datetime.now(DUBLIN_TZ).astimezone(
        ZoneInfo("UTC")
    )

    eligible_pbns = []
    eligible_seen = set()
    skipped_rows = []

    for _, row in dataframe.iterrows():
        pbn = str(row.get("PBN", "")).strip().upper()
        departure_value = row.get("Intermodal Departure")

        if not pbn or pbn.lower() in {"nan", "none", "nat"}:
            skipped_rows.append({
                "PBN": "",
                "Intermodal Departure": str(departure_value),
                "Reason": "No PBN in row"
            })
            continue

        departure_utc = departure_to_utc(departure_value)

        if departure_utc is None:
            skipped_rows.append({
                "PBN": pbn,
                "Intermodal Departure": str(departure_value),
                "Reason": "Missing or invalid departure time"
            })
            continue

        eligible_after = departure_utc + timedelta(hours=6)

        if now_utc < eligible_after:
            eligible_local = eligible_after.astimezone(DUBLIN_TZ)
            skipped_rows.append({
                "PBN": pbn,
                "Intermodal Departure": str(departure_value),
                "Reason": (
                    "Not eligible until "
                    + eligible_local.strftime("%d/%m/%Y %H:%M %Z")
                )
            })
            continue

        if pbn not in eligible_seen:
            eligible_pbns.append(pbn)
            eligible_seen.add(pbn)

    return eligible_pbns, skipped_rows, len(dataframe)


# ============================================================
# SELENIUM / REVENUE FUNCTIONS
# ============================================================

def create_driver():
    """Create a headless Chrome browser."""

    options = webdriver.ChromeOptions()

    options.add_argument("--headless")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--window-size=1920,1080")

    options.add_argument(
        "--disable-blink-features=AutomationControlled"
    )

    return webdriver.Chrome(options=options)


def get_visible_inputs(driver):
    """Return visible and enabled input elements."""

    inputs = driver.find_elements(By.TAG_NAME, "input")
    visible_inputs = []

    for element in inputs:
        try:
            if element.is_displayed() and element.is_enabled():
                visible_inputs.append(element)
        except Exception:
            continue

    return visible_inputs


def find_pbn_input(driver):
    """Find the visible PBN input on Revenue's page."""

    inputs = driver.find_elements(By.TAG_NAME, "input")

    for element in inputs:
        try:
            if not element.is_displayed() or not element.is_enabled():
                continue

            attributes = " ".join([
                element.get_attribute("id") or "",
                element.get_attribute("name") or "",
                element.get_attribute("placeholder") or "",
                element.get_attribute("aria-label") or ""
            ]).upper()

            if "PBN" in attributes:
                return element

        except Exception:
            continue

    visible_inputs = get_visible_inputs(driver)

    if visible_inputs:
        return visible_inputs[0]

    return None


def click_get_channel(driver):
    """Find and click Revenue's Get your Channel button."""

    wait = WebDriverWait(driver, 10)

    try:
        button = wait.until(
            EC.element_to_be_clickable((
                By.XPATH,
                "//button[contains("
                "translate(normalize-space(.),"
                "'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
                "'abcdefghijklmnopqrstuvwxyz'),"
                "'get your channel'"
                ")]"
            ))
        )

        button.click()
        return True

    except Exception:
        pass

    try:
        button = wait.until(
            EC.element_to_be_clickable((
                By.XPATH,
                "//input[contains("
                "translate(@value,"
                "'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
                "'abcdefghijklmnopqrstuvwxyz'),"
                "'get your channel'"
                ")]"
            ))
        )

        button.click()
        return True

    except Exception:
        return False


def extract_trailer_number(page_text):
    """Attempt to extract the trailer or vehicle registration."""

    lines = [
        line.strip()
        for line in page_text.splitlines()
        if line.strip()
    ]

    for index, line in enumerate(lines):
        upper = line.upper()

        if (
            "TRAILER NUMBER" in upper
            or "VEHICLE REGISTRATION" in upper
        ):

            if ":" in line:
                value = line.split(":", 1)[1].strip()

                if value:
                    return value

            if index + 1 < len(lines):
                next_line = lines[index + 1].strip()

                if next_line:
                    return next_line

    return "Unknown"


def determine_status(page_text):
    """Determine the Revenue Customs Channel result."""

    text = page_text.upper()

    if "INVALID PBN" in text:
        return "❌ INVALID PBN"

    if "CALL TO CUSTOMS" in text or "ORANGE" in text:
        return "🛑 CALL TO CUSTOMS"

    if "EXIT THE PORT" in text or "EXIT PORT" in text:
        return "✅ EXIT THE PORT"

    if "NOT READY" in text:
        return "⏳ CHANNEL NOT READY"

    return "❓ CHECK MANUALLY"


def check_pbn(driver, pbn):
    """Check one PBN against Revenue's Customs Channel Lookup."""

    driver.get(ROS_URL)

    wait = WebDriverWait(driver, 15)

    wait.until(
        lambda d: len(get_visible_inputs(d)) > 0
    )

    time.sleep(1)

    pbn_input = find_pbn_input(driver)

    if pbn_input is None:
        return {
            "PBN ID": pbn,
            "Trailer": "N/A",
            "Status": "❌ Error finding PBN input"
        }

    pbn_input.clear()
    pbn_input.send_keys(pbn)

    clicked = click_get_channel(driver)

    if not clicked:
        pbn_input.send_keys("\n")

    time.sleep(2)

    try:
        body = driver.find_element(By.TAG_NAME, "body")
        page_text = body.text
    except Exception:
        page_text = ""

    trailer_number = extract_trailer_number(page_text)
    status = determine_status(page_text)

    return {
        "PBN ID": pbn,
        "Trailer": trailer_number,
        "Status": status
    }


# ============================================================
# COMMAND CENTER SYNC BRIDGE
# ============================================================

def broadcast_watchlist_to_hub(items):
    """Send the active watchlist items to the parent Command Center iframe."""

    formatted_trailers = []

    for item in items:
        if not isinstance(item, dict):
            continue

        trailer = str(item.get("trailer", "Unknown")).strip()
        pbn = str(item.get("pbn", "N/A")).strip()
        added_at = str(item.get("added_at", "")).strip()

        short_time = added_at
        if " " in added_at:
            parts = added_at.split(" ")
            if len(parts) > 1 and len(parts[1]) >= 5:
                short_time = parts[1][:5]

        formatted_trailers.append({
            "trailer": trailer if trailer and trailer != "Unknown" else pbn,
            "note": f"PBN: {pbn} • Call to Customs",
            "time": short_time
        })

    payload_json = json.dumps(formatted_trailers)

    components.html(
        f"""
        <script>
          window.parent.postMessage({{
            type: "PBN_WATCHLIST_UPDATE",
            trailers: {payload_json}
          }}, "*");
        </script>
        """,
        height=0,
    )


# ============================================================
# PAGE HEADER
# ============================================================

st.title("🚛 Customs PBN Batch Checker")

st.write(
    "Paste PBNs manually, or upload a Qargo Excel export. "
    "Uploaded PBNs are checked only after six hours have passed "
    "since their scheduled Intermodal Departure."
)

chat_status = "🟢 Chat Alerts Ready" if get_webhook_url() else "🔴 Chat Webhook Missing"
st.caption(
    "Revenue Customs Channel Lookup • "
    f"{datetime.now(DUBLIN_TZ).strftime('%d/%m/%Y %H:%M:%S %Z')} • "
    f"{chat_status}"
)


# ============================================================
# SESSION STATE
# ============================================================

if "results" not in st.session_state:
    st.session_state.results = []

if "watchlist_outcomes" not in st.session_state:
    st.session_state.watchlist_outcomes = {}


# ============================================================
# INPUTS
# ============================================================

st.subheader("1. Choose PBNs to Check")

raw_pbns = st.text_area(
    "Option A — Paste PBNs Here",
    height=160,
    placeholder=(
        "FK44CM93\n"
        "AV99EC76\n"
        "CU23AW49"
    )
).strip()

uploaded_file = st.file_uploader(
    "Option B — Drop your Qargo Excel file here",
    type=["xlsx"],
    help=(
        "The spreadsheet must contain columns named PBN "
        "and Intermodal Departure."
    )
)

if uploaded_file:
    st.info(
        "Excel upload selected. The uploaded file takes priority "
        "over the paste box. Only PBNs at least six hours past "
        "their scheduled Intermodal Departure will be checked."
    )


# ============================================================
# PBN CHECKER
# ============================================================

if st.button(
    "🔎 Check PBNs",
    type="primary",
    use_container_width=True
):

    skipped_rows = []

    if uploaded_file is not None:
        try:
            pbn_list, skipped_rows, total_excel_rows = (
                get_eligible_pbns_from_excel(uploaded_file)
            )

            st.info(
                f"Read {total_excel_rows} spreadsheet row(s). "
                f"{len(pbn_list)} PBN(s) are eligible for checking; "
                f"{len(skipped_rows)} row(s) skipped."
            )

            if skipped_rows:
                with st.expander(
                    "View skipped PBNs / departures"
                ):
                    st.dataframe(
                        pd.DataFrame(skipped_rows),
                        use_container_width=True,
                        hide_index=True
                    )

        except ValueError as e:
            st.error(str(e))
            pbn_list = []

    else:
        pbn_list = [
            p.strip().upper()
            for p in raw_pbns.splitlines()
            if p.strip()
        ]

        # Remove duplicates while preserving input order.
        pbn_list = list(dict.fromkeys(pbn_list))

    if not pbn_list:
        if uploaded_file is None:
            st.warning("Please paste at least one PBN.")
        else:
            st.warning(
                "There are no eligible PBNs to check in this file. "
                "Check the skipped rows above and try again later."
            )

    else:
        results = []
        progress_bar = st.progress(0)
        status_text = st.empty()
        driver = None

        try:
            status_text.text("Starting Revenue browser...")
            driver = create_driver()

            for idx, pbn in enumerate(pbn_list):
                status_text.text(
                    f"Checking PBN {idx + 1} of "
                    f"{len(pbn_list)}: {pbn}"
                )

                try:
                    result = check_pbn(driver, pbn)

                except Exception as e:
                    result = {
                        "PBN ID": pbn,
                        "Trailer": "N/A",
                        "Status": f"❌ FAILED: {str(e)[:80]}"
                    }

                results.append(result)

                progress_bar.progress(
                    (idx + 1) / len(pbn_list)
                )

            # Sync additions (CALL TO CUSTOMS) and removals/alerts (EXIT THE PORT)
            outcomes = sync_watchlist_from_results(results)

            # Include watchlist status in each results row.
            for result in results:
                pbn = str(
                    result.get("PBN ID", "")
                ).strip().upper()

                result["Watchlist"] = outcomes.get(pbn, "—")

            st.session_state.watchlist_outcomes = outcomes
            st.session_state.results = results

            status_text.empty()
            progress_bar.empty()

            st.success(
                f"All {len(results)} PBN checks complete!"
            )

            added_count = sum(
                1 for outcome in outcomes.values()
                if "Added to watchlist" in outcome
            )

            cleared_count = sum(
                1 for outcome in outcomes.values()
                if "Cleared" in outcome
            )

            if added_count:
                st.success(
                    f"{added_count} PBN(s) automatically "
                    "added to the watchlist."
                )

            if cleared_count:
                st.success(
                    f"{cleared_count} cleared PBN(s) alerted on Google Chat "
                    "and removed from the watchlist if present."
                )

        except Exception as e:
            st.session_state.results = []

            progress_bar.empty()
            status_text.empty()

            st.error(
                "Failed to start automated browser engine: "
                f"{str(e)}"
            )

        finally:
            if driver is not None:
                try:
                    driver.quit()
                except Exception:
                    pass


# ============================================================
# RESULTS
# ============================================================

if st.session_state.results:
    st.divider()
    st.subheader("2. Check Results")

    results = st.session_state.results

    call_to_customs = [
        r for r in results
        if r.get("Status") == "🛑 CALL TO CUSTOMS"
    ]

    cleared = [
        r for r in results
        if r.get("Status") == "✅ EXIT THE PORT"
    ]

    invalid = [
        r for r in results
        if r.get("Status") == "❌ INVALID PBN"
    ]

    col1, col2, col3, col4 = st.columns(4)

    with col1:
        st.metric("Checked", len(results))

    with col2:
        st.metric("Call to Customs", len(call_to_customs))

    with col3:
        st.metric("Exit the Port", len(cleared))

    with col4:
        st.metric("Invalid", len(invalid))

    st.dataframe(
        results,
        use_container_width=True,
        hide_index=True
    )


# ============================================================
# ACTIVE WATCHLIST
# ============================================================

st.divider()
st.subheader("👁️ Active Watchlist")

items = load_data()

# Push the current watchlist state to the Command Center Overview
broadcast_watchlist_to_hub(items)

if not items:
    st.info("Watchlist is empty.")

else:
    st.caption(
        f"{len(items)} PBN(s) currently being monitored "
        "by the GitHub watcher."
    )

    for idx, item in enumerate(items):
        trailer = item.get("trailer", "Unknown")
        pbn = item.get("pbn", "N/A")
        added_at = item.get("added_at", "N/A")

        col1, col2 = st.columns([5, 1])

        with col1:
            st.info(
                f"Trailer/Reg: {trailer}  |  "
                f"PBN: {pbn}  |  "
                f"Added: {added_at}"
            )

        with col2:
            if st.button(
                "Delete",
                key=f"delete_{idx}",
                use_container_width=True
            ):
                latest_items = load_data()

                latest_items = [
                    existing for existing in latest_items
                    if str(existing.get("pbn", "")).upper()
                    != str(pbn).upper()
                ]

                if save_data(latest_items):
                    send_google_chat_alert(
                        trailer,
                        pbn,
                        "MANUALLY REMOVED",
                        "✅ Unit removed from active watchlist."
                    )
                    st.rerun()


# ============================================================
# REFRESH
# ============================================================

st.divider()

if st.button(
    "🔄 Sync / Refresh Watchlist",
    use_container_width=True
):
    st.rerun()


# ============================================================
# FOOTER
# ============================================================

st.caption(
    "Revenue checks use the Customs Channel Lookup. "
    "The GitHub Actions watcher is responsible for "
    "continuing to monitor PBNs placed on the watchlist."
)
