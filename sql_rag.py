from __future__ import annotations

import json
import os
import re
import time
from datetime import date, datetime, timedelta, time as dt_time
import logging
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, TypedDict

import pyodbc
from dotenv import load_dotenv
from openai import OpenAI
from zoneinfo import ZoneInfo

load_dotenv()

logger = logging.getLogger(__name__)

# ------------------------------- Config ------------------------------------

OLLAMA_API_BASE = os.getenv("OLLAMA_API_BASE")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")

SYSTEM_ANSWER = os.environ.get(
    "SQL_ANSWER_PROMPT",
    "You are a helpful analyst. Summarise SQL query results for business users concisely, cite totals, highlight trends, and mention limits.",
)

MAX_RESULT_ROWS = int(os.environ.get("SQL_RESULT_LIMIT", "1000"))
SCHEMA_PATH = Path(os.getenv("SQL_SCHEMA_PATH", "schema_daily_transaction_final.json"))
IST = ZoneInfo("Asia/Kolkata")
REQUEST_TIMEOUT = float(os.environ.get("SQL_LLM_TIMEOUT", "60"))

CONNECTION_STRING = (
    "DRIVER={ODBC Driver 17 for SQL Server};"
    f"SERVER={os.getenv('SQL_SERVER')};"
    f"DATABASE={os.getenv('SQL_DATABASE')};"
    f"UID={os.getenv('DB_USERNAME')};"
    f"PWD={os.getenv('DB_PASSWORD')}"
)

client = OpenAI(api_key=OPENAI_API_KEY, base_url=OLLAMA_API_BASE, timeout=REQUEST_TIMEOUT)

BASE_DIR = Path(__file__).resolve().parent
LOG_FILE = Path(os.getenv("SQL_QUERY_LOG_PATH") or (BASE_DIR / "var" / "query_logs.json"))
KNOWLEDGE_PATH = Path(os.getenv("SQL_KNOWLEDGE_PATH", "domain_knowledge.json"))
KNOWLEDGE_CACHE_SECONDS = int(os.environ.get("SQL_KNOWLEDGE_CACHE_SECONDS", "120"))

# polite default messages
BETA_MESSAGE = (
    "Sorry—my current knowledge isn’t enough to generate a safe SQL for that. "
    "Please refine the question (metric, time window, and grouping)."
)
GREETING_RESPONSE = "Hello! I’m InteriseIQ. Ask me about traffic, revenue, exemptions, or costs across your projects."

_knowledge_cache: Dict[str, Any] = {"timestamp": 0.0, "data": {}}

# ------------------------------- Types -------------------------------------

class Slots(TypedDict, total=False):
    metric: Optional[str]           # 'traffic' | 'revenue' | 'exemption' | 'cost' | ...
    granularity: Optional[str]      # 'daily' | 'weekly' | 'monthly' | 'ytd' | ...
    dimension: Optional[str]        # 'spv' | 'plaza' | 'class' | 'none'
    entity_filter: Optional[Dict[str, str]]  # {"spv": "XYZ", "plaza": "ABC"} (optional)
    start_datetime: Optional[str]   # 'YYYY-MM-DD HH:MM:SS' IST
    end_datetime: Optional[str]
    top: Optional[int]              # only if user asked for top/bottom
    notes: Optional[str]            # free text

class ClarifyPayload(TypedDict, total=False):
    status: str                     # 'clarify'
    question: str
    options: List[str]
    missing_slots: List[str]
    slots_so_far: Slots

class ReadyPayload(TypedDict, total=False):
    status: str                     # 'ready'
    sql: str
    notes: Optional[str]
    slots: Slots

class ErrorPayload(TypedDict, total=False):
    status: str                     # 'error'
    message: str

# --------------------------- Knowledge helpers -----------------------------

def load_domain_knowledge_from_disk() -> Dict[str, Any]:
    if not KNOWLEDGE_PATH.exists():
        return {}
    try:
        payload = json.loads(KNOWLEDGE_PATH.read_text())
        if isinstance(payload, dict):
            return payload
    except json.JSONDecodeError:
        pass
    return {}


def get_domain_knowledge() -> Dict[str, Any]:
    now = time.time()
    if now - _knowledge_cache["timestamp"] < KNOWLEDGE_CACHE_SECONDS:
        return _knowledge_cache["data"]
    data = load_domain_knowledge_from_disk()
    _knowledge_cache["data"] = data
    _knowledge_cache["timestamp"] = now
    return data


def _prepare_synonym_lookup(knowledge: Dict[str, Any]) -> Dict[str, List[str]]:
    raw_synonyms = knowledge.get("synonyms")
    if not isinstance(raw_synonyms, dict):
        return {}
    lookup: Dict[str, List[str]] = {}
    for key, values in raw_synonyms.items():
        if not isinstance(values, (list, tuple)):
            continue
        normalized_key = str(key).lower()
        lookup[normalized_key] = [str(val).lower() for val in values if val]
    return lookup


def prepare_knowledge_payload(
    question: str,
    knowledge: Dict[str, Any],
    *,
    max_metrics: int = 6,
    max_synonyms: int = 20,
    max_dimensions: int = 8,
    max_queries: int = 4,
) -> Dict[str, Any]:
    if not knowledge:
        return {}

    q = (question or "").lower()
    payload: Dict[str, Any] = {}

    metrics = knowledge.get("business_metrics") if isinstance(knowledge.get("business_metrics"), list) else []
    scored_metrics: List[Tuple[int, Dict[str, Any]]] = []
    for metric in metrics:  # type: ignore[assignment]
        if not isinstance(metric, dict):
            continue
        name = str(metric.get("name") or "").strip()
        tokens = set()
        if name:
            tokens.add(name.lower())
        for token in metric.get("keywords") or metric.get("match_phrases") or []:
            if isinstance(token, str):
                tokens.add(token.lower())
        for synonym in metric.get("synonyms") or []:
            if isinstance(synonym, str):
                tokens.add(synonym.lower())
        score = 0
        for token in tokens:
            if token and token in q:
                score += 2
            elif token and any(part in token for part in q.split()):
                score += 1
        scored_metrics.append((score, metric))

    scored_metrics.sort(key=lambda item: item[0], reverse=True)
    if not scored_metrics and metrics:
        scored_metrics = [(0, metric) for metric in metrics[:max_metrics]]

    metric_payload: List[Dict[str, Any]] = []
    seen_names: set[str] = set()
    for score, metric in scored_metrics:
        if len(metric_payload) >= max_metrics:
            break
        if not isinstance(metric, dict):
            continue
        name = str(metric.get("name") or "").strip()
        key = name.lower() if name else f"metric_{len(metric_payload)}"
        if key in seen_names:
            continue
        seen_names.add(key)
        metric_payload.append(
            {
                "name": name,
                "description": metric.get("description"),
                "formula": metric.get("formula"),
                "tables": metric.get("tables"),
                "columns": metric.get("columns"),
                "keywords": metric.get("keywords") or metric.get("match_phrases"),
            }
        )

    if metric_payload:
        payload["business_metrics"] = metric_payload

    synonyms_lookup = _prepare_synonym_lookup(knowledge)
    if synonyms_lookup:
        trimmed_synonyms: Dict[str, List[str]] = {}
        for key, values in synonyms_lookup.items():
            if len(trimmed_synonyms) >= max_synonyms:
                break
            trimmed_synonyms[key] = values[:6]
        if trimmed_synonyms:
            payload["synonyms"] = trimmed_synonyms

    dimensions_raw = knowledge.get("dimensions")
    if isinstance(dimensions_raw, list):
        dimension_payload: List[Dict[str, Any]] = []
        for entry in dimensions_raw:
            if len(dimension_payload) >= max_dimensions:
                break
            if not isinstance(entry, dict):
                continue
            dimension_payload.append(
                {
                    "name": entry.get("name"),
                    "column": entry.get("column"),
                    "table": entry.get("table"),
                    "synonyms": entry.get("synonyms"),
                }
            )
        if dimension_payload:
            payload["dimensions"] = dimension_payload

    golden_queries = knowledge.get("golden_queries")
    if isinstance(golden_queries, list):
        query_payload: List[Dict[str, Any]] = []
        for entry in golden_queries:
            if len(query_payload) >= max_queries:
                break
            if not isinstance(entry, dict):
                continue
            query_payload.append(
                {
                    "name": entry.get("name"),
                    "question": entry.get("question") or entry.get("description"),
                    "sql": entry.get("sql"),
                }
            )
        if query_payload:
            payload["golden_queries"] = query_payload

    return payload

# ------------------------ Clarification helpers ---------------------------

CLARIFY_PROMPTS = {
    "granularity": {
        "question": "Should I summarise the results daily, weekly, monthly, or year-to-date?",
        "options": ["Daily", "Weekly", "Monthly", "Year to date"],
    },
    "dimension": {
        "question": "Do you want the results broken out by SPV, Plaza, Vehicle Class, or keep an overall total?",
        "options": ["SPV", "Plaza", "Vehicle Class", "Overall total"],
    },
}

CLARIFY_ORDER = ["granularity", "dimension"]


def _next_missing_slot(slots: Slots) -> Optional[str]:
    for slot_name in CLARIFY_ORDER:
        value = slots.get(slot_name)
        if not value:
            return slot_name
    return None


def _prepare_slots_snapshot(slots: Slots) -> Dict[str, Any]:
    snapshot: Dict[str, Any] = {}
    for key, value in slots.items():
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        snapshot[key] = value
    return snapshot


def _build_manual_clarify(slots: Slots) -> Optional[Dict[str, Any]]:
    missing_slot = _next_missing_slot(slots)
    if not missing_slot:
        return None

    config = CLARIFY_PROMPTS.get(missing_slot)
    if not config:
        return None

    slots_snapshot = _prepare_slots_snapshot(slots)
    return {
        "status": "clarify",
        "question": config["question"],
        "options": config["options"],
        "missing_slots": [missing_slot],
        "slots": slots_snapshot,
    }


# ------------------------- Fallback SQL builder ---------------------------

DIMENSION_CANONICAL = {
    "spv": "spv",
    "project": "spv",
    "project_name": "spv",
    "projectname": "spv",
    "plaza": "plaza",
    "plaza_name": "plaza",
    "location": "plaza",
    "vehicle class": "vehicle_class",
    "vehicle_class": "vehicle_class",
    "vehicle": "vehicle_class",
    "class": "vehicle_class",
    "overall": "overall",
    "overall total": "overall",
    "none": "overall",
}

METRIC_FALLBACKS = {
    "traffic": {
        "table": "dbo.daily_transaction_final",
        "date_column": "transaction_date_time",
        "value_expr": "SUM(COALESCE(traffic_volume, 0))",
        "alias": "total_traffic",
        "dimensions": {
            "spv": "project_name",
            "plaza": "plaza_name",
            "vehicle_class": "vehicle_class",
        },
    },
    "revenue": {
        "table": "dbo.ods_tmsdata_revenue",
        "date_column": "[date]",
        "value_expr": "SUM(COALESCE(cash,0) + COALESCE(fastag,0) + COALESCE(others,0) + COALESCE(overload,0) + COALESCE(pass_amount,0) - COALESCE(double_penalty,0))",
        "alias": "total_revenue",
        "dimensions": {
            "spv": "project",
        },
    },
}


def _normalize_text(value: Optional[str]) -> str:
    return str(value or "").strip().lower()


def _escape_literal(value: str) -> str:
    return value.replace("'", "''")


def _resolve_metric_config(metric: Optional[str]) -> Optional[Dict[str, Any]]:
    key = _normalize_text(metric)
    if not key:
        return None
    for candidate, config in METRIC_FALLBACKS.items():
        if candidate in key or key in (candidate, f"total {candidate}"):
            return config
    return None


def _resolve_dimension_column(metric_cfg: Dict[str, Any], dimension: Optional[str]) -> Optional[str]:
    dimension_key = DIMENSION_CANONICAL.get(_normalize_text(dimension))
    if not dimension_key or dimension_key == "overall":
        return None
    return metric_cfg.get("dimensions", {}).get(dimension_key)


def _granularity_expression(granularity: Optional[str], date_column: str) -> Tuple[Optional[str], Optional[str]]:
    key = _normalize_text(granularity)
    if key in {"daily", "day"}:
        return (f"CAST({date_column} AS DATE)", "period_date")
    if key in {"weekly", "week"}:
        return (
            f"CONCAT(DATEPART(YEAR, {date_column}), '-W', RIGHT('0' + CAST(DATEPART(ISO_WEEK, {date_column}) AS VARCHAR(2)), 2))",
            "period_week",
        )
    if key in {"monthly", "month"}:
        return (f"CONVERT(char(7), {date_column}, 126)", "period_month")
    if key in {"year", "yearly", "ytd", "year to date"}:
        return (f"DATEPART(YEAR, {date_column})", "period_year")
    return (None, None)


def manual_sql_fallback(slots: Slots) -> Optional[Dict[str, Any]]:
    metric_cfg = _resolve_metric_config(slots.get("metric"))
    start = slots.get("start_datetime")
    end = slots.get("end_datetime")
    if not metric_cfg or not start or not end:
        return None

    date_column = metric_cfg["date_column"]
    value_expr = metric_cfg["value_expr"]
    value_alias = metric_cfg["alias"]

    granularity_expr, granularity_alias = _granularity_expression(slots.get("granularity"), date_column)
    dimension_column = _resolve_dimension_column(metric_cfg, slots.get("dimension"))

    select_fields: List[str] = []
    group_fields: List[str] = []

    if granularity_expr and granularity_alias:
        select_fields.append(f"{granularity_expr} AS {granularity_alias}")
        group_fields.append(granularity_expr)

    if dimension_column:
        select_fields.append(f"{dimension_column} AS dimension_value")
        group_fields.append(dimension_column)

    select_fields.append(f"{value_expr} AS {value_alias}")

    top_value = slots.get("top")
    try:
        top_clause = f"TOP ({int(top_value)}) " if top_value else ""
    except (ValueError, TypeError):
        top_clause = ""

    where_clauses = [f"{date_column} BETWEEN '{start}' AND '{end}'"]

    entity_filter = slots.get("entity_filter")
    if isinstance(entity_filter, dict):
        for key, raw_value in entity_filter.items():
            column = _resolve_dimension_column(metric_cfg, key)
            if not column:
                continue
            value = _escape_literal(str(raw_value))
            where_clauses.append(f"{column} = '{value}'")

    where_sql = " AND ".join(where_clauses)

    sql_lines = [
        f"SELECT {top_clause}" + ",\n       ".join(select_fields),
        f"FROM {metric_cfg['table']}",
        f"WHERE {where_sql}",
    ]

    if group_fields:
        sql_lines.append("GROUP BY " + ", ".join(group_fields))

    sql_lines.append(f"ORDER BY {value_alias} DESC")

    sql_text = "\n".join(sql_lines)

    notes = (
        f"fallback=rule_based; metric={_normalize_text(slots.get('metric')) or 'n/a'}; "
        f"granularity={_normalize_text(slots.get('granularity')) or 'total'}; "
        f"dimension={_normalize_text(slots.get('dimension')) or 'total'}"
    )

    return {"sql": sql_text, "notes": notes}


GRANULARITY_HINTS = {
    "daily": ["daily", "per day", "day wise", "day-wise"],
    "weekly": ["weekly", "per week", "week wise", "week-wise"],
    "monthly": ["monthly", "per month", "month wise", "month-wise"],
    "year to date": ["ytd", "year to date", "yearly", "annual", "year wise", "year-wise"],
}

METRIC_HINTS = {
    "traffic": ["traffic", "vehicle", "volume", "pcu"],
    "revenue": ["revenue", "collection", "topline", "earning"],
    "exemption": ["exemption", "exempt", "forced free", "nrc"],
    "cost": ["cost", "opex", "expenditure", "maintenance"],
}


def apply_text_hints(question_text: str, slots: Slots) -> None:
    text = _normalize_text(question_text)
    if not text:
        return

    if not slots.get("metric"):
        for metric, keywords in METRIC_HINTS.items():
            if any(keyword in text for keyword in keywords):
                slots["metric"] = metric
                break

    if not slots.get("granularity"):
        for granularity, keywords in GRANULARITY_HINTS.items():
            if any(keyword in text for keyword in keywords):
                slots["granularity"] = granularity
                break

    if not slots.get("dimension"):
        for raw_value, canonical in DIMENSION_CANONICAL.items():
            if raw_value and raw_value in text:
                if canonical != "overall":
                    slots["dimension"] = canonical
                else:
                    slots["dimension"] = "overall"
                break
        else:
            if any(token in text for token in ("overall", "total", "aggregate")):
                slots["dimension"] = "overall"


# -------------------------- Schema helpers ---------------------------------

def load_schema_data() -> Dict[str, Any]:
    if not SCHEMA_PATH.exists():
        raise FileNotFoundError(f"Schema file not found: {SCHEMA_PATH}")
    try:
        return json.loads(SCHEMA_PATH.read_text())
    except json.JSONDecodeError as exc:
        raise ValueError(f"Could not parse schema file {SCHEMA_PATH}: {exc}") from exc

def select_relevant_schema(
    question: str,
    knowledge: Optional[Dict[str, Any]] = None,
    *,
    limit_tables: int = 8,
    limit_columns: int = 12,
) -> str:
    """
    Build a compact schema slice focusing on tables/columns that look relevant to the question.
    Heuristics: metric keywords + table/column name matches.
    """
    data = load_schema_data()
    tables = data.get("tables", [])

    q = (question or "").lower()
    metric_hints = {
        "traffic": ["traffic", "pcu", "vehicle"],
        "revenue": ["revenue", "collection", "fastag", "fare", "amount"],
        "exemption": ["exemption", "exempt", "forced free", "nrc", "refund"],
        "cost": ["cost", "opex", "budget", "mmr", "sap", "cop", "maintenance"],
        "accident": ["accident", "incident", "safety"],
        "fastag": ["fastag"],
    }

    knowledge_synonyms = _prepare_synonym_lookup(knowledge or {})
    for key, values in knowledge_synonyms.items():
        metric_hints.setdefault(key, [])
        metric_hints[key].extend(values)

    knowledge_metric_table_map: Dict[str, int] = {}
    if knowledge:
        metrics = knowledge.get("business_metrics") if isinstance(knowledge.get("business_metrics"), list) else []
        for metric in metrics:
            if not isinstance(metric, dict):
                continue
            tables_for_metric = metric.get("tables") or []
            if not isinstance(tables_for_metric, (list, tuple)):
                continue
            keywords = set()
            name = metric.get("name")
            if isinstance(name, str):
                keywords.add(name.lower())
            for token in metric.get("keywords") or metric.get("match_phrases") or []:
                if isinstance(token, str):
                    keywords.add(token.lower())
            for synonym in metric.get("synonyms") or []:
                if isinstance(synonym, str):
                    keywords.add(synonym.lower())
            if keywords and any(token in q for token in keywords if token):
                for table_ref in tables_for_metric:
                    if isinstance(table_ref, str):
                        key = table_ref.lower()
                        knowledge_metric_table_map[key] = knowledge_metric_table_map.get(key, 0) + 5

    score_table: Dict[str, int] = {}
    table_lookup: Dict[str, Dict[str, Any]] = {}
    for tbl in tables:
        table_lookup[f"{tbl.get('schema', 'dbo').lower()}.{tbl.get('name', '').lower()}"] = tbl

    def bump(tbl: Dict[str, Any], pts: int) -> None:
        key = f"{tbl.get('schema','dbo')}.{tbl.get('name','')}"
        score_table[key] = score_table.get(key, 0) + pts

    for tbl in tables:
        schema_name = tbl.get("schema", "dbo")
        table_name = tbl.get("name", "")
        full = f"{schema_name}.{table_name}".lower()
        desc = (tbl.get("description") or "").lower()
        cols = tbl.get("columns", [])

        # base score
        s = 0
        if any(k in full for k in ("revenue", "transaction", "budget", "exemption", "cop", "accident", "fastag", "traffic")):
            s += 3
        if any(k in desc for k in ("traffic", "revenue", "exemption", "budget", "cost", "pcu", "fastag")):
            s += 2

        # metric specific bumps
        for metric, hints in metric_hints.items():
            if any(h in q for h in hints) and (metric in desc or any(metric in (c.get("name") or "").lower() for c in cols)):
                s += 3

        # exact column hits
        for c in cols[:limit_columns]:
            cname = (c.get("name") or "").lower()
            if cname and cname in q:
                s += 2

        if s > 0:
            bump(tbl, s)

    for table_key, pts in knowledge_metric_table_map.items():
        tbl = table_lookup.get(table_key)
        if tbl:
            bump(tbl, pts)

    # fallback: if nothing scored, include the main fact tables
    if not score_table:
        essentials = []
        for tbl in tables:
            nm = (tbl.get("name") or "").lower()
            if nm in {
                "daily_transaction_final",
                "ods_tmsdata_revenue",
                "cop_wsl_budget_uni",
                "traffic trend summary".lower(),
                "budget_traffic",
            }:
                essentials.append(tbl)
        selected = essentials[:limit_tables] if essentials else tables[:limit_tables]
    else:
        ranked = sorted(
            [next(t for t in tables if f"{t.get('schema','dbo')}.{t.get('name','')}" == k) for k in score_table.keys()],
            key=lambda t: score_table[f"{t.get('schema','dbo')}.{t.get('name','')}"],
            reverse=True,
        )
        selected = ranked[:limit_tables]

    # render small textual schema
    lines = [f"Database: {data.get('database', 'unknown')}"]
    for table in selected:
        schema_name = table.get("schema", "dbo")
        table_name = table.get("name", "unknown")
        cols = table.get("columns", [])[:limit_columns]
        column_parts = [f"{c.get('name')} ({c.get('data_type')})" for c in cols]
        if len(table.get("columns", [])) > limit_columns:
            column_parts.append("...")
        lines.append(f"- {schema_name}.{table_name} -> {', '.join(column_parts)}")
    return "\n".join(lines)

# canonical date columns by table (prompt aid; still LLM decides)
DATE_COLUMN_HINTS = {
    "dbo.daily_transaction_final": "transaction_date_time",
    "dbo.ods_tmsdata_revenue": "[date]",
    "sap_prod.dbo.COP_WSL_BUDGET_UNI": "[Date]",
    "dbo.Budget_Traffic": None,  # Month/Year fields
    "dbo.Traffic Trend Summary": "[Report Date]",
    "dbo.Fastag Collection": "[Report Date]",
    "dbo.Exemption Data": "transaction_date_time",
    "dbo.Annual Pass Summary": "[As On Date]",
    "dbo.Overload Summary": "[Report Date]",
    "dbo.Accident Report": "[Report Date]",
}

# ----------------------- Time helpers / defaults ---------------------------

def start_of_day(value: date) -> datetime:
    return datetime.combine(value, dt_time(0, 0, 0, tzinfo=IST))

def end_of_day(value: date) -> datetime:
    return datetime.combine(value, dt_time(23, 59, 59, tzinfo=IST))

def format_datetime_ist(value: datetime) -> str:
    return value.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S")

def resolve_default_window(today: date) -> Tuple[datetime, datetime]:
    # default = current fiscal year (Apr 1 to Mar 31)
    fy_start_month = int(os.environ.get("FISCAL_YEAR_START_MONTH", "4"))
    if today.month < fy_start_month:
        start = date(today.year - 1, fy_start_month, 1)
    else:
        start = date(today.year, fy_start_month, 1)
    # end = today
    return start_of_day(start), end_of_day(today)

def coerce_datetime(value: Optional[str], fallback: datetime) -> datetime:
    if not value:
        return fallback
    t = value.strip().replace("T", " ")
    if t.endswith("Z"):
        t = t[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(t)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(t, fmt)
                if fmt == "%Y-%m-%d":
                    dt = datetime.combine(dt.date(), dt_time(0, 0, 0))
                break
            except ValueError:
                dt = None
        if dt is None:
            return fallback
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)
    else:
        dt = dt.astimezone(IST)
    return dt

# ----------------------- LLM helpers (slots & SQL) -------------------------

SLOT_EXTRACT_SYSTEM = (
    "You are a senior analytics routing and slot-filling assistant for a Toll Analytics System.\n"
    "Goal: from the user's latest question + recent chat, decide whether you have enough info to run a SQL query.\n"
    "Work in Asia/Kolkata timezone.\n"
    "Slots to fill (if possible): metric (traffic|revenue|exemption|cost), granularity (daily|weekly|monthly|ytd), "
    "dimension (spv|plaza|class|none), entity_filter (key->value), start_datetime, end_datetime, top (int if asked).\n"
    "You will also receive domain_knowledge containing business metrics, formulas, synonyms, and example questions—use it to interpret the user intent.\n"
    "If critical info is missing, respond with status='clarify', provide a short Hindi/English question in 'question', "
    "and up to 2–4 compact 'options'. Also tell which 'missing_slots' remain.\n"
    "Else if you can proceed, respond with status='ready' and include the resolved 'slots'.\n"
    "Return JSON only."
)

SQL_GEN_SYSTEM = (
    "You are a senior SQL assistant for Microsoft SQL Server.\n"
    "Produce exactly one single-statement SELECT (CTEs with WITH are allowed). DO NOT write INSERT/UPDATE/DELETE/DDL.\n"
    "Rules:\n"
    "- Use table/column names exactly as provided in the schema snippet.\n"
    "- Date filters must respect the slots start_datetime/end_datetime and use the correct date column per table:\n"
    "  dbo.daily_transaction_final.transaction_date_time\n"
    "  dbo.ods_tmsdata_revenue.[date]\n"
    "  [sap_prod].[dbo].[COP_WSL_BUDGET_UNI].[Date]\n"
    "  Other tables per their date fields in the provided schema.\n"
    "- Domain knowledge lists business metrics (with formulas), synonyms, and golden queries. Use those definitions to choose the right tables/columns and to derive computed measures safely.\n"
    "- For numeric text fields use TRY_CONVERT(DECIMAL(18,2), col).\n"
    "- Use GROUP BY and ORDER BY consistently. Apply TOP {n} only when 'top' slot is present or granularity is daily/per-row heavy.\n"
    "- Prefer SPV as project_name/project columns when using daily_transaction_final.\n"
    "- If template-like SQL is tempting, still write fresh SQL strictly from given slots and schema.\n"
    "Output JSON only with keys: sql, notes."
)

SQL_REPAIR_SYSTEM = (
    "You repair a Microsoft SQL Server SELECT statement to fix errors.\n"
    "Keep the original intent (metric, granularity, dimension, date window). Only modify column/table names and syntax.\n"
    "Consult the provided domain_knowledge (metrics, formulas, synonyms) when adjusting joins or computed columns.\n"
    "Return JSON with keys: sql, notes. SQL must be a single-statement SELECT (WITH CTE allowed)."
)

def chat(model: str, messages: List[Dict[str, str]], temperature: float = 0.0) -> str:
    resp = client.chat.completions.create(model=model, temperature=temperature, messages=messages)
    return resp.choices[0].message.content.strip()

def strip_json_block(text: str) -> str:
    s = text.strip()
    if s.startswith("```"):
        s = s.lstrip("`")
        if s.lower().startswith("json"):
            s = s[4:]
        s = s.rstrip("`")
    return s.strip()

def infer_slots_with_llm(
    question: str,
    conversation: Optional[Sequence[Tuple[str, str]]],
    current_dt: datetime,
    previous_context: Optional[Slots],
    domain_knowledge: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    default_start, default_end = resolve_default_window(current_dt.date())
    convo_lines = []
    if conversation:
        for role, msg in conversation[-12:]:
            label = "USER" if role == "user" else "ASSISTANT"
            convo_lines.append(f"{label}: {msg}")
    convo_text = "\n".join(convo_lines) if convo_lines else "(none)"
    payload = {
        "question": question,
        "conversation_tail": convo_text,
        "current_datetime_ist": format_datetime_ist(current_dt),
        "previous_context": previous_context or {},
        "defaults_if_unspecified": {
            "start_datetime": format_datetime_ist(default_start),
            "end_datetime": format_datetime_ist(default_end),
        },
    }
    if domain_knowledge:
        payload["domain_knowledge"] = domain_knowledge
    try:
        raw = chat(
            OLLAMA_MODEL,
            [
                {"role": "system", "content": SLOT_EXTRACT_SYSTEM},
                {"role": "user", "content": json.dumps(payload)},
            ],
            temperature=0.0,
        )
        data = json.loads(strip_json_block(raw))
        return data
    except Exception:
        # fail-safe: ask a generic clarification
        return {
            "status": "clarify",
            "question": "Aapko kis metric ke liye chahiye? Traffic, Revenue, Exemption ya Cost?",
            "options": ["Traffic", "Revenue", "Exemption", "Cost"],
            "missing_slots": ["metric"],
            "slots_so_far": {},
        }

def build_sql_with_llm(
    schema_slice: str,
    slots: Slots,
    domain_knowledge: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    payload = {
        "schema_snippet": schema_slice,
        "slots": slots,
        "date_column_hints": DATE_COLUMN_HINTS,
        "constraints": {
            "single_statement_select_only": True,
            "timezone": "Asia/Kolkata",
        },
    }
    if domain_knowledge:
        payload["domain_knowledge"] = domain_knowledge
    raw = chat(
        OLLAMA_MODEL,
        [
            {"role": "system", "content": SQL_GEN_SYSTEM},
            {"role": "user", "content": json.dumps(payload)},
        ],
        temperature=0.0,
    )
    try:
        return json.loads(strip_json_block(raw))
    except Exception:
        return {"sql": None, "notes": "model-failed"}

def repair_sql_with_llm(
    schema_slice: str,
    slots: Slots,
    previous_sql: str,
    error_text: str,
    domain_knowledge: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    payload = {
        "schema_snippet": schema_slice,
        "slots": slots,
        "previous_sql": previous_sql,
        "error": error_text,
    }
    if domain_knowledge:
        payload["domain_knowledge"] = domain_knowledge
    raw = chat(
        OLLAMA_MODEL,
        [
            {"role": "system", "content": SQL_REPAIR_SYSTEM},
            {"role": "user", "content": json.dumps(payload)},
        ],
        temperature=0.0,
    )
    try:
        return json.loads(strip_json_block(raw))
    except Exception:
        return {"sql": None, "notes": "repair-failed"}

# ------------------------------ SQL safety ---------------------------------

FORBIDDEN = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|MERGE|EXEC|GRANT|REVOKE|BEGIN|COMMIT|ROLLBACK|xp_)\b",
    re.IGNORECASE,
)

def validate_sql(sql: str) -> str:
    if not sql or not isinstance(sql, str):
        raise ValueError("Empty SQL.")
    cleaned = sql.strip().rstrip(";")
    # allow CTE then SELECT
    lowered = cleaned.strip().lower()
    if lowered.startswith("with "):
        if " select " not in f" {lowered} ":
            raise ValueError("CTE present but no SELECT found.")
    elif not lowered.startswith("select"):
        raise ValueError("Only SELECT statements are permitted.")
    if ";" in cleaned:
        # allow semicolon only if it's the trailing terminator we stripped; else multi-statement
        if cleaned.count(";") > 0:
            raise ValueError("Multiple statements are not allowed.")
    if FORBIDDEN.search(cleaned):
        raise ValueError("Forbidden keyword found.")
    return cleaned

# ----------------------------- DB helpers ----------------------------------

def get_connection() -> pyodbc.Connection:
    return pyodbc.connect(CONNECTION_STRING)

def rows_to_dicts(cursor: pyodbc.Cursor, rows: Iterable[tuple]) -> List[Dict[str, Any]]:
    columns = [col[0] for col in cursor.description]
    results: List[Dict[str, Any]] = []
    for row in rows:
        record: Dict[str, Any] = {}
        for idx, value in enumerate(row):
            if isinstance(value, Decimal):
                coerced: Any = float(value)
            elif isinstance(value, datetime):
                coerced = value.isoformat()
            elif isinstance(value, date):
                coerced = value.isoformat()
            else:
                coerced = value
            record[columns[idx]] = coerced
        results.append(record)
    return results

def execute_query(sql: str) -> List[Dict[str, Any]]:
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(sql)
        fetched = cursor.fetchmany(MAX_RESULT_ROWS)
        rows = rows_to_dicts(cursor, fetched)
        if cursor.fetchone():
            raise ValueError(
                f"Query returned more than {MAX_RESULT_ROWS} rows. Refine your question or add a limit."
            )
        return rows

def append_query_log(question: str, sql: str) -> None:
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        log_entries: List[Dict[str, Any]] = []
        if LOG_FILE.exists():
            try:
                existing = json.loads(LOG_FILE.read_text())
                if isinstance(existing, list):
                    log_entries = existing
            except json.JSONDecodeError:
                log_entries = []
        log_entries.append({"question": question, "sql": sql})
        LOG_FILE.write_text(json.dumps(log_entries, indent=2))
    except Exception:
        return

# ------------------ Formatting (Lakhs/% + chart inference) -----------------

def _to_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    text = (
        text.replace("₹", "")
        .replace(",", "")
        .replace("Lakhs", "")
        .replace("lakhs", "")
        .replace("INR", "")
        .replace("%", "")
        .replace("(", "")
        .replace(")", "")
    )
    try:
        return float(text)
    except ValueError:
        return None

def _detect_columns(rows: List[Dict[str, Any]]) -> Tuple[List[str], List[str]]:
    currency_columns: List[str] = []
    percentage_columns: List[str] = []
    if not rows:
        return currency_columns, percentage_columns
    sample_row = rows[0]
    for key in sample_row.keys():
        lowered = key.lower()
        if any(token in lowered for token in ("revenue", "budget", "amount")):
            currency_columns.append(key)
        if "pct" in lowered or "percent" in lowered:
            percentage_columns.append(key)
    return currency_columns, percentage_columns

def _format_rows_locally(
    rows: List[Dict[str, Any]],
    currency_columns: Sequence[str],
    percentage_columns: Sequence[str],
) -> List[Dict[str, Any]]:
    formatted_rows: List[Dict[str, Any]] = []
    for row in rows:
        formatted_row: Dict[str, Any] = {}
        for key, value in row.items():
            if key in currency_columns:
                numeric = _to_float(value)
                if numeric is None:
                    formatted_row[key] = "₹0.00 Lakhs"
                    continue
                lakhs_value = numeric / 100000
                formatted_row[key] = f"₹{lakhs_value:,.2f} Lakhs"
            elif key in percentage_columns:
                numeric = _to_float(value)
                if numeric is None:
                    formatted_row[key] = "0.00%"
                else:
                    formatted_row[key] = f"{numeric:.2f}%"
            else:
                formatted_row[key] = value
        formatted_rows.append(formatted_row)
    return formatted_rows

def sanitize_rows_with_llm(rows: List[Dict[str, Any]]) -> Optional[List[Dict[str, Any]]]:
    if not rows:
        return []
    currency_columns, percentage_columns = _detect_columns(rows)
    if not currency_columns and not percentage_columns:
        return None
    return _format_rows_locally(rows, currency_columns, percentage_columns)

def derive_chart_from_rows(rows: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not rows:
        return None
    sample = rows[0]
    string_keys = [k for k, v in sample.items() if isinstance(v, (str, datetime))]
    numeric_keys = [k for k, v in sample.items() if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if not string_keys or not numeric_keys:
        return None
    label_key = string_keys[0]
    value_key = numeric_keys[0]
    labels: List[str] = []
    values: List[float] = []
    for row in rows:
        label = row.get(label_key)
        value = row.get(value_key)
        if label is None or value is None:
            continue
        try:
            values.append(float(value))
        except (TypeError, ValueError):
            return None
        labels.append(str(label))
    if not labels or not values:
        return None
    return {
        "type": "bar",
        "label": value_key.replace("_", " ").title(),
        "labels": labels,
        "data": values,
    }

# ----------------------------- Answer text ---------------------------------

def generate_answer(
    question: str,
    sql: str,
    rows: List[Dict[str, Any]],
    time_context: Optional[Dict[str, str]] = None,
    conversation: Optional[Sequence[Tuple[str, str]]] = None,
) -> str:
    if not rows:
        return (
            "I couldn't find matching data in the TAS warehouse. "
            "Try adjusting the date range, metric, or grouping."
        )
    messages = [
        {"role": "system", "content": SYSTEM_ANSWER},
        {"role": "user", "content": json.dumps(
            {
                "question": question,
                "sql": sql,
                "rows": rows,
                "time_context": time_context,
                "conversation": conversation,
                "notes": (
                    "Monetary columns may already be formatted as INR Lakhs strings. "
                    "Keep the ₹ symbol and the word 'Lakhs' as provided. "
                    "Percent columns include '%'; keep sign and precision."
                ),
            }
        )},
    ]
    response = client.chat.completions.create(
        model=OLLAMA_MODEL,
        temperature=0.4,
        messages=messages,
    )
    return response.choices[0].message.content.strip()

# ------------------------------- Orchestrator ------------------------------

def run(
    question: str,
    *,
    conversation: Optional[Sequence[Tuple[str, str]]] = None,
    time_context: Optional[Dict[str, str]] = None,
    previous_route: Optional[Dict[str, Any]] = None,  # not used but kept for compat with app.py
) -> Dict[str, Any]:
    """
    Returns one of:
      - {"status": "ok", "sql": ..., "rows": [...], "sanitized_rows": [...], "answer": ..., "query_id": "free", ...}
      - {"status": "ok", "mode": "small_talk", "answer": GREETING_RESPONSE}
      - {"status": "clarify", "question": "...", "options": [...], "missing_slots": [...], "slots": {...}}
      - {"status": "error", "message": "..."}
    """
    cleaned_q = (question or "").strip()
    if not cleaned_q:
        return {"status": "error", "message": "Please enter a question."}

    # extremely simple small talk detect
    if re.search(r"\b(hi|hello|hey|good (morning|evening|afternoon))\b", cleaned_q, re.I):
        return {"status": "ok", "mode": "small_talk", "answer": GREETING_RESPONSE}

    now = datetime.now(IST)
    domain_knowledge = get_domain_knowledge()
    knowledge_payload = prepare_knowledge_payload(cleaned_q, domain_knowledge)

    # Step 1: Slot inference (fill or clarify)
    try:
        prev_ctx = {}
        if conversation:
            # find last AI message that carried query_context (if any)
            # (app.py will store this under metadata.query_context)
            for role, msg in reversed(conversation):
                # crude hint: parse last JSON dict if present (best-effort; safe to ignore failures)
                if role == "ai":
                    try:
                        maybe = json.loads(msg)
                        if isinstance(maybe, dict) and "query_context" in maybe:
                            prev_ctx = maybe["query_context"]
                            break
                    except Exception:
                        continue
        slot_decision = infer_slots_with_llm(
            cleaned_q,
            conversation,
            now,
            prev_ctx,
            knowledge_payload,  # may return clarify/ready
        )
    except Exception:
        return {"status": "error", "message": BETA_MESSAGE}

    status = str(slot_decision.get("status", "")).lower()
    if status == "clarify":
        default_options = [
            str(m.get("name"))
            for m in knowledge_payload.get("business_metrics", [])
            if isinstance(m, dict) and m.get("name")
        ][:4]
        options = slot_decision.get("options") or []
        if not options and default_options:
            options = default_options
        return {
            "status": "clarify",
            "question": slot_decision.get("question") or "Please clarify your request.",
            "options": options,
            "missing_slots": slot_decision.get("missing_slots") or [],
            "slots": slot_decision.get("slots_so_far") or {},
        }
    if status != "ready":
        default_options = [
            str(m.get("name"))
            for m in knowledge_payload.get("business_metrics", [])
            if isinstance(m, dict) and m.get("name")
        ][:4]
        if not default_options:
            default_options = ["Traffic", "Revenue", "Exemption", "Cost"]
        # fallback ask at least metric
        return {
            "status": "clarify",
            "question": "Aapko kis metric ke liye chahiye? Traffic, Revenue, Exemption ya Cost?",
            "options": default_options,
            "missing_slots": ["metric"],
            "slots": {},
        }

    slots: Slots = slot_decision.get("slots", {}) or {}
    if previous_context and isinstance(previous_context, dict):
        for key, value in previous_context.items():
            slots.setdefault(key, value)

    apply_text_hints(cleaned_q, slots)
    # default time window if missing
    if not slots.get("start_datetime") or not slots.get("end_datetime"):
        start_default, end_default = resolve_default_window(now.date())
        slots["start_datetime"] = format_datetime_ist(start_default)
        slots["end_datetime"] = format_datetime_ist(end_default)

    manual_clarify = _build_manual_clarify(slots)
    if manual_clarify:
        return manual_clarify

    # Step 2: Schema slice for prompt economy
    try:
        schema_slice = select_relevant_schema(cleaned_q, domain_knowledge)
    except Exception:
        return {"status": "error", "message": "Schema load failed."}

    # Step 3: Ask LLM to propose SQL
    draft = build_sql_with_llm(schema_slice, slots, knowledge_payload)
    sql = draft.get("sql") if isinstance(draft, dict) else None
    notes_from_draft = draft.get("notes") if isinstance(draft, dict) else None
    used_fallback = False
    if not sql:
        fallback = manual_sql_fallback(slots)
        if fallback:
            sql = fallback.get("sql")
            notes_from_draft = fallback.get("notes")
            used_fallback = True
        if not sql:
            return {"status": "error", "message": BETA_MESSAGE}

    # Step 4: Validate & execute with repair loop
    tries = 0
    last_error = None
    validated_sql = None
    while tries < 3:
        tries += 1
        try:
            validated_sql = validate_sql(sql)
        except Exception as exc:
            last_error = f"Validation: {exc}"
            if used_fallback:
                logger.error("Fallback SQL validation failed: %s", exc)
                return {"status": "error", "message": BETA_MESSAGE}
            repaired = repair_sql_with_llm(schema_slice, slots, sql, str(exc), knowledge_payload)
            sql = repaired.get("sql")
            if not sql:
                continue
            else:
                continue

        # execute
        try:
            rows = execute_query(validated_sql)
            break
        except Exception as exc:
            last_error = f"Execution: {exc}"
            if used_fallback:
                logger.error("Fallback SQL execution failed: %s", exc)
                return {"status": "error", "message": BETA_MESSAGE}
            repaired = repair_sql_with_llm(schema_slice, slots, validated_sql, str(exc), knowledge_payload)
            sql = repaired.get("sql")
            if not sql:
                continue
    else:
        # exhausted
        return {"status": "error", "message": BETA_MESSAGE}

    append_query_log(cleaned_q, validated_sql)

    # Step 5: Format rows & answer
    sanitized_rows = sanitize_rows_with_llm(rows)
    rows_for_answer = sanitized_rows if sanitized_rows is not None else rows

    enriched_context = dict(time_context or {})
    enriched_context.update(
        {
            "resolved_start_datetime": slots.get("start_datetime"),
            "resolved_end_datetime": slots.get("end_datetime"),
            "granularity": slots.get("granularity"),
            "metric": slots.get("metric"),
            "dimension": slots.get("dimension"),
            "top": slots.get("top"),
        }
    )

    try:
        answer = generate_answer(
            cleaned_q,
            validated_sql,
            rows_for_answer,
            time_context=enriched_context,
            conversation=conversation,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("Answer generation failed: %s", exc)
        answer = (
            "Data retrieved successfully, but I could not generate a natural-language summary at the moment. "
            "Review the table above or rerun the question."
        )

    # chart if possible
    chart = derive_chart_from_rows(rows)

    # columns + rows for UI
    def build_column_definitions(keys: List[str]) -> List[Dict[str, str]]:
        out: List[Dict[str, str]] = []
        for key in keys:
            raw_label = key.replace("_", " ").strip() or key
            words = [w.capitalize() for w in raw_label.split()]
            label = " ".join(words)
            lower_key = key.lower()
            if "pct" in lower_key or "percent" in lower_key:
                label = label.replace("Pct", "%").replace("Percent", "%")
                if "%" not in label:
                    label = f"{label} %"
            if any(tok in lower_key for tok in ("revenue", "budget", "amount")) and "Lakhs" not in label:
                label = f"{label} (In Lakhs)"
            out.append({"key": key, "label": label})
        return out

    serializable_rows = rows if sanitized_rows is None else sanitized_rows
    columns = build_column_definitions(list(serializable_rows[0].keys())) if serializable_rows else []

    # final payload (keeping shape compatible with app.py expectations)
    notes_parts = [
        f"intent_metric={slots.get('metric') or 'n/a'}",
        f"granularity={slots.get('granularity') or 'n/a'}",
        f"dimension={slots.get('dimension') or 'n/a'}",
        f"date_range={slots.get('start_datetime')} to {slots.get('end_datetime')}",
    ]
    if slots.get("top"):
        notes_parts.append(f"top={slots.get('top')}")
    if notes_from_draft:
        notes_parts.append(str(notes_from_draft))
    notes = "; ".join(notes_parts)

    metadata: Dict[str, Any] = {
        "query_id": "free",                     # template-less
        "limit": slots.get("top"),
        "resolved_start_datetime": slots.get("start_datetime"),
        "resolved_end_datetime": slots.get("end_datetime"),
        "rows": serializable_rows,
        "columns": columns,
        "notes": notes,
        "query_context": {                      # persisted for follow-ups
            "metric": slots.get("metric"),
            "granularity": slots.get("granularity"),
            "dimension": slots.get("dimension"),
            "entity_filter": slots.get("entity_filter") or {},
            "start_datetime": slots.get("start_datetime"),
            "end_datetime": slots.get("end_datetime"),
            "top": slots.get("top"),
        },
    }
    if chart:
        metadata["chart"] = chart
    if validated_sql:
        metadata["sql"] = validated_sql

    return {
        "status": "ok",
        "sql": validated_sql,
        "notes": notes,
        "rows": rows,
        "sanitized_rows": sanitized_rows,
        "answer": answer,
        "query_id": "free",
        "limit": slots.get("top"),
        "resolved_start_datetime": slots.get("start_datetime"),
        "resolved_end_datetime": slots.get("end_datetime"),
        "metadata": metadata,
    }

# ------------------------------- CLI (dev) ---------------------------------

def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description="Free-form SQL generator & runner")
    parser.add_argument("question", nargs="*", help="Natural language question")
    args = parser.parse_args()
    if not args.question:
        raise SystemExit(
            "Please supply a question, e.g. python sql_rag.py 'Top 5 non performing SPVs?'"
        )
    question = " ".join(args.question)
    result = run(question)
    print(json.dumps(result, indent=2, default=str))

if __name__ == "__main__":
    main()
