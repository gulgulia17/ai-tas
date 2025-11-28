from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo
from functools import wraps
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from dotenv import load_dotenv
# from sql_agent import sql_agent

load_dotenv()

from flask import (
    Flask,
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
    jsonify,
)
try:
    from authlib.jose import JsonWebKey, jwt
except Exception:
    JsonWebKey = None
    jwt = None
try:
    import requests
except Exception:
    requests = None
import secrets
import base64
from llm import chat_with_memory_by_session_id as llm_chat

BASE_DIR = Path(__file__).resolve().parent
DATABASE_PATH = BASE_DIR / "database.db"
DOTENV_PATH = BASE_DIR / ".env"
SECRET_KEY = "replace-with-a-random-secret"
IST = ZoneInfo("Asia/Kolkata")

app = Flask(__name__)
app.config.update(SECRET_KEY=SECRET_KEY, DATABASE=str(DATABASE_PATH))
# (Azure OIDC route is defined later)
# --- Database helpers -----------------------------------------------------

def get_db() -> sqlite3.Connection:
    if "db" not in g:
        db_path = app.config["DATABASE"]
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        g.db = conn
    return g.db


@app.teardown_appcontext
def close_db(exception: Optional[BaseException]) -> None:  # noqa: ARG001
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db() -> None:
    db = get_db()
    with closing(db.cursor()) as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password TEXT NOT NULL,
                full_name TEXT
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS chat_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_name TEXT NOT NULL,
                created_at DATETIME NOT NULL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id INTEGER NOT NULL,
                sender TEXT NOT NULL CHECK(sender IN ('user', 'ai')),
                message_text TEXT NOT NULL,
                timestamp DATETIME NOT NULL,
                metadata TEXT,
                FOREIGN KEY (session_id) REFERENCES chat_sessions (id)
                    ON DELETE CASCADE
            )
            """
        )

        ensure_full_name_column(db)
        ensure_message_metadata_column(db)

        cur.execute(
            "SELECT id, full_name FROM users WHERE username = ?",
            ("admin",),
        )
        existing_user = cur.fetchone()
        if existing_user is None:
            cur.execute(
                "INSERT INTO users (username, password, full_name) VALUES (?, ?, ?)",
                ("admin", "admin123", "Administrator"),
            )
        elif existing_user["full_name"] is None:
            cur.execute(
                "UPDATE users SET full_name = ? WHERE username = ?",
                ("Administrator", "admin"),
            )

        db.commit()


def ensure_full_name_column(db: sqlite3.Connection) -> None:
    columns = {row["name"] for row in db.execute("PRAGMA table_info(users)")}
    if "full_name" not in columns:
        db.execute("ALTER TABLE users ADD COLUMN full_name TEXT")


def ensure_message_metadata_column(db: sqlite3.Connection) -> None:
    columns = {row["name"] for row in db.execute("PRAGMA table_info(messages)")}
    if "metadata" not in columns:
        db.execute("ALTER TABLE messages ADD COLUMN metadata TEXT")


# --- LLM helpers -----------------------------------------------------------

CURRENCY_KEYWORDS = (
    "amount",
    "amt",
    "revenue",
    "budget",
    "collection",
    "cost",
    "expense",
    "expenses",
)


SMALL_TALK_TRIGGERS = {
    "greeting": {"hi", "hello", "hey", "good morning", "good evening", "good afternoon"},
    "gratitude": {"thanks", "thank you", "appreciate"},
    "status": {"how are", "how's it going"},
    "time": {"what time", "current time", "time now"},
}

OUT_OF_SCOPE_KEYWORDS = {
    "prime minister",
    "president",
    "news",
    "movie",
    "weather",
    "stock",
    "football",
    "cricket",
    "politics",
    "song",
    "india today",
    "world",
    "celebrity",
}


def classify_prompt(text: str) -> Tuple[str, Optional[str]]:
    value = (text or "").strip().lower()
    if not value:
        return "empty", None

    for kind, triggers in SMALL_TALK_TRIGGERS.items():
        if any(re.search(r"\b" + re.escape(trigger) + r"\b", value) for trigger in triggers):
            return "small_talk", kind

    if any(keyword in value for keyword in OUT_OF_SCOPE_KEYWORDS):
        return "out_of_scope", None

    return "tas_query", None


def build_time_context() -> Dict[str, str]:
    now = datetime.now(IST)
    today = now.date()
    first_of_month = today.replace(day=1)
    last_month_last_day = first_of_month - timedelta(days=1)
    last_month_first_day = last_month_last_day.replace(day=1)
    return {
        "current_date_ist": today.strftime("%d-%b-%Y"),
        "current_time_ist": now.strftime("%I:%M %p"),
        "current_month_start": first_of_month.isoformat(),
        "last_month_start": last_month_first_day.isoformat(),
        "last_month_end": last_month_last_day.isoformat(),
    }


def get_recent_messages_for_context(
    db: sqlite3.Connection,
    session_id: int,
    limit: int = 6,
) -> List[Tuple[str, str]]:
    rows = db.execute(
        """
        SELECT sender, message_text
        FROM messages
        WHERE session_id = ?
        ORDER BY timestamp DESC
        LIMIT ?
        """,
        (session_id, limit),
    ).fetchall()
    return [(row["sender"], row["message_text"]) for row in reversed(rows)]


def respond_small_talk(kind: Optional[str], time_context: Dict[str, str]) -> str:
    if kind == "gratitude":
        return "Happy to help! Let me know what TAS insight youâ€™d like to explore next."
    if kind == "status":
        return "Iâ€™m all set and ready to analyse your TAS data. What can I dig into for you?"
    if kind == "time":
        current_time = time_context.get("current_time_ist")
        current_date = time_context.get("current_date_ist")
        return f"In India itâ€™s currently {current_time} on {current_date}. What TAS metric should we look at?"
    # greeting or default
    return "Hello! Iâ€™m InteriseIQ. Ask me about traffic, revenue, exemptions, or costs across your projects."


def format_for_metadata(row: Dict[str, Any]) -> Dict[str, Any]:
    formatted: Dict[str, Any] = {}
    for key, value in row.items():
        serialized = make_json_serializable(value)
        if isinstance(value, (int, float)) and any(token in key.lower() for token in CURRENCY_KEYWORDS):
            serialized = f"â‚¹{value:,.2f}"
        formatted[key] = serialized
    return formatted


def _extract_years_from_text(text: Optional[str]) -> Tuple[Optional[int], Optional[int]]:
    """Extract up to two years from text: supports 4-digit (2023), FY ranges (2023-24), and FY short (FY24)."""
    if not text:
        return (None, None)
    import re
    years: List[int] = []
    s = text
    # FY ranges like 2023-24 or FY 2023-24
    for m in re.finditer(r"\b(?:FY\s*)?(20\d{2})\s*[-/]\s*(\d{2})\b", s, flags=re.IGNORECASE):
        start_full = int(m.group(1))
        end_two = int(m.group(2))
        end_full = (start_full // 100) * 100 + end_two
        if end_full < start_full:
            end_full = start_full + 1
        years.extend([start_full, end_full])
    # 4-digit years (allow directly after letters, e.g., FY2024)
    for m in re.finditer(r"(?<!\d)(20\d{2})(?!\d)", s):
        y = int(m.group(1))
        if 2000 <= y <= 2100:
            years.append(y)
    # FY short like FY24
    for m in re.finditer(r"\bFY\s*(\d{2})\b", s, flags=re.IGNORECASE):
        two = int(m.group(1))
        years.append(2000 + two)
    if not years:
        return (None, None)
    uniq = sorted(set(y for y in years if 2000 <= y <= 2100))
    if len(uniq) == 1:
        return (None, uniq[0])
    if not uniq:
        return (None, None)
    return (uniq[-2], uniq[-1])


def _infer_years_from_rows(rows: List[Dict[str, Any]]) -> Tuple[Optional[int], Optional[int]]:
    years: set[int] = set()
    for row in rows or []:
        for k, v in row.items():
            kl = str(k).lower()
            if 'date' in kl or 'time' in kl:
                if isinstance(v, str) and len(v) >= 4 and v[:4].isdigit():
                    try:
                        y = int(v[:4])
                        if 2000 <= y <= 2100:
                            years.add(y)
                    except Exception:
                        continue
    if not years:
        return (None, None)
    ordered = sorted(years)
    if len(ordered) == 1:
        return (None, ordered[0])
    return (ordered[0], ordered[-1])


def build_column_definitions(
    keys: List[str], *, current_year: Optional[int] = None, previous_year: Optional[int] = None
) -> List[Dict[str, str]]:
    columns: List[Dict[str, str]] = []
    for key in keys:
        raw_label = key.replace("_", " ").strip() or key
        words = [word.capitalize() for word in raw_label.split()]
        label = " ".join(words)
        lower_key = key.lower()
        # Compact monthly columns like revenue_jan/traffic_jan -> "Jan"
        import re as _re
        m = _re.match(r"^(revenue|traffic|exempt|exemption|exempt_traffic|exemption_pct)_(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)$", lower_key)
        if m:
            month_map = {
                "jan": "Jan", "feb": "Feb", "mar": "Mar", "apr": "Apr",
                "may": "May", "jun": "Jun", "jul": "Jul", "aug": "Aug",
                "sep": "Sep", "oct": "Oct", "nov": "Nov", "dec": "Dec",
            }
            label = month_map.get(m.group(2), m.group(2).title())
        # Replace generic current/previous year suffixes with explicit years when provided
        if lower_key.endswith("current_year") and current_year:
            label = label.replace(" Current Year", f" ({current_year})")
        if lower_key.endswith("previous_year") and previous_year:
            label = label.replace(" Previous Year", f" ({previous_year})")
        if "pct" in lower_key or "percent" in lower_key:
            label = label.replace("Pct", "%").replace("Percent", "%")
            if "%" not in label:
                label = f"{label} %"
        if any(token in lower_key for token in ("revenue", "budget", "amount", "amt", "collection", "cost", "expense", "expenses")):
            if "Cr" not in label:
                label = f"{label} (In Cr)"
        columns.append({"key": key, "label": label})
    return columns


def format_timestamp_value(value: Optional[str | datetime]) -> str:
    if not value:
        return ""

    if isinstance(value, datetime):
        dt = value.astimezone(IST) if value.tzinfo else value.replace(tzinfo=ZoneInfo("UTC")).astimezone(IST)
    else:
        try:
            dt = datetime.fromisoformat(str(value))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=ZoneInfo("UTC")).astimezone(IST)
            else:
                dt = dt.astimezone(IST)
        except ValueError:
            return str(value)

    return dt.strftime("%b %d, %Y %I:%M %p IST")


def make_json_serializable(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value

def derive_chart_from_rows(rows: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not rows:
        return None

    sample = rows[0]
    # Prefer common dimension keys for labels
    preferred_label_keys = ["sbu", "project_name", "project", "plaza", "revenue_date"]
    string_keys = [k for k, v in sample.items() if isinstance(v, (str, datetime))]
    label_key = next((k for k in preferred_label_keys if k in sample), None)
    if not label_key:
        label_key = string_keys[0] if string_keys else None
    if not label_key:
        return None

    # Detect monthly series (e.g., revenue_jan..dec, traffic_jan..dec)
    numeric_keys = [k for k, v in sample.items() if isinstance(v, (int, float)) and not isinstance(v, bool)]
    keyset = set(numeric_keys)
    import re as _re
    month_order = ["jan","feb","mar","apr","may","jun","jul","aug","sep","oct","nov","dec"]
    monthly_cols = [k for k in keyset if _re.match(r"^(revenue|traffic|exempt|exemption|exempt_traffic|exemption_pct)_(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)$", str(k).lower())]
    if monthly_cols:
        prefix_counts: Dict[str, int] = {}
        for k in monthly_cols:
            m = _re.match(r"^([a-z_]+)_([a-z]{3})$", str(k).lower())
            if m:
                prefix = m.group(1)
                prefix_counts[prefix] = prefix_counts.get(prefix, 0) + 1
        if prefix_counts:
            chosen_prefix = sorted(prefix_counts.items(), key=lambda kv: kv[1], reverse=True)[0][0]
            labels = [mon.capitalize() for mon in month_order]
            palette = ['#2563eb', '#f59e0b', '#10b981', '#ef4444', '#8b5cf6', '#14b8a6', '#eab308', '#ec4899', '#22c55e', '#6b7280', '#d946ef', '#0284c7', '#16a34a', '#b45309']
            datasets = []
            for idx, row in enumerate(rows):
                series_label = str(row.get(label_key, f"Series {idx+1}"))
                data_vals: List[float] = []
                for mon in month_order:
                    key = f"{chosen_prefix}_{mon}"
                    val = row.get(key)
                    try:
                        data_vals.append(float(val) if val is not None else 0.0)
                    except (TypeError, ValueError):
                        data_vals.append(0.0)
                color = palette[idx % len(palette)]
                datasets.append({"label": series_label, "data": data_vals, "color": color})
            if datasets:
                return {"type": "bar", "labels": labels, "datasets": datasets}
    comparison_pairs = [
        ("planned_revenue", "actual_revenue"),
        ("planned_traffic", "actual_traffic"),
        ("planned_cost", "actual_cost"),
        ("curr_total", "prev_total"),
        ("total_traffic_current_year", "total_traffic_previous_year"),
        ("budget", "revenue"),
    ]
    pair = next(((a, b) for (a, b) in comparison_pairs if a in keyset and b in keyset), None)
    if pair:
        a, b = pair
        labels: List[str] = []
        data_a: List[float] = []
        data_b: List[float] = []
        for row in rows:
            label = row.get(label_key)
            va = row.get(a)
            vb = row.get(b)
            if label is None or va is None or vb is None:
                continue
            try:
                data_a.append(float(va))
                data_b.append(float(vb))
            except (TypeError, ValueError):
                continue
            labels.append(str(label))
        if not labels or not data_a or not data_b:
            return None
        return {
            "type": "bar",
            "labels": labels,
            "datasets": [
                {"label": a.replace("_", " ").title(), "data": data_a, "color": "#2563eb"},
                {"label": b.replace("_", " ").title(), "data": data_b, "color": "#f59e0b"},
            ],
        }

    # Single-series fallback
    if not string_keys:
        return None
    if not numeric_keys:
        return None
    value_key = numeric_keys[0]
    labels2: List[str] = []
    values2: List[float] = []
    for row in rows:
        label = row.get(label_key)
        value = row.get(value_key)
        if label is None or value is None:
            continue
        try:
            values2.append(float(value))
        except (TypeError, ValueError):
            return None
        labels2.append(str(label))
    if not labels2 or not values2:
        return None
    return {
        "type": "bar",
        "label": value_key.replace("_", " ").title(),
        "labels": labels2,
        "data": values2,
    }

def run_sql_rag(question: str) -> Tuple[str, Optional[Dict[str, Any]]]:
    db = get_db()
    session_id = session.get("current_session_id")

    # 1) Conversation tail (for LLM memory)
    conversation = get_recent_messages_for_context(db, session_id) if session_id else []
    time_context = build_time_context()

    # 2) Pull previous AI metadata -> pass as synthetic context so LLM can resolve follow-ups
    previous_context: Optional[Dict[str, Any]] = None
    if session_id:
        last_ai = db.execute(
            """
            SELECT metadata
            FROM messages
            WHERE session_id = ? AND sender = 'ai' AND metadata IS NOT NULL
            ORDER BY timestamp DESC
            LIMIT 1
            """,
            (session_id,),
        ).fetchone()
        if last_ai and last_ai["metadata"]:
            try:
                meta_payload = json.loads(last_ai["metadata"])
                if isinstance(meta_payload, dict):
                    # our new sql_rag returns metadata.query_context
                    previous_context = meta_payload.get("query_context")
            except json.JSONDecodeError:
                previous_context = None

    # 3) Add a lightweight synthetic AI message with previous_context (so LLM can read it from conversation)
    if previous_context:
        try:
            conversation = conversation + [
                ("ai", json.dumps({"query_context": previous_context}, ensure_ascii=False))
            ]
        except Exception:
            # best-effort only; ignore if any serialization error occurs
            pass

    # 4) Prompt classification (keep small-talk/out-of-scope paths as-is)
    prompt_type, detail = classify_prompt(question)
    if prompt_type == "empty":
        return ("Please enter a question so I can help with TAS analytics.", None)
    if prompt_type == "small_talk":
        return (respond_small_talk(detail, time_context), None)
    if prompt_type == "out_of_scope":
        return ("I'm focused on TAS analytics (traffic, revenue, exemptions, costs). Could you rephrase your question with those in mind?", None)

    # 5) Call the free-form SQL RAG
    try:
        result = sql_rag_run(
            question,
            conversation=conversation,
            time_context=time_context,
            previous_route=previous_context,  # kept for compatibility
        )
    except Exception as exc:  # noqa: BLE001
        app.logger.exception("SQL RAG execution failed: %s", exc)
        result = {"status": "error", "message": str(exc)}

    # --- Handle modes ------------------------------------------------------

    # 5a) Clarify mode: ask follow-up with options
    if isinstance(result, dict) and result.get("status") == "clarify":
        q_text = result.get("question") or "Please clarify your request."
        opts = result.get("options") or []
        missing = result.get("missing_slots") or []
        slots_so_far = result.get("slots") or {}

        # message text to display + metadata to help FE render quick buttons
        answer_text = q_text
        if opts:
            # small inline hint â€” UI will also show buttons using metadata
            answer_text += "\n\n" + " / ".join(f"[{o}]" for o in opts)

        metadata = {
            "clarify": {
                "question": q_text,
                "options": opts,
                "missing_slots": missing,
                "slots_so_far": slots_so_far,
            }
        }
        if slots_so_far:
            metadata["query_context"] = slots_so_far
        return answer_text, metadata

    # 5b) Small talk pass-through from model
    if isinstance(result, dict) and result.get("mode") == "small_talk":
        return result.get("answer", "Hello!"), None

    # 5c) Error
    if not isinstance(result, dict) or result.get("status") != "ok":
        message = (result.get("message") if isinstance(result, dict) else None) or \
                  "I couldn't find data for that just now."
        return message, None

    # 6) Success â€” normalise payload to our UI metadata
    rows = result.get("rows")
    sanitized_rows = result.get("sanitized_rows") if isinstance(result.get("sanitized_rows"), list) else None
    answer = result.get("answer")
    sql_used = result.get("sql")
    notes = result.get("notes")
    meta_from_model = result.get("metadata") if isinstance(result.get("metadata"), dict) else {}

    display_rows = sanitized_rows if sanitized_rows is not None else rows
    if not display_rows:
        message = result.get("message") or "I couldn't find data for that just now."
        return (message, None)

    # Prefer model-provided serializable rows; else format locally
    if sanitized_rows is not None:
        serializable_rows = sanitized_rows
    else:
        serializable_rows = [format_for_metadata(row) for row in rows or []]

    # columns/chart from model if present, else build here
    columns = meta_from_model.get("columns")
    if not columns and serializable_rows:
        columns = build_column_definitions(list(serializable_rows[0].keys()))

    metadata: Dict[str, Any] = {}
    # Carry forward model metadata (includes query_context) so next turn can use it
    if meta_from_model:
        metadata.update(meta_from_model)

    # Ensure at least the essentials are present
    metadata.setdefault("rows", serializable_rows)
    metadata.setdefault("columns", columns)
    if "chart" not in metadata:
        chart = derive_chart_from_rows(rows)
        if chart:
            metadata["chart"] = chart

    # Also keep plain fields for older FE bits
    if sql_used:
        metadata["sql"] = sql_used
    if notes:
        metadata["notes"] = notes

    final_answer = answer or "I hope that helps."
    return final_answer, (metadata or None)


def run_llm_bridge(question: str, session_id: int) -> Tuple[str, Optional[Dict[str, Any]]]:
    """
    Bridge to llm.py: calls session-id aware chat, then adapts the result to
    answer + metadata format our UI expects (rows/columns/chart), enabling
    auto table and chart rendering like before.
    """
    try:
        result = llm_chat(session_id, question)
    except Exception as exc:  # noqa: BLE001
        return (f"LLM bridge error: {exc}", None)

    if not isinstance(result, dict) or result.get("status") != "ok":
        message = (result.get("message") if isinstance(result, dict) else None) or "I couldn't process that just now."
        return (message, None)

    mode = result.get("mode")
    if mode == "chat":
        return (result.get("answer") or "", None)

    # data mode
    rows = result.get("rows") or []
    if not rows:
        # Surface the SQL used when no data so users can validate
        msg = result.get("answer") or "No data found."
        sql_used = result.get("sql")
        if sql_used:
            msg = f"{msg}\nSQL:\n{sql_used}"
        meta = ({"sql": sql_used} if sql_used else None)
        return (msg, meta)

    # Format rows (â‚¹ and % labeling preservation handled by columns)
    serializable_rows = [format_for_metadata(r) for r in rows]

    columns = result.get("columns")
    if not columns and serializable_rows:
        columns = build_column_definitions(list(serializable_rows[0].keys()))

    chart = result.get("chart")
    if not chart:
        chart = derive_chart_from_rows(rows)
    else:
        # Upgrade single-series charts to comparison charts when data supports it
        upgraded = derive_chart_from_rows(rows)
        if isinstance(upgraded, dict) and isinstance(chart, dict):
            if upgraded.get("datasets") and not chart.get("datasets"):
                chart = upgraded

    metadata: Dict[str, Any] = {
        "rows": serializable_rows,
        "columns": columns or [],
    }
    if chart:
        metadata["chart"] = chart
    if result.get("sql"):
        metadata["sql"] = result.get("sql")

    answer_text = result.get("answer") or "Here is the data."
    return (answer_text, metadata)

# --- Message helpers ------------------------------------------------------


def serialize_message(row: sqlite3.Row) -> dict[str, Any]:
    raw_timestamp = row["timestamp"]
    if isinstance(raw_timestamp, datetime):
        iso_timestamp = raw_timestamp.isoformat()
    else:
        try:
            iso_timestamp = datetime.fromisoformat(str(raw_timestamp)).isoformat()
        except ValueError:
            iso_timestamp = str(raw_timestamp)

    keys = row.keys()
    metadata_raw = row["metadata"] if "metadata" in keys else None
    metadata: Optional[Dict[str, Any]] = None
    if metadata_raw:
        try:
            metadata = json.loads(metadata_raw)
        except json.JSONDecodeError:
            metadata = None

    return {
        "id": row["id"],
        "session_id": row["session_id"],
        "sender": row["sender"],
        "message_text": row["message_text"],
        "timestamp": iso_timestamp,
        "formatted_timestamp": format_timestamp_value(raw_timestamp),
        "metadata": metadata,
    }


def create_message(
    db: sqlite3.Connection,
    session_id: int,
    sender: str,
    text: str,
    timestamp: Optional[datetime] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> dict[str, Any]:
    timestamp = timestamp or datetime.now(IST)
    metadata_json = json.dumps(metadata, default=make_json_serializable) if metadata else None
    cur = db.execute(
        "INSERT INTO messages (session_id, sender, message_text, timestamp, metadata) VALUES (?, ?, ?, ?, ?)",
        (session_id, sender, text, timestamp, metadata_json),
    )
    db.commit()
    return {
        "id": cur.lastrowid,
        "session_id": session_id,
        "sender": sender,
        "message_text": text,
        "timestamp": timestamp.isoformat(),
        "formatted_timestamp": format_timestamp_value(timestamp),
        "metadata": metadata,
    }


def get_current_user(db: sqlite3.Connection) -> Optional[sqlite3.Row]:
    return db.execute(
        "SELECT id, username, password, full_name FROM users WHERE id = ?",
        (session["user_id"],),
    ).fetchone()


def update_profile_record(
    db: sqlite3.Connection,
    user_row: sqlite3.Row,
    full_name: str,
    username: str,
    password: str,
    confirm_password: str,
) -> Tuple[bool, str, Dict[str, Any]]:
    if not username:
        return False, "Username cannot be empty.", {}

    existing = db.execute(
        "SELECT id FROM users WHERE username = ? AND id != ?",
        (username, user_row["id"]),
    ).fetchone()
    if existing:
        return False, "Username is already taken.", {}

    if password and password != confirm_password:
        return False, "Passwords do not match.", {}

    new_password = password if password else user_row["password"]
    db.execute(
        "UPDATE users SET username = ?, password = ?, full_name = ? WHERE id = ?",
        (username, new_password, full_name or None, user_row["id"]),
    )
    db.commit()

    session["username"] = username
    session["full_name"] = full_name or None

    return True, "Profile updated successfully.", {
        "username": username,
        "full_name": full_name or "",
    }


# --- .env update helper ----------------------------------------------------

def upsert_env_var(env_path: Path, key: str, value: str) -> tuple[bool, str]:
    """
    Create or update KEY=VALUE in a .env file.
    Returns (written_to_disk, message). Also handles files without KEY.
    """
    try:
        lines: list[str] = []
        found = False
        if env_path.exists():
            content = env_path.read_text().splitlines()
            for line in content:
                if line.strip().startswith(f"{key}="):
                    lines.append(f'{key}="{value}"')
                    found = True
                else:
                    lines.append(line)
        if not found:
            lines.append(f'{key}="{value}"')
        env_path.parent.mkdir(parents=True, exist_ok=True)
        env_path.write_text("\n".join(lines) + "\n")
        return True, "Updated .env successfully."
    except Exception as exc:  # noqa: BLE001
        return False, f"Failed to write .env: {exc}"

# --- Authentication helpers ----------------------------------------------

def is_authenticated() -> bool:
    return session.get("user_id") is not None


def login_required(view):
    @wraps(view)
    def wrapped_view(**kwargs):
        if not is_authenticated():
            return redirect(url_for("login"))
        return view(**kwargs)
    return wrapped_view


# --- Routes ---------------------------------------------------------------


@app.before_request
def ensure_db_initialized() -> None:
    if not getattr(app, "_db_initialized", False):
        if not DATABASE_PATH.exists():
            DATABASE_PATH.touch()
        init_db()
        app._db_initialized = True


@app.route("/")
def index():
    if is_authenticated():
        return redirect(url_for("chat"))
    return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if is_authenticated():
        return redirect(url_for("chat"))

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        db = get_db()
        user = db.execute(
            "SELECT id, username, password, full_name FROM users WHERE username = ?",
            (username,),
        ).fetchone()

        if user and user["password"] == password:
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            session["full_name"] = user["full_name"]

            new_session_id = create_new_session(db)
            session["current_session_id"] = new_session_id

            flash("Logged in successfully.", "success")
            return redirect(url_for("chat", session_id=new_session_id))

        flash("Invalid credentials. Please try again.", "error")

    return render_template("login.html")


@app.route("/logout")
@login_required
def logout():
    session.clear()
    flash("You have been logged out.", "info")
    return redirect(url_for("login"))


@app.route("/chat")
@login_required
def chat():
    db = get_db()
    requested_session_id = request.args.get("session_id", type=int)
    current_session_id = requested_session_id or session.get("current_session_id")

    selected_session = None
    if current_session_id:
        selected_session = db.execute(
            "SELECT id, session_name FROM chat_sessions WHERE id = ?",
            (current_session_id,),
        ).fetchone()

    if selected_session is None:
        current_session_id = create_new_session(db)
        selected_session = db.execute(
            "SELECT id, session_name FROM chat_sessions WHERE id = ?",
            (current_session_id,),
        ).fetchone()

    session["current_session_id"] = current_session_id

    sessions_rows = db.execute(
        """
        SELECT id, session_name, created_at
        FROM chat_sessions
        ORDER BY created_at DESC
        """
    ).fetchall()

    sessions_payload = []
    for row in sessions_rows:
        created = row["created_at"]
        formatted = format_timestamp_value(created)
        sessions_payload.append(
            {
                "id": row["id"],
                "session_name": row["session_name"],
                "created_at": formatted,
            }
        )

    messages = db.execute(
        """
        SELECT id, session_id, sender, message_text, timestamp, metadata
        FROM messages
        WHERE session_id = ?
        ORDER BY timestamp ASC
        """,
        (current_session_id,),
    ).fetchall()
    messages_data = [serialize_message(row) for row in messages]

    return render_template(
        "chat.html",
        selected_session=selected_session,
        messages=messages,
        messages_data=messages_data,
        sessions=sessions_payload,
        sessions_payload=sessions_payload,
    )


def create_new_session(db: sqlite3.Connection, session_name: Optional[str] = None) -> int:
    timestamp = datetime.now(IST)
    name = (session_name.strip() if session_name else None) or timestamp.strftime(
        "New Chat %Y-%m-%d %I:%M %p"
    )
    cur = db.execute(
        "INSERT INTO chat_sessions (session_name, created_at) VALUES (?, ?)",
        (name, timestamp),
    )
    db.commit()
    return cur.lastrowid


@app.route("/sessions/new", methods=["POST"])
@login_required
def new_session():
    db = get_db()
    name = request.form.get("session_name")
    session_id = create_new_session(db, name if name else None)
    session["current_session_id"] = session_id
    flash("New chat session created.", "success")
    return redirect(url_for("chat", session_id=session_id))


@app.route("/messages", methods=["POST"])
@login_required
def send_message():
    db = get_db()
    session_id = request.form.get("session_id", type=int)
    prompt = request.form.get("message", "").strip()

    if not session_id:
        flash("Please select a chat session before sending messages.", "error")
        return redirect(url_for("chat"))

    session_exists = db.execute(
        "SELECT id FROM chat_sessions WHERE id = ?",
        (session_id,),
    ).fetchone()
    if session_exists is None:
        flash("The selected chat session was not found.", "error")
        return redirect(url_for("chat"))

    if not prompt:
        flash("Message cannot be empty.", "error")
        return redirect(url_for("chat", session_id=session_id))

    create_message(db, session_id, "user", prompt)

    ai_reply, metadata = run_llm_bridge(prompt, session_id)
    create_message(db, session_id, "ai", ai_reply, metadata=metadata)

    session["current_session_id"] = session_id

    return redirect(url_for("chat", session_id=session_id))


@app.route("/api/messages", methods=["POST"])
@login_required
def api_send_message():
    if not request.is_json:
        return jsonify({"status": "error", "error": "Expected JSON payload."}), 400

    payload = request.get_json(silent=True) or {}
    session_id = payload.get("session_id")
    prompt = (payload.get("message") or "").strip()

    if not session_id:
        return jsonify({"status": "error", "error": "Missing session_id."}), 400

    try:
        session_id = int(session_id)
    except (TypeError, ValueError):
        return jsonify({"status": "error", "error": "Invalid session_id."}), 400

    db = get_db()
    session_exists = db.execute(
        "SELECT id FROM chat_sessions WHERE id = ?",
        (session_id,),
    ).fetchone()
    if session_exists is None:
        return jsonify({"status": "error", "error": "Chat session not found."}), 404

    if not prompt:
        return jsonify({"status": "error", "error": "Message cannot be empty."}), 400

    user_message = create_message(db, session_id, "user", prompt)
    ai_reply, metadata = run_llm_bridge(prompt, session_id)
    ai_message = create_message(db, session_id, "ai", ai_reply, metadata=metadata)

    session["current_session_id"] = session_id

    return jsonify({"status": "ok", "messages": [user_message, ai_message]})


@app.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    db = get_db()
    user = get_current_user(db)

    if user is None:
        abort(404)

    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        ok, message, updated = update_profile_record(
            db,
            user,
            full_name,
            username,
            password,
            confirm_password,
        )

        flash(message, "success" if ok else "error")
        if ok:
            return redirect(url_for("profile"))

        return redirect(url_for("profile"))

    return render_template(
        "profile.html",
        user={
            "username": user["username"],
            "full_name": user["full_name"] or "",
        },
    )


@app.route("/api/profile", methods=["GET", "POST"])
@login_required
def profile_api():
    db = get_db()
    user = get_current_user(db)
    if user is None:
        abort(404)

    if request.method == "GET":
        return jsonify(
            {
                "username": user["username"],
                "full_name": user["full_name"] or "",
            }
        )

    data = request.get_json(silent=True) or {}
    full_name = (data.get("full_name") or "").strip()
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    confirm_password = data.get("confirm_password") or ""

    ok, message, payload = update_profile_record(
        db,
        user,
        full_name,
        username,
        password,
        confirm_password,
    )

    if not ok:
        return jsonify({"status": "error", "message": message}), 400

    return jsonify({"status": "ok", "message": message, "user": payload})


@app.route("/api/set-api-key", methods=["POST"])
def set_api_key():
    """
    Update the API_KEY in the in-memory environment and persist it in .env.
    Accepts JSON {"api_key": "..."} or form field api_key.
    """
    data = request.get_json(silent=True) or {}
    api_key = (data.get("api_key") or request.form.get("api_key") or "").strip()
    if not api_key:
        return jsonify({"status": "error", "message": "api_key is required."}), 400

    # Update process environment for immediate effect
    os.environ["API_KEY"] = api_key

    # Persist to .env (best-effort)
    written, info = upsert_env_var(DOTENV_PATH, "API_KEY", api_key)

    masked = api_key[:4] + "â€¦" + api_key[-4:] if len(api_key) > 8 else "***"
    return jsonify({
        "status": "ok",
        "message": "API key updated" + (" and saved to .env" if written else " (memory only)") + ".",
        "saved": written,
        "detail": info if not written else "",
        "api_key_preview": masked,
    })


@app.route("/chat-history")
@login_required
def chat_history():
    db = get_db()
    sessions = db.execute(
        "SELECT id, session_name, created_at FROM chat_sessions ORDER BY created_at DESC",
    ).fetchall()

    formatted_sessions = []
    for row in sessions:
        formatted_sessions.append(
            {
                "id": row["id"],
                "session_name": row["session_name"],
                "created_at": format_timestamp_value(row["created_at"]),
            }
        )

    return render_template("chat_history.html", sessions=formatted_sessions)


@app.context_processor
def inject_user():
    return {
        "logged_in": is_authenticated(),
        "username": session.get("username"),
        "full_name": session.get("full_name"),
    }


@app.template_filter("format_timestamp")
def format_timestamp(value: Optional[str | datetime]) -> str:
    return format_timestamp_value(value)


# --- Azure AD OIDC config -------------------------------------------------

AZ_TENANT_ID = os.getenv("AZ_TENANT_ID")
AZ_CLIENT_ID = os.getenv("AZ_CLIENT_ID")
AZ_CLIENT_SECRET = os.getenv("AZ_CLIENT_SECRET")
AZ_REDIRECT_URI = os.getenv("AZ_REDIRECT_URI") or "http://localhost:5000/auth/callback"


def _azure_issuer() -> Optional[str]:
    if not AZ_TENANT_ID:
        return None
    return f"https://login.microsoftonline.com/{AZ_TENANT_ID}/v2.0"


def _azure_discovery() -> Optional[dict]:
    iss = _azure_issuer()
    if not iss or not requests:
        return None
    url = f"{iss}/.well-known/openid-configuration"
    try:
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        return resp.json()
    except Exception:
        return None


def _azure_jwks() -> Optional[dict]:
    doc = _azure_discovery()
    if not doc or not requests:
        return None
    jwks_uri = doc.get("jwks_uri")
    if not jwks_uri:
        return None
    try:
        resp = requests.get(jwks_uri, timeout=10)
        resp.raise_for_status()
        return resp.json()
    except Exception:
        return None


def _b64url(n: int = 24) -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(n)).decode().rstrip("=")


def require_login(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("id_token"):
            return redirect(url_for("login"))
        return view(*args, **kwargs)

    return wrapped


@app.route("/auth/azure/login")
def azure_login():
    """Redirect to Azure authorize endpoint."""
    discovery = _azure_discovery()
    authorize_url = discovery.get("authorization_endpoint") if discovery else None
    if not (authorize_url and AZ_CLIENT_ID and _azure_issuer()):
        flash(
            "Azure OIDC is not configured. Set AZ_TENANT_ID, AZ_CLIENT_ID, AZ_CLIENT_SECRET.",
            "warning",
        )
        return redirect(url_for("login"))
    state = _b64url()
    nonce = _b64url()
    session["oidc_state"] = state
    session["oidc_nonce"] = nonce
    params = {
        "client_id": AZ_CLIENT_ID,
        "response_type": "code",
        "redirect_uri": AZ_REDIRECT_URI,
        "response_mode": "query",
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
    }
    q = "&".join(f"{k}={requests.utils.quote(v)}" for k, v in params.items())
    return redirect(f"{authorize_url}?{q}")


@app.route("/auth/callback")
def azure_callback():
    """Handle Azure OIDC code exchange and ID token validation."""
    code = request.args.get("code")
    state = request.args.get("state")
    if not code or not state or state != session.get("oidc_state"):
        flash("Invalid login response.", "error")
        return redirect(url_for("login"))
    discovery = _azure_discovery()
    token_url = discovery.get("token_endpoint") if discovery else None
    if not (token_url and AZ_CLIENT_ID and AZ_CLIENT_SECRET and requests):
        flash("Azure OIDC token endpoint not configured.", "error")
        return redirect(url_for("login"))
    data = {
        "client_id": AZ_CLIENT_ID,
        "client_secret": AZ_CLIENT_SECRET,
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": AZ_REDIRECT_URI,
        "scope": "openid email profile",
    }
    try:
        resp = requests.post(token_url, data=data, timeout=10)
        resp.raise_for_status()
        token_set = resp.json()
        print(token_set)
    except Exception as exc:
        flash(f"Login failed: {exc}", "error")
        return redirect(url_for("login"))

    if token_set.get("error"):
        description = token_set.get("error_description") or token_set["error"]
        flash(f"Azure token error: {description}", "error")
        return redirect(url_for("login"))

    id_token = token_set.get("id_token")
    if not id_token or not jwt or not JsonWebKey:
        app.logger.error("Azure token response missing id_token. Keys: %s", list(token_set.keys()))
        flash(
            "No id_token received from Azure. Ensure the app registration grants OpenID scopes.",
            "error",
        )
        return redirect(url_for("login"))

    jwks = _azure_jwks()
    if not jwks:
        flash("Unable to fetch Azure signing keys.", "error")
        return redirect(url_for("login"))

    try:
        claims = jwt.decode(id_token, JsonWebKey.import_key_set(jwks))
        claims.validate_exp()
        if claims.get("aud") != AZ_CLIENT_ID:
            raise ValueError("Invalid audience")
        if session.get("oidc_nonce") and claims.get("nonce") != session.get("oidc_nonce"):
            raise ValueError("Invalid nonce")
    except Exception as exc:
        flash(f"Token validation failed: {exc}", "error")
        return redirect(url_for("login"))

    session.pop("oidc_state", None)
    session.pop("oidc_nonce", None)
    session["id_token"] = id_token
    session["user"] = {
        "sub": claims.get("sub"),
        "name": claims.get("name")
        or claims.get("preferred_username")
        or claims.get("email"),
        "email": claims.get("email"),
    }
    return redirect(url_for("index"))


@app.route("/auth/logout")
def azure_logout():
    session.clear()
    flash("Signed out.", "info")
    return redirect(url_for("login"))


if __name__ == "__main__":
    app.run(debug=True)
