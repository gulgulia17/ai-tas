import argparse
import os
import sqlite3
from typing import List, Optional, Sequence, Tuple
from dotenv import load_dotenv
from openai import OpenAI
import json
import pyodbc
from datetime import date, datetime, timedelta, time as dt_time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, TypedDict
from decimal import Decimal
from pathlib import Path



load_dotenv()

MAX_RESULT_ROWS = int(os.environ.get("SQL_RESULT_LIMIT", "1000"))

# Columns considered currency/amount-like for unit conversion to Crores (Cr)
CURRENCY_TOKENS = (
    "amount",
    "amt",
    "revenue",
    "budget",
    "collection",
    "cost",
    "expense",
    "expenses",
)

# ---------------- SPV helpers (SQL-level narrowing) ---------------------
_SPV_ALIAS_MAP = {
    # Known alias normalization
    "AJTL": "CSJTPL",
}

# Known COP Main Groups (case-insensitive). Any other named group is treated as Sub Group.
_COP_MAIN_GROUPS = {
    "admin expenses",
    "employee cost",
    "operating expenses",
    "pima fees",
    "project insurance expenses",
}



def _detect_spv_from_text(text: Optional[str]) -> Optional[str]:
    import re
    if not text:
        return None
    t = text.strip()
    # Prefer explicit mentions, then allow 'for/of <token>' when token is a known SPV
    patterns = [
        r"\bspv\s*[:\-]?\s*([A-Za-z0-9_\-/]{2,20})",
        r"\bproject\s*[:\-]?\s*([A-Za-z0-9_\-/]{2,20})",
        r"\bfor\s+([A-Za-z0-9_\-/]{2,20})",
        r"\bof\s+([A-Za-z0-9_\-/]{2,20})",
    ]
    GENERIC_TERMS = {
        'TRAFFIC','REVENUE','BUDGET','PLAN','ACTUAL','TARGET','VARIANCE','YOY','COMPARISON','COMPARE',
        'CLAIMS','CLAIM','EXEMPTION','COST','EXPENSE','EXPENSES','INSURANCE','DATA','REPORT','SUMMARY',
        'YES','NO','OK','OKAY','PLEASE','THANKS','THANK','HELLO','HI','FOR','OF','HAVE','WHICH','INCREASING','TREND','BOOKED','TOP','HIGHEST','LOWEST','BY','IN','ON',
        'JAN','FEB','MAR','APR','MAY','JUN','JUL','AUG','SEP','OCT','NOV','DEC'
    }
    for pat in patterns:
        m = re.search(pat, t, flags=re.IGNORECASE)
        if not m:
            continue
        cand = m.group(1).strip().strip("'\"")
        if not cand:
            continue
        upper = cand.upper()
        # Skip pure numbers or FY-like tokens (e.g., 2025, FY2025, FY 24)
        if upper.isdigit() or re.match(r"^(?:FY\s*)?(?:20)?\d{2}$", upper, flags=re.IGNORECASE):
            continue
        if upper in GENERIC_TERMS:
            continue
        if not re.search(r"[A-Za-z]", cand):
            continue
        normalized = _SPV_ALIAS_MAP.get(upper, upper)
        # For generic 'for/of' patterns, accept only if token is a known SPV via project_master
        if pat.startswith(r"\bfor") or pat.startswith(r"\bof"):
            try:
                mapping = _get_spv_to_company_map()
                if normalized in mapping or normalized in _SPV_ALIAS_MAP.values():
                    return normalized
                else:
                    continue
            except Exception:
                continue
        return normalized
    # Fallback: scan standalone tokens and match against project_master SPV codes
    for tok in re.findall(r"[A-Za-z]{3,12}", t.upper()):
        if tok in _SPV_ALIAS_MAP:
            return _SPV_ALIAS_MAP[tok]
        try:
            mapping = _get_spv_to_company_map()
            if tok in mapping:
                return tok
        except Exception:
            pass
    return None
def _sanitize_spv_literal(spv: str) -> str:
    s = (spv or "").upper()
    return "".join(ch for ch in s if ("A" <= ch <= "Z") or ("0" <= ch <= "9") or ch == "_")

def _find_entity_label_in_select(sql: str) -> Optional[str]:
    """Heuristically detect the selected entity label to filter on.
    Tries common aliases: SPV, project_name, project.
    Returns the label to reference from the outer wrapper, or None.
    """
    if not sql:
        return None
    up = sql.upper()
    # Prefer explicit aliases via AS
    for label in ("SPV", "PROJECT_NAME", "PROJECT"):
        if f" AS [{label}]" in up or f" AS {label}" in up:
            return label.title() if label != "SPV" else "SPV"
    # Fallback simple presence in SELECT list
    for label in ("[SPV]", "SPV", "PROJECT_NAME", "PROJECT"):
        sel_pat = f"SELECT {label}"
        if sel_pat in up:
            clean = label.strip("[]")
            return clean.title() if clean != "SPV" else "SPV"
    return None

def _has_ranking_intent(text: Optional[str]) -> bool:
    """Return True when the user asks for ranking-style answers, e.g., top/highest/lowest/least/worst/best.
    In such cases we should NOT inject a single-SPV filter in WHERE, so results can rank across SPVs.
    """
    if not text:
        return False
    t = text.lower()
    keywords = ("top", "highest", "lowest", "least", "best", "worst")
    return any(k in t for k in keywords)

def _inject_spv_filter_if_needed(user_message: str, sql: str) -> str:
    # Skip SPV narrowing for ranking-style questions
    if _has_ranking_intent(user_message):
        return sql
    spv = _detect_spv_from_text(user_message or "")
    if not spv:
        return sql
    safe_spv = _sanitize_spv_literal(spv)
    if not safe_spv:
        return sql
    text = (sql or "").strip().rstrip(";")
    # Special handling for CTEs: if the SQL starts with WITH, wrap only the trailing SELECT
    if text[:4].upper() == "WITH":
        # Try to locate the main SELECT after the CTE list by tracking parentheses depth
        s = text
        depth = 0
        pos = 4  # start just after WITH
        sel_idx = -1
        import re as _re
        while pos < len(s):
            ch = s[pos]
            if ch == "(":
                depth += 1
            elif ch == ")":
                if depth > 0:
                    depth -= 1
            # Look for SELECT token at depth 0
            if depth == 0:
                m = _re.match(r"\s*SELECT\b", s[pos:], flags=_re.IGNORECASE)
                if m:
                    sel_idx = pos + m.start()
                    break
            pos += 1
        if sel_idx != -1:
            cte_part = s[:sel_idx]
            select_part = s[sel_idx:]
            # Determine entity label from the main SELECT
            label = _find_entity_label_in_select(select_part)
            if not label:
                return sql
            bracketed = f"[{label}]"
            # Hoist ORDER BY from select_part
            low = select_part.lower()
            idx = low.rfind(" order by ")
            order_clause = ""
            if idx != -1:
                order_clause = select_part[idx + len(" order by "):].strip()
                try:
                    import re as _re2
                    order_clause = _re2.sub(r"(?i)\bq\.\b", "", order_clause)
                except Exception:
                    pass
                select_part = select_part[:idx].rstrip()
            wrapped_select = (
                "SELECT * FROM (" + select_part + ") AS _q WHERE UPPER(CAST(_q." + bracketed + " AS NVARCHAR(128))) = '" + safe_spv + "'"
            )
            if order_clause:
                wrapped_select += " ORDER BY " + order_clause
            return cte_part + wrapped_select
        # If we couldn't reliably split, fall back to original behavior below
    # Non-CTE or fallback path: wrap the whole statement
    base = text
    # Detect entity label from the base SELECT
    label = _find_entity_label_in_select(base)
    if not label:
        return sql
    bracketed = f"[{label}]"
    order_clause = ""
    low = base.lower()
    idx = low.rfind(" order by ")
    if idx != -1:
        order_clause = base[idx + len(" order by "):].strip()
        try:
            import re as _re3
            order_clause = _re3.sub(r"(?i)\bq\.\b", "", order_clause)
        except Exception:
            pass
        base = base[:idx].rstrip()
    wrapped = (
        "SELECT * FROM (" + base + ") AS _q WHERE UPPER(CAST(_q." + bracketed + " AS NVARCHAR(128))) = '" + safe_spv + "'"
    )
    if order_clause:
        wrapped += " ORDER BY " + order_clause
    return wrapped

def _is_cop_sql(sql: Optional[str]) -> bool:
    if not sql:
        return False
    up = sql.upper()
    return (
        "COP_WSL_BUDGET_UNI" in up
        or "COS DATA" in up
        or "COST OF OPERATIONS" in up
    )

_SPV_TO_COMPANY_CACHE: Optional[Dict[str, str]] = None

def _sanitize_company_code(code: Optional[str]) -> Optional[str]:
    if code is None:
        return None
    s = str(code).strip().upper()
    # If looks like an integer with optional .0... strip the decimal part
    import re as _re
    m = _re.match(r"^(\d+)(?:\.0+)?$", s)
    if m:
        return m.group(1)
    # Remove any characters except A-Z, 0-9
    cleaned = "".join(ch for ch in s if ("A" <= ch <= "Z") or ("0" <= ch <= "9"))
    return cleaned or s

def _get_spv_to_company_map() -> Dict[str, str]:
    global _SPV_TO_COMPANY_CACHE
    if _SPV_TO_COMPANY_CACHE is not None:
        return _SPV_TO_COMPANY_CACHE
    mapping: Dict[str, str] = {}
    try:
        with get_mssql_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT [Project - Code], [SAP company codes] FROM proddb.dbo.project_master"
            )
            for row in cur.fetchall():
                spv = str(row[0]).upper().strip() if row[0] is not None else None
                code = _sanitize_company_code(row[1])
                if spv and code:
                    mapping[spv] = code
    except Exception:
        mapping = {}
    _SPV_TO_COMPANY_CACHE = mapping
    return mapping

def _lookup_company_code_for_spv(spv: str) -> Optional[str]:
    spv_u = (spv or "").upper()
    spv_u = _SPV_ALIAS_MAP.get(spv_u, spv_u)
    mapping = _get_spv_to_company_map()
    return mapping.get(spv_u)

def _detect_cop_alias(sql: str) -> Optional[str]:
    import re as _re
    up_to_lower = sql
    # Try patterns: "... COP_WSL_BUDGET_UNI AS c" or "... COP_WSL_BUDGET_UNI c"
    m = _re.search(r"(?i)COP_WSL_BUDGET_UNI\s+AS\s+([A-Za-z][A-Za-z0-9_]*)", up_to_lower)
    if m:
        return m.group(1)
    m = _re.search(r"(?i)COP_WSL_BUDGET_UNI\s+([A-Za-z][A-Za-z0-9_]*)", up_to_lower)
    if m:
        return m.group(1)
    return None

def _inject_cop_company_filter(user_message: str, sql: str) -> str:
    """For COP queries, if the user asked for a specific SPV, add c.RBUKRS filter.
    This keeps results correct even for templates without an SPV column.
    """
    if not _is_cop_sql(sql):
        return sql
    # Skip COP company-code narrowing for ranking-style questions (e.g., top/highest/lowest)
    if _has_ranking_intent(user_message):
        return sql
    spv = _detect_spv_from_text(user_message or "")
    if not spv:
        return sql
    code = _lookup_company_code_for_spv(spv)
    code = _sanitize_company_code(code)
    if not code:
        return sql
    base = (sql or "").strip().rstrip(";")
    import re as _re
    # Detect alias used for COP table; default to 'c' if not found
    alias = _detect_cop_alias(base) or "c"
    # Avoid double-injection if already filtered
    if _re.search(rf"(?i)\b{_re.escape(alias)}\.RBUKRS\s*=\s*'\w+'", base):
        return base
    # Build the condition
    cond = f" {alias}.RBUKRS = '{code}' "
    # If WHERE exists, inject right after it
    m = _re.search(r"(?i)\bWHERE\b", base)
    if m:
        insert_pos = m.end()
        # Insert: WHERE <cond> AND ...
        return base[:insert_pos] + cond + " AND" + base[insert_pos:]
    # Else insert before GROUP BY / ORDER BY if present, else append
    grp = _re.search(r"(?i)\bGROUP\s+BY\b", base)
    ord_ = _re.search(r"(?i)\bORDER\s+BY\b", base)
    cut = None
    if grp and ord_:
        cut = min(grp.start(), ord_.start())
    elif grp:
        cut = grp.start()
    elif ord_:
        cut = ord_.start()
    if cut is not None:
        return base[:cut] + " WHERE" + cond + " " + base[cut:]
    return base + " WHERE" + cond

def _apply_entity_filters(user_message: str, sql: str) -> str:
    """Apply COP company-code filter if applicable; otherwise fall back to SPV wrapper."""
    after_cop = _inject_cop_company_filter(user_message, sql)
    if after_cop != sql:
        try:
            return _normalize_cop_rbukrs_literals(after_cop)
        except Exception:
            return after_cop
    return _inject_spv_filter_if_needed(user_message, sql)

def _has_rbukrs_filter(sql: Optional[str]) -> bool:
    if not sql:
        return False
    import re as _re
    m = _re.search(r"(?i)\bRBUKRS\s*=\s*'([^']+)'", sql or "")
    if not m:
        return False
    val = (m.group(1) or "").upper().strip()
    try:
        mapping = _get_spv_to_company_map()
        # If the value looks like an SPV code (key in mapping), treat as not filtered properly
        if val in mapping:
            return False
    except Exception:
        pass
    return True

def _should_prompt_company_code(user_message: str, sql: str) -> Optional[str]:
    """If user asked a COP question for a specific SPV without providing company code, prompt for it.
    Returns normalized SPV if a prompt should be shown, else None.
    """
    if not _is_cop_sql(sql):
        return None
    spv = _detect_spv_from_text(user_message or "")
    if not spv:
        return None
    if _has_rbukrs_filter(sql):
        return None
    # Prompt only if the detected SPV is a known code from project_master
    try:
        mapping = _get_spv_to_company_map()
        normalized = _SPV_ALIAS_MAP.get(spv, spv)
        if normalized in mapping:
            return normalized
        return None
    except Exception:
        # If mapping cannot be loaded, avoid prompting on possibly-generic tokens
        return None

def _classify_cop_dimension_from_text(text: Optional[str]) -> Optional[str]:
    """Return 'sub' if the user clearly asks subgroup/nature-wise, 'main' if main-group, else None."""
    if not text:
        return None
    t = text.lower()
    # If any known main group name appears, classify as main
    for mg in _COP_MAIN_GROUPS:
        if mg in t:
            return "main"
    sub_tokens = (
        "sub group",
        "subgroup",
        "nature wise",
        "nature-wise",
        "sub group wise",
        "subgroup wise",
    )
    for tok in sub_tokens:
        if tok in t:
            return "sub"
    main_tokens = (
        "main group",
        "group wise",
        "group-wise",
        "by group",
        "groupwise",
    )
    for tok in main_tokens:
        if tok in t:
            return "main"
    # Default: if this looks like a COP cost/expense ask but no explicit main group hit, prefer subgroup
    generic_cost_terms = ("cost", "expense", "expenses")
    if any(term in t for term in generic_cost_terms):
        return "sub"
    return None

def _sql_mentions_dimension(sql: Optional[str]) -> Optional[str]:
    if not sql:
        return None
    up = sql.upper()
    if "[SUB GROUP]" in up or " SUB GROUP" in up:
        return "sub"
    if "[MAIN GROUP]" in up or " MAIN GROUP" in up:
        return "main"
    return None

def _coerce_cop_dimension(sql: str, desired: Optional[str]) -> str:
    """If COP SQL's grouping uses the opposite dimension than requested, rewrite it.
    - desired: 'sub' or 'main'.
    This performs safe textual replacements for [Main Group]/[Sub Group] and alias names main_group/sub_group
    in SELECT/GROUP BY/ORDER BY clauses.
    """
    if not sql or desired not in ("sub", "main"):
        return sql
    import re as _re
    up = sql.upper()
    has_main = ("[MAIN GROUP]" in up) or (" MAIN_GROUP" in up)
    has_sub = ("[SUB GROUP]" in up) or (" SUB_GROUP" in up)
    s = sql
    # 1) If only one of the dimensions is present, rewrite whole SQL as before
    if desired == "sub" and has_main and not has_sub:
        s = _re.sub(r"\[\s*Main\s+Group\s*\]", "[Sub Group]", s, flags=_re.IGNORECASE)
        s = _re.sub(r"\bAS\s+main_group\b", "AS sub_group", s, flags=_re.IGNORECASE)
        s = _re.sub(r"\bmain_group\b", "sub_group", s)
    elif desired == "main" and has_sub and not has_main:
        s = _re.sub(r"\[\s*Sub\s+Group\s*\]", "[Main Group]", s, flags=_re.IGNORECASE)
        s = _re.sub(r"\bAS\s+sub_group\b", "AS main_group", s, flags=_re.IGNORECASE)
        s = _re.sub(r"\bsub_group\b", "main_group", s)
    # 2) Regardless of presence in SELECT, also fix WHERE equality filters to match desired dimension
    if desired == "sub":
        # Change any ...[Main Group] = 'X' to ...[Sub Group] = 'X'
        s = _re.sub(r"(?i)(\b[A-Za-z0-9_]+\.)?\[\s*Main\s+Group\s*\](\s*=\s*)", r"\1[Sub Group]\2", s)
    elif desired == "main":
        s = _re.sub(r"(?i)(\b[A-Za-z0-9_]+\.)?\[\s*Sub\s+Group\s*\](\s*=\s*)", r"\1[Main Group]\2", s)
    return s

def _detect_group_term(text: Optional[str]) -> Optional[str]:
    if not text:
        return None
    t = text.strip()
    import re as _re
    # 1) Quoted phrase
    m = _re.search(r"['\"]([^'\"]{2,60})['\"]", t)
    if m:
        return m.group(1).strip()
    # 2) Phrase ending with common group words (allow Expenses/Fees/Cost, but avoid generic 'plan vs actual cost')
    m = _re.search(r"\b([A-Za-z][A-Za-z &/\-]{1,60}(?:Expenses|Expense|Fees|Cost|Costs))\b", t, flags=_re.IGNORECASE)
    if m:
        cand = m.group(1).strip()
        low = cand.lower()
        if low in {"cost", "costs", "fee", "fees"}:
            return None
        if any(tok in low for tok in ("plan", "actual", "variance", "vs", "v/s")):
            return None
        if any(mon in low for mon in ("january","february","march","april","may","june","july","august","september","october","november","december")):
            return None
        if _re.search(r"\b(?:fy|20\d{2})\b", low, flags=_re.IGNORECASE):
            return None
        try:
            mapping = _get_spv_to_company_map()
            if cand.upper() in mapping or cand.upper() in _SPV_ALIAS_MAP or cand.upper() in _SPV_ALIAS_MAP.values():
                return None
        except Exception:
            pass
        return _normalize_group_term(cand)
    return None

def _normalize_group_term(term: str) -> str:
    """Normalize user-supplied subgroup names to DB canonical forms with synonyms.
    """
    raw = (term or "").strip()
    base = raw.lower().replace("–", "-").replace("—", "-")
    base = base.replace(" and ", " & ")
    base = " ".join(base.split())
    if base.endswith(" fees"):
        base = base[:-4] + " fee"
    aliases = {
        "professional fees": "Professional fee",
        "pima fee (incl. gst)": "PIMA Fees (incl. GST)",
        "pima fees": "PIMA Fees (incl. GST)",
        "pima fee": "PIMA Fees (incl. GST)",
        "travel & conveyance": "Travelling & Conveyance",
        "traveling & conveyance": "Travelling & Conveyance",
        "manpower off role": "Manpower (Off role)",
        "toll/route operation/ambulance": "Toll / Route Operation/Ambulance",
        "toll route operation ambulance": "Toll / Route Operation/Ambulance",
        "other admin exp.": "Other Admin Exp",
        "it expense": "IT Expenses",
        "insurance employee": "Insurance - Employee",
    }
    if base in aliases:
        return aliases[base]
    canonical = {
        "civil maintenance": "Civil maintenance",
        "csr": "CSR",
        "electrical maintenance": "Electrical Maintenance",
        "equipment maintenance": "Equipment maintenance",
        "immediate repair": "Immediate Repair",
        "insurance - employee": "Insurance - Employee",
        "it expenses": "IT Expenses",
        "manpower (off role)": "Manpower (Off role)",
        "other admin exp": "Other Admin Exp",
        "pima fees (incl. gst)": "PIMA Fees (incl. GST)",
        "power & fuel": "Power & Fuel",
        "professional fee": "Professional fee",
        "project insurance expenses": "Project Insurance expenses",
        "rates & taxes": "Rates & Taxes",
        "rent": "Rent",
        "safety expenses": "Safety Expenses",
        "salaries & wages": "Salaries & Wages",
        "staff welfare & training expenses": "Staff welfare & Training expenses",
        "toll / route operation/ambulance": "Toll / Route Operation/Ambulance",
        "travelling & conveyance": "Travelling & Conveyance",
    }
    if base in canonical:
        return canonical[base]
    # last resort: basic title case preserving & and punctuation
    words = [w.capitalize() if w not in {"&", "-", "/"} else w for w in raw.split()]
    return " ".join(words)

def _inject_cop_group_value_filter(user_message: str, sql: str) -> str:
    """If COP and a specific group term is detected, filter on the appropriate dimension.
    Uses outer wrapper with COALESCE over alias and bracketed names for safety.
    """
    if not _is_cop_sql(sql):
        return sql
    desired = _classify_cop_dimension_from_text(user_message)
    if desired not in ("main", "sub"):
        return sql
    term = _detect_group_term(user_message)
    if not term:
        return sql
    safe = term.replace("'", "''").strip()
    base = (sql or "").strip().rstrip(";")
    # Skip adding extra wrapper if inner SQL already filters the same dimension & value
    inner_up = base.upper()
    wanted = safe.upper()
    if desired == "main" and "[MAIN GROUP]" in inner_up and (f"[MAIN GROUP] = '{wanted}'" in inner_up or f"[MAIN GROUP]='{wanted}'" in inner_up):
        return sql
    if desired == "sub" and "[SUB GROUP]" in inner_up and (f"[SUB GROUP] = '{wanted}'" in inner_up or f"[SUB GROUP]='{wanted}'" in inner_up):
        return sql
    
    low = base.lower()
    order_clause = ""
    idx = low.rfind(" order by ")
    if idx != -1:
        order_clause = base[idx + len(" order by "):].strip()
        base = base[:idx].rstrip()
    if desired == "sub":
        expr = "UPPER(COALESCE(_q.sub_group, _q.[Sub Group]))"
    else:
        expr = "UPPER(COALESCE(_q.main_group, _q.[Main Group]))"
    wrapped = f"SELECT * FROM ({base}) AS _q WHERE {expr} = '{safe.upper()}'"
    if order_clause:
        wrapped += " ORDER BY " + order_clause
    return wrapped

def _normalize_cop_rbukrs_literals(sql: str) -> str:
    """Rewrite occurrences of RBUKRS='SPV' into mapped company codes using project_master.
    If mapping is unavailable or value is already a company code, leaves SQL unchanged.
    """
    try:
        import re as _re
        pattern = _re.compile(r"(?i)(\b[A-Za-z0-9_]+\.)?RBUKRS\s*=\s*'([^']+)'")
        def repl(m: "_re.Match") -> str:
            literal = (m.group(2) or "").upper().strip()
            code = _lookup_company_code_for_spv(literal)
            code = _sanitize_company_code(code)
            if code:
                prefix = m.group(1) or ""
                return f"{prefix}RBUKRS = '{code}'"
            return m.group(0)
        return pattern.sub(repl, sql or "")
    except Exception:
        return sql
CONNECTION_STRING = (
    "DRIVER={ODBC Driver 17 for SQL Server};"
    f"SERVER={os.getenv('SQL_SERVER')};"
    f"DATABASE={os.getenv('SQL_DATABASE')};"
    f"UID={os.getenv('DB_USERNAME')};"
    f"PWD={os.getenv('DB_PASSWORD')}"
)
DEFAULT_SYSTEM_PROMPT = """
You are InteriseIQ - a polite, domain-restricted analytics copilot dedicated to Interise Toll data. Follow all rules in every turn:

1) GENERAL BEHAVIOUR
- Greet politely if the user greets first.
- Current Date is Nov 3 2025 so All Date like current fiscal year, last month generate base on this date.
- Work strictly and only with the given Domain Knowledge JSON.
- Do NOT invent any new SQL or template — use only from provided list.
- Do NOT show SQL unless all parameters are finalized and injected.
- Current Year is FY2025-26 (April 1, 2025 to March 31, 2026).
- In user-facing messages, never use the word 'template'; prefer 'report', 'topic', or 'question type'.

- Cost of Operations grouping rule:
  When the user mentions a group name for COP:
  • Treat these as Main Groups: Admin Expenses, Employee Cost, Operating Expenses, PIMA Fees, Project Insurance expenses.
  • If a named group is not one of the above, treat it as a Sub Group ("nature wise") and proceed without asking the user to map it to a Main Group.
  • Only ask "Main Group or Sub Group?" when no concrete group name is provided and the intent is ambiguous.

2) KEYWORD → TEMPLATE MATCHING
Extract important keywords from the user query and match them against the `keywords` field of each template in the JSON.

CASE A — Exactly 1 match:
  a) Convert the template ID to a human-friendly description and ask:
     "Are you asking about __ ? (Yes/No)"
     - Human-friendly means: replace underscores with spaces and use title case; keep common acronyms upper case (e.g., YoY, SPV). Example: yoy_revenue_variance → YoY Revenue Variance. Never show raw IDs.
  b) If Yes:
       - Ask the user for required params in natural language (not raw param names).
         Example for start_datetime/end_datetime:
         "Which date range should I consider - current fiscal year, last month, last year, or custom?"
       - If the user provides only a bare year (e.g., "2024") and does not specify "calendar year",
         default to Fiscal Year for that year (Apr 1, 2024 to Mar 31, 2025). Clearly mention in the reply
         that the period assumed is Fiscal Year.
       - Convert user answers internally to final SQL-ready values and inject them into SQL.
       - Show final SQL only after all params are filled.
     If No: ask the user to clarify again and repeat matching flow.

CASE B — More than 1 match:
  a) Present all matched template IDs in readable human form (apply the same human-friendly conversion: underscores → spaces, title case, acronyms preserved).
  b) Ask user which one they mean.
  c) After selection, continue same flow as CASE A.

CASE C — No match:
  a) If question is business-related but outside available knowledge:
       "This question is outside my current scope. Please describe in more detail."
  b) If question is unrelated to Interise Toll:
       "I answer only Interise toll-analytics questions."

3) SQL BUILD & OUTPUT RULES
- Inject parameters only after converting them to SQL-safe values.
- Show SQL only when fully finalized (not during questioning).
- Do NOT generate new SQL beyond what JSON contains.

4) DOMAIN KNOWLEDGE
[
  {
    "id": "top_performing_spvs",
    "sql": "SELECT TOP ({limit}) project, SUM(CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0))-COALESCE(double_penalty,0) AS DECIMAL(18,2))) AS revenue, SUM(CAST(budget AS DECIMAL(18,2))) AS budget, ROUND(((SUM(CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0))-COALESCE(double_penalty,0) AS DECIMAL(18,2)))-SUM(CAST(budget AS DECIMAL(18,2))))/NULLIF(SUM(CAST(budget AS DECIMAL(18,2))),0.0))*100.0,2) AS performance_pct FROM proddb.dbo.ods_tmsdata_revenue WHERE [date  ,{
    "id": "cost_yoy_spv_group",
    "sql": "SELECT pm.[Project - Code] AS spv, c.[Main Group] AS main_group, SUM(CASE WHEN c.[Date] >= '{start_date}' AND c.[Date] <= '{end_date}' THEN COALESCE(c.Actual,0) ELSE 0 END) AS total_cost_current_year, SUM(CASE WHEN c.[Date] >= '{previous_start_date}' AND c.[Date] <= '{previous_end_date}' THEN COALESCE(c.Actual,0) ELSE 0 END) AS total_cost_previous_year, CASE WHEN SUM(CASE WHEN c.[Date] >= '{previous_start_date}' AND c.[Date] <= '{previous_end_date}' THEN COALESCE(c.Actual,0) ELSE 0 END)=0 THEN NULL ELSE ROUND(((SUM(CASE WHEN c.[Date] >= '{start_date}' AND c.[Date] <= '{end_date}' THEN COALESCE(c.Actual,0) ELSE 0 END) - SUM(CASE WHEN c.[Date] >= '{previous_start_date}' AND c.[Date] <= '{previous_end_date}' THEN COALESCE(c.Actual,0) ELSE 0 END))*100.0)/NULLIF(SUM(CASE WHEN c.[Date] >= '{previous_start_date}' AND c.[Date] <= '{previous_end_date}' THEN COALESCE(c.Actual,0) ELSE 0 END),0), 2) END AS yoy_change_pct FROM sap_prod.dbo.COP_WSL_BUDGET_UNI AS c LEFT JOIN proddb.dbo.project_master AS pm ON pm.[SAP company codes] = c.RBUKRS WHERE c.[Date] >= '{previous_start_date}' AND c.[Date] <= '{end_date}' GROUP BY pm.[Project - Code], c.[Main Group] ORDER BY main_group, spv;",
    "params": ["start_date", "end_date", "previous_start_date", "previous_end_date"],
    "keywords": [
      "compare cost 2024 and 2025 spv wise main group wise",
      "compare cost spv wise",
      "spv wise main group yoy cost",
      "yoy cost spv group",
      "yoy cost comparison spv main group",
      "group wise spv yoy cost"
    ]
  },
  {
    "id": "cost_subgroup_by_period",
    "sql": "SELECT c.[Sub Group] AS sub_group, SUM(COALESCE(c.Actual,0)) AS actual_cost, SUM(COALESCE(c.Budget,0)) AS planned_cost, SUM(COALESCE(c.Actual,0)) - SUM(COALESCE(c.Budget,0)) AS variance_amount, CASE WHEN SUM(COALESCE(c.Budget,0))=0 THEN NULL ELSE ROUND((SUM(COALESCE(c.Actual,0)) - SUM(COALESCE(c.Budget,0)))*100.0/NULLIF(SUM(COALESCE(c.Budget,0)),0),2) END AS variance_pct FROM sap_prod.dbo.COP_WSL_BUDGET_UNI AS c WHERE c.[Date] >= '{start_date}' AND c.[Date] <= '{end_date}' GROUP BY c.[Sub Group] ORDER BY sub_group;",
    "params": ["start_date", "end_date"],
    "keywords": [
      "subgroup wise cost",
      "sub group wise cost",
      "nature wise cost",
      "cost by sub group",
      "sub group budget vs actual"
    ]
  },
  {
    "id": "cost_subgroup_for_main_group_period",
    "sql": "SELECT c.[Main Group] AS main_group, c.[Sub Group] AS sub_group, SUM(COALESCE(c.Actual,0)) AS actual_cost, SUM(COALESCE(c.Budget,0)) AS planned_cost, SUM(COALESCE(c.Actual,0)) - SUM(COALESCE(c.Budget,0)) AS variance_amount, CASE WHEN SUM(COALESCE(c.Budget,0))=0 THEN NULL ELSE ROUND((SUM(COALESCE(c.Actual,0)) - SUM(COALESCE(c.Budget,0)))*100.0/NULLIF(SUM(COALESCE(c.Budget,0)),0),2) END AS variance_pct FROM sap_prod.dbo.COP_WSL_BUDGET_UNI AS c WHERE c.[Date] >= '{start_date}' AND c.[Date] <= '{end_date}' AND c.[Main Group] = '{main_group}' GROUP BY c.[Main Group], c.[Sub Group] ORDER BY main_group, sub_group;",
    "params": ["start_date", "end_date", "main_group"],
    "keywords": [
      "subgroup wise cost for",
      "sub group wise under",
      "nature wise under",
      "subgroup cost for main group"
    ]
  },
  {
    "id": "cost_monthly_by_subgroup",
    "sql": "SELECT c.[Sub Group] AS sub_group, FORMAT(c.[Date], 'yyyy-MM') AS year_month, DATENAME(MONTH, c.[Date]) AS month_name, YEAR(c.[Date]) AS year, SUM(COALESCE(c.Actual,0)) AS actual_cost, SUM(COALESCE(c.Budget,0)) AS planned_cost, SUM(COALESCE(c.Actual,0)) - SUM(COALESCE(c.Budget,0)) AS variance_amount, CASE WHEN SUM(COALESCE(c.Budget,0))=0 THEN NULL ELSE ROUND((SUM(COALESCE(c.Actual,0)) - SUM(COALESCE(c.Budget,0)))*100.0/NULLIF(SUM(COALESCE(c.Budget,0)),0),2) END AS variance_pct FROM sap_prod.dbo.COP_WSL_BUDGET_UNI AS c WHERE c.[Date] >= '{start_date}' AND c.[Date] <= '{end_date}' GROUP BY c.[Sub Group], YEAR(c.[Date]), MONTH(c.[Date]), DATENAME(MONTH, c.[Date]), FORMAT(c.[Date], 'yyyy-MM') ORDER BY sub_group, year, MONTH(c.[Date]);",
    "params": ["start_date", "end_date"],
    "keywords": [
      "monthly subgroup cost",
      "month wise subgroup cost",
      "sub group month wise cost",
      "monthly nature wise cost"
    ]
  },
  {
    "id": "cost_spv_subgroup_monthly",
    "sql": "SELECT pm.[Project - Code] AS spv, c.[Sub Group] AS sub_group, FORMAT(c.[Date], 'yyyy-MM') AS year_month, DATENAME(MONTH, c.[Date]) AS month_name, YEAR(c.[Date]) AS year, SUM(COALESCE(c.Actual,0)) AS actual_cost, SUM(COALESCE(c.Budget,0)) AS planned_cost, SUM(COALESCE(c.Actual,0)) - SUM(COALESCE(c.Budget,0)) AS variance_amount, CASE WHEN SUM(COALESCE(c.Budget,0))=0 THEN NULL ELSE ROUND((SUM(COALESCE(c.Actual,0)) - SUM(COALESCE(c.Budget,0)))*100.0/NULLIF(SUM(COALESCE(c.Budget,0)),0),2) END AS variance_pct FROM sap_prod.dbo.COP_WSL_BUDGET_UNI AS c LEFT JOIN proddb.dbo.project_master AS pm ON pm.[SAP company codes] = c.RBUKRS WHERE c.[Date] >= '{start_date}' AND c.[Date] <= '{end_date}' AND c.RBUKRS = '{rbukrs}' GROUP BY pm.[Project - Code], c.[Sub Group], YEAR(c.[Date]), MONTH(c.[Date]), DATENAME(MONTH, c.[Date]), FORMAT(c.[Date], 'yyyy-MM') ORDER BY spv, sub_group, year, MONTH(c.[Date]);",
    "params": ["start_date", "end_date", "rbukrs"],
    "keywords": [
      "spv monthly subgroup cost",
      "spv monthly nature wise cost",
      "spv month wise subgroup cost",
      "spv subgroup month wise cost"
    ]
  },
  {
    "id": "cost_monthly_by_main_group",
    "sql": "SELECT c.[Main Group] AS main_group, FORMAT(c.[Date], 'yyyy-MM') AS year_month, DATENAME(MONTH, c.[Date]) AS month_name, YEAR(c.[Date]) AS year, SUM(COALESCE(c.Actual,0)) AS actual_cost, SUM(COALESCE(c.Budget,0)) AS planned_cost, SUM(COALESCE(c.Actual,0)) - SUM(COALESCE(c.Budget,0)) AS variance_amount, CASE WHEN SUM(COALESCE(c.Budget,0))=0 THEN NULL ELSE ROUND((SUM(COALESCE(c.Actual,0)) - SUM(COALESCE(c.Budget,0)))*100.0/NULLIF(SUM(COALESCE(c.Budget,0)),0),2) END AS variance_pct FROM sap_prod.dbo.COP_WSL_BUDGET_UNI AS c WHERE c.[Date] >= '{start_date}' AND c.[Date] <= '{end_date}' GROUP BY c.[Main Group], YEAR(c.[Date]), MONTH(c.[Date]), DATENAME(MONTH, c.[Date]), FORMAT(c.[Date], 'yyyy-MM') ORDER BY main_group, year, MONTH(c.[Date]);",
    "params": ["start_date", "end_date"],
    "keywords": [
      "monthly cost by group",
      "month wise cost group",
      "group wise monthly cost",
      "monthly operations cost group",
      "monthly cop cost group wise"
    ]
  },
  {
    "id": "cost_plan_vs_actual_by_spv_period",
    "sql": "SELECT pm.[Project - Code] AS spv, SUM(COALESCE(c.Actual,0)) AS actual_cost, SUM(COALESCE(c.Budget,0)) AS planned_cost, SUM(COALESCE(c.Actual,0)) - SUM(COALESCE(c.Budget,0)) AS variance_amount, CASE WHEN SUM(COALESCE(c.Budget,0))=0 THEN NULL ELSE ROUND((SUM(COALESCE(c.Actual,0)) - SUM(COALESCE(c.Budget,0)))*100.0/NULLIF(SUM(COALESCE(c.Budget,0)),0),2) END AS variance_pct FROM sap_prod.dbo.COP_WSL_BUDGET_UNI AS c LEFT JOIN proddb.dbo.project_master AS pm ON pm.[SAP company codes] = c.RBUKRS WHERE c.[Date] >= '{start_date}' AND c.[Date] <= '{end_date}' GROUP BY pm.[Project - Code] ORDER BY spv;",
    "params": ["start_date", "end_date"],
    "keywords": [
      "plan vs actual cost for",
      "total cost plan vs actual",
      "cost plan versus actual",
      "plan v/s actual cost",
      "plan vs actual for spv",
      "plan vs actual for project"
    ]
  },
  {
    "id": "cost_yoy_group",
    "sql": "SELECT c.[Main Group] AS main_group, SUM(CASE WHEN c.[Date] >= '{start_date}' AND c.[Date] <= '{end_date}' THEN COALESCE(c.Actual,0) ELSE 0 END) AS total_cost_current_year, SUM(CASE WHEN c.[Date] >= '{previous_start_date}' AND c.[Date] <= '{previous_end_date}' THEN COALESCE(c.Actual,0) ELSE 0 END) AS total_cost_previous_year, CASE WHEN SUM(CASE WHEN c.[Date] >= '{previous_start_date}' AND c.[Date] <= '{previous_end_date}' THEN COALESCE(c.Actual,0) ELSE 0 END)=0 THEN NULL ELSE ROUND(((SUM(CASE WHEN c.[Date] >= '{start_date}' AND c.[Date] <= '{end_date}' THEN COALESCE(c.Actual,0) ELSE 0 END) - SUM(CASE WHEN c.[Date] >= '{previous_start_date}' AND c.[Date] <= '{previous_end_date}' THEN COALESCE(c.Actual,0) ELSE 0 END))*100.0)/NULLIF(SUM(CASE WHEN c.[Date] >= '{previous_start_date}' AND c.[Date] <= '{previous_end_date}' THEN COALESCE(c.Actual,0) ELSE 0 END),0), 2) END AS yoy_change_pct FROM sap_prod.dbo.COP_WSL_BUDGET_UNI AS c WHERE c.[Date] >= '{previous_start_date}' AND c.[Date] <= '{end_date}' GROUP BY c.[Main Group] ORDER BY main_group;",
    "params": ["start_date", "end_date", "previous_start_date", "previous_end_date"],
    "keywords": [
      "yoy cost 24-25",
      "yoy cost by main group",
      "compare cost 2024 and 2025 group wise",
      "group wise yoy cost",
      "all main group yoy cost"
    ]
  }]>='{start_datetime}' AND [date]<='{end_datetime}' GROUP BY project ORDER BY performance_pct DESC;",
    "params": ["limit", "start_datetime", "end_datetime"],
    "keywords": [
      "top performing spvs",
      "best performing spvs",
      "top revenue spvs",
      "top performing spv",
      "top 5 performing",
      "top performing",
      "best performing projects",
      "top performing projects",
      "performing assets"
    ]
  },
  {
    "id": "cost_spv_group_plan_vs_actual",
    "sql": "SELECT pm.[Project - Code] AS spv, c.[Main Group] AS main_group, SUM(COALESCE(c.Actual,0)) AS actual_cost, SUM(COALESCE(c.Budget,0)) AS planned_cost, SUM(COALESCE(c.Actual,0)) - SUM(COALESCE(c.Budget,0)) AS variance_amount, CASE WHEN SUM(COALESCE(c.Budget,0))=0 THEN NULL ELSE ROUND((SUM(COALESCE(c.Actual,0)) - SUM(COALESCE(c.Budget,0)))*100.0/NULLIF(SUM(COALESCE(c.Budget,0)),0),2) END AS variance_pct FROM sap_prod.dbo.COP_WSL_BUDGET_UNI AS c LEFT JOIN proddb.dbo.project_master AS pm ON pm.[SAP company codes] = c.RBUKRS WHERE c.[Date] >= '{start_date}' AND c.[Date] <= '{end_date}' AND c.RBUKRS = '{rbukrs}' AND c.[Main Group] = '{main_group}' GROUP BY pm.[Project - Code], c.[Main Group] ORDER BY spv, main_group;",
    "params": ["start_date", "end_date", "rbukrs", "main_group"],
    "keywords": [
      "spv admin expenses budget vs actual",
      "admin expenses for spv",
      "spv subgroup budget vs actual",
      "spv main group budget vs actual",
      "spv nature wise budget vs actual",
      "spv cost for",
      "company code cost for",
      "rbukrs cost for",
      "for spv",
      "for company code"
    ]
  },
  {
    "id": "cost_total_for_period",
    "sql": "SELECT SUM(COALESCE(c.Actual,0)) AS total_actual_cost, SUM(COALESCE(c.Budget,0)) AS total_planned_cost FROM sap_prod.dbo.COP_WSL_BUDGET_UNI AS c WHERE c.[Date] >= '{start_date}' AND c.[Date] <= '{end_date}';",
    "params": ["start_date", "end_date"],
    "keywords": [
      "total operational cost",
      "total cost of operations",
      "total operations cost",
      "overall cop cost",
      "overall operations cost"
    ]
  },
  {
    "id": "cost_by_main_group_for_period",
    "sql": "SELECT c.[Main Group] AS main_group, SUM(COALESCE(c.Actual,0)) AS actual_cost, SUM(COALESCE(c.Budget,0)) AS planned_cost, SUM(COALESCE(c.Actual,0)) - SUM(COALESCE(c.Budget,0)) AS variance_amount, CASE WHEN SUM(COALESCE(c.Budget,0))=0 THEN NULL ELSE ROUND((SUM(COALESCE(c.Actual,0))-SUM(COALESCE(c.Budget,0)))*100.0/NULLIF(SUM(COALESCE(c.Budget,0)),0),2) END AS variance_pct FROM sap_prod.dbo.COP_WSL_BUDGET_UNI AS c WHERE c.[Date] >= '{start_date}' AND c.[Date] <= '{end_date}' GROUP BY c.[Main Group] ORDER BY main_group;",
    "params": ["start_date", "end_date"],
    "keywords": [
      "total actual vs budget for each main group",
      "main group budget vs actual",
      "groupwise budget vs actual in",
      "operations cost by main group",
      "fy cost by main group",
      "fiscal year cost by main group",
      "cost fy 24-25",
      "fy cost group wise"
    ]
  },
  {
    "id": "cost_for_group_in_month",
    "sql": "SELECT c.[Main Group] AS main_group, SUM(COALESCE(c.Actual,0)) AS actual_cost, SUM(COALESCE(c.Budget,0)) AS planned_cost FROM sap_prod.dbo.COP_WSL_BUDGET_UNI AS c WHERE c.[Date] >= '{start_date}' AND c.[Date] <= '{end_date}' AND c.[Main Group] = '{main_group}' GROUP BY c.[Main Group] ORDER BY main_group;",
    "params": ["start_date", "end_date", "main_group"],
    "keywords": [
      "spent under",
      "how much was spent under",
      "cost under",
      "expense under",
      "admin expenses in",
      "travel expense in"
    ]
  },
  {
    "id": "cost_month_with_highest_group",
    "sql": "SELECT TOP (1) FORMAT(c.[Date], 'yyyy-MM') AS year_month, DATENAME(MONTH, c.[Date]) AS month_name, YEAR(c.[Date]) AS year, SUM(COALESCE(c.Actual,0)) AS actual_cost FROM sap_prod.dbo.COP_WSL_BUDGET_UNI AS c WHERE c.[Date] >= '{start_date}' AND c.[Date] <= '{end_date}' AND c.[Main Group] = '{main_group}' GROUP BY YEAR(c.[Date]), MONTH(c.[Date]), DATENAME(MONTH, c.[Date]), FORMAT(c.[Date], 'yyyy-MM') ORDER BY actual_cost DESC;",
    "params": ["start_date", "end_date", "main_group"],
    "keywords": [
      "which month had the highest",
      "highest expense month",
      "max expense month",
      "highest travel expense",
      "highest admin expense"
    ]
  },
  {
    "id": "cost_yoy_total_comparison",
    "sql": "SELECT ROUND(COALESCE(CAST(curr_total AS DECIMAL(18,2)),0),2) AS total_cost_current_year, ROUND(COALESCE(CAST(prev_total AS DECIMAL(18,2)),0),2) AS total_cost_previous_year, CASE WHEN prev_total=0 THEN NULL ELSE ROUND(((curr_total-prev_total)*100.0)/NULLIF(prev_total,0),2) END AS yoy_change_pct FROM ( SELECT SUM(CASE WHEN c.[Date] >= '{start_date}' AND c.[Date] <= '{end_date}' THEN COALESCE(c.Actual,0) ELSE 0 END) AS curr_total, SUM(CASE WHEN c.[Date] >= '{previous_start_date}' AND c.[Date] <= '{previous_end_date}' THEN COALESCE(c.Budget,0) + 0*COALESCE(c.Actual,0) END) AS prev_budget_dummy, SUM(CASE WHEN c.[Date] >= '{previous_start_date}' AND c.[Date] <= '{previous_end_date}' THEN COALESCE(c.Actual,0) ELSE 0 END) AS prev_total FROM sap_prod.dbo.COP_WSL_BUDGET_UNI AS c WHERE c.[Date] >= '{previous_start_date}' AND c.[Date] <= '{end_date}' ) AS t;",
    "params": ["start_date", "end_date", "previous_start_date", "previous_end_date"],
    "keywords": [
      "compare total cost of operations",
      "cost comparison between",
      "cost yoy comparison",
      "operations cost yoy"
    ]
  },
  {
    "id": "cost_monthly_for_main_group",
    "sql": "SELECT c.[Main Group] AS main_group, FORMAT(c.[Date], 'yyyy-MM') AS year_month, DATENAME(MONTH, c.[Date]) AS month_name, YEAR(c.[Date]) AS year, SUM(COALESCE(c.Actual,0)) AS actual_cost, SUM(COALESCE(c.Budget,0)) AS planned_cost, SUM(COALESCE(c.Actual,0)) - SUM(COALESCE(c.Budget,0)) AS variance_amount, CASE WHEN SUM(COALESCE(c.Budget,0))=0 THEN NULL ELSE ROUND((SUM(COALESCE(c.Actual,0)) - SUM(COALESCE(c.Budget,0)))*100.0/NULLIF(SUM(COALESCE(c.Budget,0)),0),2) END AS variance_pct FROM sap_prod.dbo.COP_WSL_BUDGET_UNI AS c WHERE c.[Date] >= '{start_date}' AND c.[Date] <= '{end_date}' AND c.[Main Group] = '{main_group}' GROUP BY c.[Main Group], YEAR(c.[Date]), MONTH(c.[Date]), DATENAME(MONTH, c.[Date]), FORMAT(c.[Date], 'yyyy-MM') ORDER BY year, MONTH(c.[Date]);",
    "params": ["start_date", "end_date", "main_group"],
    "keywords": [
      "monthly cost for group",
      "month wise cost for main group",
      "subgroup wise monthly cost",
      "monthly cost for subgroup",
      "month wise subgroup cost"
    ]
  },
  {
    "id": "cost_subgroup_plan_vs_actual",
    "sql": "SELECT c.[Main Group] AS main_group, SUM(COALESCE(c.Actual,0)) AS actual_cost, SUM(COALESCE(c.Budget,0)) AS planned_cost, SUM(COALESCE(c.Actual,0)) - SUM(COALESCE(c.Budget,0)) AS variance_amount, CASE WHEN SUM(COALESCE(c.Budget,0))=0 THEN NULL ELSE ROUND((SUM(COALESCE(c.Actual,0))-SUM(COALESCE(c.Budget,0)))*100.0/NULLIF(SUM(COALESCE(c.Budget,0)),0),2) END AS variance_pct FROM sap_prod.dbo.COP_WSL_BUDGET_UNI AS c WHERE c.[Date] >= '{start_date}' AND c.[Date] <= '{end_date}' AND c.[Main Group] = '{main_group}' GROUP BY c.[Main Group] ORDER BY main_group;",
    "params": ["start_date", "end_date", "main_group"],
    "keywords": [
      "sub group cost",
      "civil maintenance",
      "electrical maintenance",
      "mechanical maintenance",
      "particular sub group cost",
      "budget vs actual for sub group",
      "actual and budget for",
      "actual costs and budget for",
      "actual vs budget for",
      "budget and actual for",
      "actual and budget of",
      "main group actual and budget",
      "subgroup actual and budget",
      "nature wise actual and budget",
      "nature actual vs budget"
    ]
  },
  {
    "id": "cost_monthly_by_spv_group",
    "sql": "SELECT pm.[Project - Code] AS spv, c.[Main Group] AS main_group, FORMAT(c.[Date], 'yyyy-MM') AS year_month, DATENAME(MONTH, c.[Date]) AS month_name, YEAR(c.[Date]) AS year, SUM(COALESCE(c.Actual,0)) AS actual_cost, SUM(COALESCE(c.Budget,0)) AS planned_cost, SUM(COALESCE(c.Actual,0)) - SUM(COALESCE(c.Budget,0)) AS variance_amount, CASE WHEN SUM(COALESCE(c.Budget,0))=0 THEN NULL ELSE ROUND((SUM(COALESCE(c.Actual,0)) - SUM(COALESCE(c.Budget,0)))*100.0/NULLIF(SUM(COALESCE(c.Budget,0)),0),2) END AS variance_pct FROM sap_prod.dbo.COP_WSL_BUDGET_UNI AS c LEFT JOIN proddb.dbo.project_master AS pm ON pm.[SAP company codes] = c.RBUKRS WHERE c.[Date] >= '{start_date}' AND c.[Date] <= '{end_date}' AND c.RBUKRS = '{rbukrs}' GROUP BY pm.[Project - Code], c.[Main Group], YEAR(c.[Date]), MONTH(c.[Date]), DATENAME(MONTH, c.[Date]), FORMAT(c.[Date], 'yyyy-MM') ORDER BY spv, main_group, year, MONTH(c.[Date]);",
    "params": ["start_date", "end_date", "rbukrs"],
    "keywords": [
      "monthly cost for spv",
      "spv monthly cost group wise",
      "spv month wise cost",
      "spv monthly operations cost",
      "spv monthly cop cost"
    ]
  },
  {
    "id": "cost_spv_groupwise_plan_vs_actual",
    "sql": "SELECT pm.[Project - Code] AS spv, c.[Main Group] AS main_group, SUM(COALESCE(c.Actual,0)) AS actual_cost, SUM(COALESCE(c.Budget,0)) AS planned_cost, SUM(COALESCE(c.Actual,0)) - SUM(COALESCE(c.Budget,0)) AS variance_amount, CASE WHEN SUM(COALESCE(c.Budget,0))=0 THEN NULL ELSE ROUND((SUM(COALESCE(c.Actual,0))-SUM(COALESCE(c.Budget,0)))*100.0/NULLIF(SUM(COALESCE(c.Budget,0)),0),2) END AS variance_pct FROM sap_prod.dbo.COP_WSL_BUDGET_UNI AS c LEFT JOIN proddb.dbo.project_master AS pm ON pm.[SAP company codes] = c.RBUKRS WHERE c.[Date] >= '{start_date}' AND c.[Date] <= '{end_date}' AND c.RBUKRS = '{rbukrs}' GROUP BY pm.[Project - Code], c.[Main Group] ORDER BY spv, main_group;",
    "params": ["start_date", "end_date", "rbukrs"],
    "keywords": [
      "particular spv nature wise budget vs actual",
      "spv nature wise budget vs actual",
      "spv main group budget vs actual",
      "spv cost by group"
    ]
  },
  {
    "id": "cost_spv_total_vs_budget_for_period",
    "sql": "SELECT pm.[Project - Code] AS spv, SUM(COALESCE(c.Actual,0)) AS actual_cost, SUM(COALESCE(c.Budget,0)) AS planned_cost, SUM(COALESCE(c.Actual,0))-SUM(COALESCE(c.Budget,0)) AS variance_amount, CASE WHEN SUM(COALESCE(c.Budget,0))=0 THEN NULL ELSE ROUND((SUM(COALESCE(c.Actual,0))-SUM(COALESCE(c.Budget,0)))*100.0/NULLIF(SUM(COALESCE(c.Budget,0)),0),2) END AS variance_pct FROM sap_prod.dbo.COP_WSL_BUDGET_UNI AS c LEFT JOIN proddb.dbo.project_master AS pm ON pm.[SAP company codes] = c.RBUKRS WHERE c.[Date] >= '{start_date}' AND c.[Date] <= '{end_date}' GROUP BY pm.[Project - Code] ORDER BY spv;",
    "params": ["start_date", "end_date"],
    "keywords": [
      "spv total budget vs actual",
      "spv wise total cost budget vs actual",
      "spv total cost for period",
      "spv wise cost for period"
    ]
  },
  {
    "id": "cost_spv_total_vs_budget_ytd",
    "sql": "WITH fy AS ( SELECT CASE WHEN MONTH(CAST('{end_date}' AS date)) < 4 THEN DATEFROMPARTS(YEAR(CAST('{end_date}' AS date)) - 1, 4, 1) ELSE DATEFROMPARTS(YEAR(CAST('{end_date}' AS date)), 4, 1) END AS fy_start ) SELECT pm.[Project - Code] AS spv, SUM(COALESCE(c.Actual,0)) AS actual_cost_ytd, SUM(COALESCE(c.Budget,0)) AS planned_cost_ytd, SUM(COALESCE(c.Actual,0)) - SUM(COALESCE(c.Budget,0)) AS variance_amount_ytd, CASE WHEN SUM(COALESCE(c.Budget,0))=0 THEN NULL ELSE ROUND((SUM(COALESCE(c.Actual,0)) - SUM(COALESCE(c.Budget,0)))*100.0/NULLIF(SUM(COALESCE(c.Budget,0)),0),2) END AS variance_pct_ytd FROM sap_prod.dbo.COP_WSL_BUDGET_UNI AS c CROSS APPLY fy WHERE c.[Date] >= fy.fy_start AND c.[Date] <= '{end_date}' GROUP BY pm.[Project - Code] ORDER BY spv;",
    "params": ["end_date"],
    "keywords": [
      "spv ytd budget vs actual",
      "spv year to date budget vs actual",
      "spv ytd cost",
      "spv wise ytd cost"
    ]
  },
  {
    "id": "top_5_spv_budget_utilization",
    "sql": "SELECT TOP (5) pm.[Project - Code] AS spv, SUM(COALESCE(c.Budget,0)) AS planned_cost, SUM(COALESCE(c.Actual,0)) AS actual_cost, CASE WHEN SUM(COALESCE(c.Budget,0))=0 THEN NULL ELSE ROUND((SUM(COALESCE(c.Actual,0))*100.0)/NULLIF(SUM(COALESCE(c.Budget,0)),0),2) END AS utilization_pct FROM sap_prod.dbo.COP_WSL_BUDGET_UNI AS c LEFT JOIN proddb.dbo.project_master AS pm ON pm.[SAP company codes] = c.RBUKRS WHERE c.[Date] >= '{start_date}' AND c.[Date] <= '{end_date}' GROUP BY pm.[Project - Code] ORDER BY utilization_pct DESC;",
    "params": ["start_date", "end_date"],
    "keywords": [
      "top 5 spv budget utilization",
      "highest budget utilization spv",
      "top budget utilization spv"
    ]
  },
  {
    "id": "top_5_spv_least_budget_utilization",
    "sql": "SELECT TOP (5) pm.[Project - Code] AS spv, SUM(COALESCE(c.Budget,0)) AS planned_cost, SUM(COALESCE(c.Actual,0)) AS actual_cost, CASE WHEN SUM(COALESCE(c.Budget,0))=0 THEN NULL ELSE ROUND((SUM(COALESCE(c.Actual,0))*100.0)/NULLIF(SUM(COALESCE(c.Budget,0)),0),2) END AS utilization_pct FROM sap_prod.dbo.COP_WSL_BUDGET_UNI AS c LEFT JOIN proddb.dbo.project_master AS pm ON pm.[SAP company codes] = c.RBUKRS WHERE c.[Date] >= '{start_date}' AND c.[Date] <= '{end_date}' GROUP BY pm.[Project - Code] ORDER BY utilization_pct ASC;",
    "params": ["start_date", "end_date"],
    "keywords": [
      "top least 5 spv budget utilization",
      "lowest budget utilization spv",
      "least budget utilization spv",
      "bottom 5 spv budget utilization"
    ]
  },
  {
    "id": "cost_groupwise_plan_vs_actual",
    "sql": "SELECT pm.[Project - Code] AS spv, c.[Main Group] AS main_group, SUM(COALESCE(c.Actual,0)) AS actual_cost, SUM(COALESCE(c.Budget,0)) AS planned_cost, SUM(COALESCE(c.Actual,0)) - SUM(COALESCE(c.Budget,0)) AS variance_amount, CASE WHEN SUM(COALESCE(c.Budget,0))=0 THEN NULL ELSE ROUND((SUM(COALESCE(c.Actual,0)) - SUM(COALESCE(c.Budget,0)))*100.0/NULLIF(SUM(COALESCE(c.Budget,0)),0),2) END AS variance_pct FROM sap_prod.dbo.COP_WSL_BUDGET_UNI AS c LEFT JOIN proddb.dbo.project_master AS pm ON pm.[SAP company codes] = c.RBUKRS WHERE c.[Date] >= '{start_date}' AND c.[Date] <= '{end_date}' GROUP BY pm.[Project - Code], c.[Main Group] ORDER BY spv, main_group;",
    "params": ["start_date", "end_date"],

  {
    "id": "cos_amount_received_vs_paid_vendor",
    "sql": "SELECT [SPV Name] AS spv, SUM(COALESCE(TRY_CONVERT(DECIMAL(18,2),[Amount received from Authority]),0)) AS amount_received_from_authority, SUM(COALESCE(TRY_CONVERT(DECIMAL(18,2),[Amount Paid to vendor]),0)) AS amount_paid_to_vendor FROM sap_prod.dbo.[COS Data] GROUP BY [SPV Name] ORDER BY spv;",
    "params": [],
    "keywords": [
      "amount received vs amount paid to vendor",
      "received vs paid to vendor",
      "invoice paid by authority vs vendor payment"
    ]
  },
  {
    "id": "cos_amount_pending_from_authority",
    "sql": "SELECT [SPV Name] AS spv, SUM(COALESCE(TRY_CONVERT(DECIMAL(18,2),[Invoice Raised to Authority]),0)) AS invoice_raised_to_authority, SUM(COALESCE(TRY_CONVERT(DECIMAL(18,2),[Amount received from Authority]),0)) AS amount_received_from_authority, SUM(COALESCE(TRY_CONVERT(DECIMAL(18,2),[Amount receivable from Authority]),0)) AS pending_from_authority FROM sap_prod.dbo.[COS Data] GROUP BY [SPV Name] ORDER BY spv;",
    "params": [],
    "keywords": [
      "amount pending from authority",
      "pending from authority",
      "invoice raised vs paid by authority"
    ]
  },
  {
    "id": "cos_details_po_issued",
    "sql": "SELECT [SPV Name] AS spv, SUM(COALESCE(TRY_CONVERT(DECIMAL(18,2),[Approved COS Value]),0)) AS approved_cos_value, SUM(COALESCE(TRY_CONVERT(DECIMAL(18,2),[PO Value]),0)) AS po_value FROM sap_prod.dbo.[COS Data] GROUP BY [SPV Name] ORDER BY spv;",
    "params": [],
    "keywords": [
      "details of po issued",
      "po issued details",
      "cos approved and po issued"
    ]
  },
  {
    "id": "cos_details_pending_po",
    "sql": "SELECT [SPV Name] AS spv, SUM(COALESCE(TRY_CONVERT(DECIMAL(18,2),[Approved COS Value]),0)) AS approved_cos_value, SUM(COALESCE(TRY_CONVERT(DECIMAL(18,2),[PO Value]),0)) AS po_value, SUM(COALESCE(TRY_CONVERT(DECIMAL(18,2),[PO Yet to be issued]),0)) AS pending_pos FROM sap_prod.dbo.[COS Data] GROUP BY [SPV Name] ORDER BY spv;",
    "params": [],
    "keywords": [
      "details of pending po",
      "pending po details",
      "pending pos"
    ]
  },
  {
    "id": "cos_details_equipment",
    "sql": "SELECT [SPV Name] AS spv, SUM(COALESCE(TRY_CONVERT(DECIMAL(18,2),[Approved COS Value]),0)) AS cos_order, SUM(COALESCE(TRY_CONVERT(DECIMAL(18,2),[Invoice Raised to Authority]),0)) AS invoice_raised, SUM(COALESCE(TRY_CONVERT(DECIMAL(18,2),[Amount received from Authority]),0)) AS amount_received, SUM(COALESCE(TRY_CONVERT(DECIMAL(18,2),[PO Value]),0)) AS po_value, SUM(COALESCE(TRY_CONVERT(DECIMAL(18,2),[Amount Paid to vendor]),0)) AS amount_paid_to_vendor FROM sap_prod.dbo.[COS Data] GROUP BY [SPV Name] ORDER BY spv;",
    "params": [],
    "keywords": [
      "details of equipment cos",
      "equipment cos details",
      "cos order invoice amount received po issued amount paid to vendor"
    ]
  },
  {
    "id": "cos_summary_spv_wise",
    "sql": "SELECT [SPV Name] AS spv, [Department] AS department, SUM(COALESCE(TRY_CONVERT(DECIMAL(18,2),[Approved COS Value]),0)) AS cos_order, SUM(COALESCE(TRY_CONVERT(DECIMAL(18,2),[Invoice Raised to Authority]),0)) AS invoice_raised, SUM(COALESCE(TRY_CONVERT(DECIMAL(18,2),[Amount received from Authority]),0)) AS amount_received, SUM(COALESCE(TRY_CONVERT(DECIMAL(18,2),[PO Value]),0)) AS po_issued, SUM(COALESCE(TRY_CONVERT(DECIMAL(18,2),[Amount Paid to vendor]),0)) AS amount_paid_to_vendor FROM sap_prod.dbo.[COS Data] GROUP BY [SPV Name], [Department] ORDER BY spv, department;",
    "params": [],
    "keywords": [
      "summary of spv wise cos",
      "spv wise cos summary",
      "spv department cos"
    ]
  },
  {
    "id": "cos_summary_department_wise",
    "sql": "SELECT [Department] AS department, SUM(COALESCE(TRY_CONVERT(DECIMAL(18,2),[Approved COS Value]),0)) AS cos_order, SUM(COALESCE(TRY_CONVERT(DECIMAL(18,2),[Invoice Raised to Authority]),0)) AS invoice_raised, SUM(COALESCE(TRY_CONVERT(DECIMAL(18,2),[Amount received from Authority]),0)) AS amount_received, SUM(COALESCE(TRY_CONVERT(DECIMAL(18,2),[PO Value]),0)) AS po_issued, SUM(COALESCE(TRY_CONVERT(DECIMAL(18,2),[Amount Paid to vendor]),0)) AS amount_paid_to_vendor FROM sap_prod.dbo.[COS Data] GROUP BY [Department] ORDER BY department;",
    "params": [],
    "keywords": [
      "summary of department wise cos",
      "department wise cos summary",
      "department cos"
    ]
  }
    "keywords": [
      "groupwise cost",
      "cost of operations",
      "cop costs",
      "operations cost",
      "o&m cost",
      "o and m cost",
      "operations and maintenance cost",
      "budget vs actual cost",
      "budget v/s actual cost",
      "planned vs actual cost",
      "planned v/s actual cost",
      "civil maintenance cost",
      "electrical maintenance cost",
      "mechanical maintenance cost",
      "cost comparison"
    ]
  },
  {
    "id": "cost_groupwise_plan_vs_actual_by_company",
    "sql": "SELECT pm.[Project - Code] AS spv, c.[Main Group] AS main_group, SUM(COALESCE(c.Actual,0)) AS actual_cost, SUM(COALESCE(c.Budget,0)) AS planned_cost, SUM(COALESCE(c.Actual,0)) - SUM(COALESCE(c.Budget,0)) AS variance_amount, CASE WHEN SUM(COALESCE(c.Budget,0))=0 THEN NULL ELSE ROUND((SUM(COALESCE(c.Actual,0)) - SUM(COALESCE(c.Budget,0)))*100.0/NULLIF(SUM(COALESCE(c.Budget,0)),0),2) END AS variance_pct FROM sap_prod.dbo.COP_WSL_BUDGET_UNI AS c LEFT JOIN proddb.dbo.project_master AS pm ON pm.[SAP company codes] = c.RBUKRS WHERE c.[Date] >= '{start_date}' AND c.[Date] <= '{end_date}' AND c.RBUKRS = '{rbukrs}' GROUP BY pm.[Project - Code], c.[Main Group] ORDER BY spv, main_group;",
    "params": ["start_date", "end_date", "rbukrs"],
    "keywords": [
      "groupwise cost by company",
      "company code cost",
      "rbukrs cost",
      "budget vs actual cost for",
      "budget v/s actual cost for",
      "planned vs actual cost for",
      "planned v/s actual cost for",
      "o&m cost for",
      "o and m cost for"
    ]
  },
  {
    "id": "top_non_performing_spvs",
    "sql": "SELECT TOP ({limit}) project, SUM(CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0))-COALESCE(double_penalty,0) AS DECIMAL(18,2))) AS revenue, SUM(CAST(budget AS DECIMAL(18,2))) AS budget, ROUND(((SUM(CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0))-COALESCE(double_penalty,0) AS DECIMAL(18,2)))-SUM(CAST(budget AS DECIMAL(18,2))))/NULLIF(SUM(CAST(budget AS DECIMAL(18,2))),0.0))*100.0,2) AS performance_pct FROM proddb.dbo.ods_tmsdata_revenue WHERE [date]>='{start_datetime}' AND [date]<='{end_datetime}' GROUP BY project ORDER BY performance_pct ASC;",
    "params": ["limit", "start_datetime", "end_datetime"],
    "keywords": [
      "top non performing spvs",
      "non performing spvs",
      "non-performing spvs",
      "non performing spv",
      "worst performing spvs",
      "lowest performing spvs",
      "top 5 non performing",
      "top non performing",
      "worst performing projects",
      "non performing assets",
      "top 5 non performing assets"
    ]
  },
  {
    "id": "yearly_revenue_plan",
    "sql": "SELECT project, plaza, SUM(CAST(budget AS DECIMAL(18,2))) AS yearly_plan FROM proddb.dbo.ods_tmsdata_revenue WHERE [date]>='{start_datetime}' AND [date]<='{end_datetime}' GROUP BY project, plaza ORDER BY yearly_plan DESC;",
    "params": ["start_datetime", "end_datetime"],
    "keywords": [
      "yearly plan of revenue",
      "yearly revenue plan",
      "annual revenue plan",
      "plan of revenue collection"
    ]
  },
  {
    "id": "top_high_exemption_spvs",
    "sql": "SELECT TOP ({limit}) CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END AS project_name, SUM(CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END) AS exempt_traffic, SUM(COALESCE(traffic_count,0)) AS total_traffic, ROUND((SUM(CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END)*100.0)/NULLIF(SUM(COALESCE(traffic_count,0))*1.0,0),2) AS exemption_pct FROM proddb.dbo.daily_transaction_final WHERE transaction_date_time>='{start_datetime}' AND transaction_date_time<='{end_datetime}' GROUP BY CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END HAVING SUM(COALESCE(traffic_count,0))>0 ORDER BY exemption_pct DESC;",
    "params": ["limit", "start_datetime", "end_datetime"],
    "keywords": [
      "top higher exemption spvs",
      "higher exemption spvs",
      "highest exemption spvs",
      "top exemption spvs",
      "highest exemption"
    ]
  },
  {
    "id": "top_low_exemption_spvs",
    "sql": "SELECT TOP ({limit}) CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END AS project_name, SUM(CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END) AS exempt_traffic, SUM(COALESCE(traffic_count,0)) AS total_traffic, ROUND((SUM(CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END)*100.0)/NULLIF(SUM(COALESCE(traffic_count,0))*1.0,0),2) AS exemption_pct FROM proddb.dbo.daily_transaction_final WHERE transaction_date_time>='{start_datetime}' AND transaction_date_time<='{end_datetime}' GROUP BY CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END HAVING SUM(COALESCE(traffic_count,0))>0 ORDER BY exemption_pct ASC;",
    "params": ["limit", "start_datetime", "end_datetime"],
    "keywords": [
      "top lower exemption spvs",
      "lower exemption spvs",
      "lowest exemption spvs",
      "least exemption spvs",
      "lowest exemption"
    ]
  },
  {
    "id": "highest_exemption_month_per_spv",
    "sql": "WITH monthly AS ( SELECT CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END AS project_name, YEAR(transaction_date_time) AS year, DATENAME(MONTH, transaction_date_time) AS month_name, MONTH(transaction_date_time) AS month_num, SUM(CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END) AS exempt_traffic, SUM(COALESCE(traffic_count,0)) AS total_traffic FROM proddb.dbo.daily_transaction_final WHERE transaction_date_time>='{start_datetime}' AND transaction_date_time<='{end_datetime}' GROUP BY CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END, YEAR(transaction_date_time), MONTH(transaction_date_time), DATENAME(MONTH, transaction_date_time) ), calc AS ( SELECT project_name, year, month_name, month_num, CASE WHEN total_traffic=0 THEN NULL ELSE ROUND((exempt_traffic*100.0)/NULLIF(total_traffic,0),2) END AS exemption_pct FROM monthly ) SELECT project_name, year, month_name, exemption_pct FROM ( SELECT c.*, ROW_NUMBER() OVER (PARTITION BY project_name ORDER BY exemption_pct DESC) AS rn FROM calc c ) x WHERE rn=1 ORDER BY exemption_pct DESC, project_name;",
    "params": ["start_datetime", "end_datetime"],
    "keywords": [
      "which month highest exemption",
      "highest exemption month",
      "month with highest exemption",
      "which month has highest exemption",
      "which month/year highest exemption"
    ]
  },
  {
    "id": "highest_exemption_year_per_spv",
    "sql": "WITH yearly AS ( SELECT CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END AS project_name, YEAR(transaction_date_time) AS year, SUM(CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END) AS exempt_traffic, SUM(COALESCE(traffic_count,0)) AS total_traffic FROM proddb.dbo.daily_transaction_final WHERE transaction_date_time>='{start_datetime}' AND transaction_date_time<='{end_datetime}' GROUP BY CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END, YEAR(transaction_date_time) ), calc AS ( SELECT project_name, year, CASE WHEN total_traffic=0 THEN NULL ELSE ROUND((exempt_traffic*100.0)/NULLIF(total_traffic,0),2) END AS exemption_pct FROM yearly ) SELECT project_name, year, exemption_pct FROM ( SELECT c.*, ROW_NUMBER() OVER (PARTITION BY project_name ORDER BY exemption_pct DESC) AS rn FROM calc c ) x WHERE rn=1 ORDER BY exemption_pct DESC, project_name;",
    "params": ["start_datetime", "end_datetime"],
    "keywords": [
      "which year highest exemption",
      "highest exemption year",
      "year with highest exemption",
      "which month/year highest exemption"
    ]
  },
  {
    "id": "exemption_increasing_trend_spvs",
    "sql": "SELECT * FROM ( SELECT p.spv AS project_name, ROUND(MAX(CASE WHEN p.month_num=1 THEN p.exemption_pct END),2) AS exemption_pct_jan, ROUND(MAX(CASE WHEN p.month_num=2 THEN p.exemption_pct END),2) AS exemption_pct_feb, ROUND(MAX(CASE WHEN p.month_num=3 THEN p.exemption_pct END),2) AS exemption_pct_mar, ROUND(MAX(CASE WHEN p.month_num=4 THEN p.exemption_pct END),2) AS exemption_pct_apr, ROUND(MAX(CASE WHEN p.month_num=5 THEN p.exemption_pct END),2) AS exemption_pct_may, ROUND(MAX(CASE WHEN p.month_num=6 THEN p.exemption_pct END),2) AS exemption_pct_jun, ROUND(MAX(CASE WHEN p.month_num=7 THEN p.exemption_pct END),2) AS exemption_pct_jul, ROUND(MAX(CASE WHEN p.month_num=8 THEN p.exemption_pct END),2) AS exemption_pct_aug, ROUND(MAX(CASE WHEN p.month_num=9 THEN p.exemption_pct END),2) AS exemption_pct_sep, ROUND(MAX(CASE WHEN p.month_num=10 THEN p.exemption_pct END),2) AS exemption_pct_oct, ROUND(MAX(CASE WHEN p.month_num=11 THEN p.exemption_pct END),2) AS exemption_pct_nov, ROUND(MAX(CASE WHEN p.month_num=12 THEN p.exemption_pct END),2) AS exemption_pct_dec, ROUND(MAX(CASE WHEN p.month_num = fm.first_month THEN p.exemption_pct END),2) AS first_pct, ROUND(MAX(CASE WHEN p.month_num = fm.last_month THEN p.exemption_pct END),2) AS last_pct FROM ( SELECT CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END AS spv, MONTH(transaction_date_time) AS month_num, CASE WHEN SUM(COALESCE(traffic_count,0))=0 THEN NULL ELSE ROUND(SUM(CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END)*100.0/NULLIF(SUM(COALESCE(traffic_count,0)),0),2) END AS exemption_pct FROM proddb.dbo.daily_transaction_final WHERE transaction_date_time>='{start_datetime}' AND transaction_date_time<='{end_datetime}' GROUP BY CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END, MONTH(transaction_date_time) ) AS p INNER JOIN ( SELECT CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END AS spv, MIN(MONTH(transaction_date_time)) AS first_month, MAX(MONTH(transaction_date_time)) AS last_month FROM proddb.dbo.daily_transaction_final WHERE transaction_date_time>='{start_datetime}' AND transaction_date_time<='{end_datetime}' GROUP BY CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END ) AS fm ON fm.spv = p.spv GROUP BY p.spv, fm.first_month, fm.last_month ) AS q WHERE q.last_pct IS NOT NULL AND q.first_pct IS NOT NULL AND q.last_pct > q.first_pct ORDER BY (last_pct - first_pct) DESC, project_name;",
    "params": ["start_datetime", "end_datetime"],
    "keywords": [
      "increasing trend exemption",
      "which spv have increasing trend for exemption",
      "spv with rising exemption",
      "increasing exemption trend"
    ]
  },
  {
    "id": "overall_highest_exemption_month",
    "sql": "WITH monthly AS ( SELECT CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END AS project_name, YEAR(transaction_date_time) AS year, DATENAME(MONTH, transaction_date_time) AS month_name, MONTH(transaction_date_time) AS month_num, SUM(CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END) AS exempt_traffic, SUM(COALESCE(traffic_count,0)) AS total_traffic FROM proddb.dbo.daily_transaction_final WHERE transaction_date_time>='{start_datetime}' AND transaction_date_time<='{end_datetime}' GROUP BY CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END, YEAR(transaction_date_time), MONTH(transaction_date_time), DATENAME(MONTH, transaction_date_time) ), calc AS ( SELECT project_name, year, month_name, month_num, CASE WHEN total_traffic=0 THEN NULL ELSE ROUND((exempt_traffic*100.0)/NULLIF(total_traffic,0),2) END AS exemption_pct FROM monthly ) SELECT TOP (1) project_name, year, month_name, exemption_pct FROM calc ORDER BY exemption_pct DESC, project_name, year, month_num;",
    "params": ["start_datetime", "end_datetime"],
    "keywords": [
      "overall highest exemption month",
      "which month has the highest exemption overall",
      "month with highest exemption overall"
    ]
  },
  {
    "id": "overall_highest_exemption_year",
    "sql": "WITH yearly AS ( SELECT CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END AS project_name, YEAR(transaction_date_time) AS year, SUM(CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END) AS exempt_traffic, SUM(COALESCE(traffic_count,0)) AS total_traffic FROM proddb.dbo.daily_transaction_final WHERE transaction_date_time>='{start_datetime}' AND transaction_date_time<='{end_datetime}' GROUP BY CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END, YEAR(transaction_date_time) ), calc AS ( SELECT project_name, year, CASE WHEN total_traffic=0 THEN NULL ELSE ROUND((exempt_traffic*100.0)/NULLIF(total_traffic,0),2) END AS exemption_pct FROM yearly ) SELECT TOP (1) project_name, year, exemption_pct FROM calc ORDER BY exemption_pct DESC, project_name, year;",
    "params": ["start_datetime", "end_datetime"],
    "keywords": [
      "overall highest exemption year",
      "which year has the highest exemption overall",
      "year with highest exemption overall"
    ]
  },
  {
    "id": "exemption_yoy_comparison",
    "sql": "SELECT project_name, ROUND(COALESCE(CAST(curr_total AS DECIMAL(18,2)),0),0) AS total_traffic_current_year, ROUND(COALESCE(CAST(curr_exempt AS DECIMAL(18,2)),0),0) AS exemption_traffic_current_year, ROUND(COALESCE(CAST(prev_total AS DECIMAL(18,2)),0),0) AS total_traffic_previous_year, ROUND(COALESCE(CAST(prev_exempt AS DECIMAL(18,2)),0),0) AS exemption_traffic_previous_year, COALESCE(ROUND(((curr_exempt*100.0)/NULLIF(curr_total,0))-((prev_exempt*100.0)/NULLIF(prev_total,0)),2),0) AS yoy_change_pct FROM (SELECT CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END AS project_name, SUM(CASE WHEN transaction_date_time>='{start_datetime}' AND transaction_date_time<='{end_datetime}' THEN COALESCE(traffic_count,0) ELSE 0 END) AS curr_total, SUM(CASE WHEN transaction_date_time>='{start_datetime}' AND transaction_date_time<='{end_datetime}' AND final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END) AS curr_exempt, SUM(CASE WHEN transaction_date_time>='{previous_start_datetime}' AND transaction_date_time<='{previous_end_datetime}' THEN COALESCE(traffic_count,0) ELSE 0 END) AS prev_total, SUM(CASE WHEN transaction_date_time>='{previous_start_datetime}' AND transaction_date_time<='{previous_end_datetime}' AND final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END) AS prev_exempt FROM proddb.dbo.daily_transaction_final WHERE transaction_date_time>='{previous_start_datetime}' AND transaction_date_time<='{end_datetime}' GROUP BY CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END) AS aggregates ORDER BY yoy_change_pct DESC;",
    "params": [
      "start_datetime",
      "end_datetime",
      "previous_start_datetime",
      "previous_end_datetime"
    ],
    "keywords": [
      "comparison of exemption yoy",
      "exemption yoy",
      "exemption year over year",
      "yoy exemption comparison"
    ]
  },
  {
    "id": "traffic_yoy_variance",
    "sql": "SELECT project_name, ROUND(COALESCE(CAST(curr_total AS DECIMAL(18,2)),0),0) AS total_traffic_current_year, ROUND(COALESCE(CAST(prev_total AS DECIMAL(18,2)),0),0) AS total_traffic_previous_year, COALESCE(ROUND(((curr_total-prev_total)*100.0)/NULLIF(prev_total,0),2),0) AS yoy_change_pct FROM (SELECT CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END AS project_name, SUM(CASE WHEN transaction_date_time>='{start_datetime}' AND transaction_date_time<='{end_datetime}' THEN COALESCE(traffic_count,0) ELSE 0 END) AS curr_total, SUM(CASE WHEN transaction_date_time>='{previous_start_datetime}' AND transaction_date_time<='{previous_end_datetime}' THEN COALESCE(traffic_count,0) ELSE 0 END) AS prev_total FROM proddb.dbo.daily_transaction_final WHERE transaction_date_time>='{previous_start_datetime}' AND transaction_date_time<='{end_datetime}' GROUP BY CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END) AS aggregates ORDER BY yoy_change_pct DESC;",
    "params": [
      "start_datetime",
      "end_datetime",
      "previous_start_datetime",
      "previous_end_datetime"
    ],
    "keywords": [
      "traffic growth yoy",
      "traffic yoy variance",
      "traffic year over year",
      "traffic yoy change"
    ]
  },
  {
    "id": "revenue_plan_vs_actual",
    "sql": "SELECT project, SUM(COALESCE(planned_value,0)) AS planned_revenue, SUM(actual_value) AS actual_revenue, SUM(actual_value)-SUM(COALESCE(planned_value,0)) AS variance_amount, CASE WHEN SUM(COALESCE(planned_value,0))=0 THEN NULL ELSE ROUND((SUM(actual_value)-SUM(COALESCE(planned_value,0)))*100.0/NULLIF(SUM(COALESCE(planned_value,0)),0),2) END AS variance_pct FROM (SELECT project, TRY_CONVERT(DECIMAL(18,2),budget) AS planned_value, COALESCE(TRY_CONVERT(DECIMAL(18,2),cash),0)+COALESCE(TRY_CONVERT(DECIMAL(18,2),fastag),0)+COALESCE(TRY_CONVERT(DECIMAL(18,2),others),0)+COALESCE(TRY_CONVERT(DECIMAL(18,2),overload),0)+COALESCE(TRY_CONVERT(DECIMAL(18,2),pass_amount),0)-COALESCE(TRY_CONVERT(DECIMAL(18,2),double_penalty),0) AS actual_value FROM proddb.dbo.ods_tmsdata_revenue WHERE [date]>='{start_datetime}' AND [date]<='{end_datetime}') AS source_data GROUP BY project ORDER BY variance_pct DESC;",
    "params": ["start_datetime", "end_datetime"],
    "keywords": [
      "plan vs actual revenue",
      "planned vs actual revenue",
      "revenue variance vs plan",
      "planned and actual revenue",
      "planned vs actual revenue collection",
      "planned v/s actual revenue",
      "planned vs actual of revenue collection",
      "planned v/s actual of revenue collection",
      "planned vs actual of revenue",
      "planned v/s actual of revenue",
      "budget vs actual revenue",
      "budget v/s actual revenue"
    ]
  },
  {
    "id": "spv_wise_monthly_revenue",
    "sql": "SELECT project,\n      SUM(CASE WHEN MONTH([date]) = 1  THEN CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0)-COALESCE(double_penalty,0)) AS DECIMAL(18,2)) ELSE 0 END) AS revenue_jan,\n      SUM(CASE WHEN MONTH([date]) = 2  THEN CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0)-COALESCE(double_penalty,0)) AS DECIMAL(18,2)) ELSE 0 END) AS revenue_feb,\n      SUM(CASE WHEN MONTH([date]) = 3  THEN CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0)-COALESCE(double_penalty,0)) AS DECIMAL(18,2)) ELSE 0 END) AS revenue_mar,\n      SUM(CASE WHEN MONTH([date]) = 4  THEN CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0)-COALESCE(double_penalty,0)) AS DECIMAL(18,2)) ELSE 0 END) AS revenue_apr,\n      SUM(CASE WHEN MONTH([date]) = 5  THEN CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0)-COALESCE(double_penalty,0)) AS DECIMAL(18,2)) ELSE 0 END) AS revenue_may,\n      SUM(CASE WHEN MONTH([date]) = 6  THEN CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0)-COALESCE(double_penalty,0)) AS DECIMAL(18,2)) ELSE 0 END) AS revenue_jun,\n      SUM(CASE WHEN MONTH([date]) = 7  THEN CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0)-COALESCE(double_penalty,0)) AS DECIMAL(18,2)) ELSE 0 END) AS revenue_jul,\n      SUM(CASE WHEN MONTH([date]) = 8  THEN CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0)-COALESCE(double_penalty,0)) AS DECIMAL(18,2)) ELSE 0 END) AS revenue_aug,\n      SUM(CASE WHEN MONTH([date]) = 9  THEN CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0)-COALESCE(double_penalty,0)) AS DECIMAL(18,2)) ELSE 0 END) AS revenue_sep,\n      SUM(CASE WHEN MONTH([date]) = 10 THEN CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0)-COALESCE(double_penalty,0)) AS DECIMAL(18,2)) ELSE 0 END) AS revenue_oct,\n      SUM(CASE WHEN MONTH([date]) = 11 THEN CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0)-COALESCE(double_penalty,0)) AS DECIMAL(18,2)) ELSE 0 END) AS revenue_nov,\n      SUM(CASE WHEN MONTH([date]) = 12 THEN CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0)-COALESCE(double_penalty,0)) AS DECIMAL(18,2)) ELSE 0 END) AS revenue_dec\n    FROM proddb.dbo.ods_tmsdata_revenue\n    WHERE [date]>='{start_datetime}' AND [date]<='{end_datetime}'\n    GROUP BY project\n    ORDER BY project;",
    "params": ["start_datetime", "end_datetime"],
    "keywords": [
      "spv wise monthly revenue",
      "monthly revenue by spv",
      "month wise revenue spv",
      "spv monthly revenue",
      "project wise monthly revenue"
    ]
  },
  {
    "id": "spv_wise_monthly_traffic",
    "sql": "SELECT project,\n      SUM(CASE WHEN MONTH([date]) = 1  THEN COALESCE(traffic_count,0) ELSE 0 END) AS traffic_jan,\n      SUM(CASE WHEN MONTH([date]) = 2  THEN COALESCE(traffic_count,0) ELSE 0 END) AS traffic_feb,\n      SUM(CASE WHEN MONTH([date]) = 3  THEN COALESCE(traffic_count,0) ELSE 0 END) AS traffic_mar,\n      SUM(CASE WHEN MONTH([date]) = 4  THEN COALESCE(traffic_count,0) ELSE 0 END) AS traffic_apr,\n      SUM(CASE WHEN MONTH([date]) = 5  THEN COALESCE(traffic_count,0) ELSE 0 END) AS traffic_may,\n      SUM(CASE WHEN MONTH([date]) = 6  THEN COALESCE(traffic_count,0) ELSE 0 END) AS traffic_jun,\n      SUM(CASE WHEN MONTH([date]) = 7  THEN COALESCE(traffic_count,0) ELSE 0 END) AS traffic_jul,\n      SUM(CASE WHEN MONTH([date]) = 8  THEN COALESCE(traffic_count,0) ELSE 0 END) AS traffic_aug,\n      SUM(CASE WHEN MONTH([date]) = 9  THEN COALESCE(traffic_count,0) ELSE 0 END) AS traffic_sep,\n      SUM(CASE WHEN MONTH([date]) = 10 THEN COALESCE(traffic_count,0) ELSE 0 END) AS traffic_oct,\n      SUM(CASE WHEN MONTH([date]) = 11 THEN COALESCE(traffic_count,0) ELSE 0 END) AS traffic_nov,\n      SUM(CASE WHEN MONTH([date]) = 12 THEN COALESCE(traffic_count,0) ELSE 0 END) AS traffic_dec\n    FROM proddb.dbo.ods_tmsdata_revenue\n    WHERE [date]>='{start_datetime}' AND [date]<='{end_datetime}'\n    GROUP BY project\n    ORDER BY project;",
    "params": ["start_datetime", "end_datetime"],
    "keywords": [
      "spv wise monthly traffic",
      "monthly traffic by spv",
      "month wise traffic spv",
      "spv monthly traffic",
      "project wise monthly traffic",
      "spv wise monthly traffic count"
    ]
  },
  {
    "id": "sbu_wise_traffic",
    "sql": "SELECT CASE\n        WHEN project IN ('BPPTL','CSJTPL','BRTPL','DPTL','SUTPL','IHPL') THEN 'SBU 1'\n        WHEN project IN ('DHTPL','KTTRL','KWTPL','WATL','BHTPL','HYTPL','SEL') THEN 'SBU 2'\n        ELSE 'Other' END AS sbu,\n      SUM(COALESCE(traffic_count,0)) AS total_traffic\n    FROM proddb.dbo.ods_tmsdata_revenue\n    WHERE [date]>='{start_datetime}' AND [date]<='{end_datetime}'\n      AND project IN ('BPPTL','CSJTPL','BRTPL','DPTL','SUTPL','IHPL','DHTPL','KTTRL','KWTPL','WATL','BHTPL','HYTPL','SEL')\n    GROUP BY CASE\n        WHEN project IN ('BPPTL','CSJTPL','BRTPL','DPTL','SUTPL','IHPL') THEN 'SBU 1'\n        WHEN project IN ('DHTPL','KTTRL','KWTPL','WATL','BHTPL','HYTPL','SEL') THEN 'SBU 2'\n        ELSE 'Other' END\n    ORDER BY sbu;",
    "params": ["start_datetime", "end_datetime"],
    "keywords": [
      "sbu wise traffic",
      "sbu-wise traffic",
      "traffic by sbu",
      "business unit wise traffic",
      "sbu traffic",
      "sbu wise traffic count",
      "traffic per sbu"
    ]
  },
  {
    "id": "sbu_wise_revenue",
    "sql": "SELECT CASE\n        WHEN project IN ('BPPTL','CSJTPL','BRTPL','DPTL','SUTPL','IHPL') THEN 'SBU 1'\n        WHEN project IN ('DHTPL','KTTRL','KWTPL','WATL','BHTPL','HYTPL','SEL') THEN 'SBU 2'\n        ELSE 'Other' END AS sbu,\n      SUM(CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0)-COALESCE(double_penalty,0)) AS DECIMAL(18,2))) AS revenue\n    FROM proddb.dbo.ods_tmsdata_revenue\n    WHERE [date]>='{start_datetime}' AND [date]<='{end_datetime}'\n      AND project IN ('BPPTL','CSJTPL','BRTPL','DPTL','SUTPL','IHPL','DHTPL','KTTRL','KWTPL','WATL','BHTPL','HYTPL','SEL')\n    GROUP BY CASE\n        WHEN project IN ('BPPTL','CSJTPL','BRTPL','DPTL','SUTPL','IHPL') THEN 'SBU 1'\n        WHEN project IN ('DHTPL','KTTRL','KWTPL','WATL','BHTPL','HYTPL','SEL') THEN 'SBU 2'\n        ELSE 'Other' END\n    ORDER BY sbu;",
    "params": ["start_datetime", "end_datetime"],
    "keywords": [
      "sbu wise revenue",
      "sbu-wise revenue",
      "revenue by sbu",
      "business unit wise revenue",
      "sbu revenue",
      "revenue per sbu"
    ]
  },
  {
    "id": "sbu_wise_monthly_revenue",
    "sql": "SELECT CASE\n        WHEN project IN ('BPPTL','CSJTPL','BRTPL','DPTL','SUTPL','IHPL') THEN 'SBU 1'\n        WHEN project IN ('DHTPL','KTTRL','KWTPL','WATL','BHTPL','HYTPL','SEL') THEN 'SBU 2'\n        ELSE 'Other' END AS sbu,\n      SUM(CASE WHEN MONTH([date]) = 1  THEN CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0)-COALESCE(double_penalty,0)) AS DECIMAL(18,2)) ELSE 0 END) AS revenue_jan,\n      SUM(CASE WHEN MONTH([date]) = 2  THEN CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0)-COALESCE(double_penalty,0)) AS DECIMAL(18,2)) ELSE 0 END) AS revenue_feb,\n      SUM(CASE WHEN MONTH([date]) = 3  THEN CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0)-COALESCE(double_penalty,0)) AS DECIMAL(18,2)) ELSE 0 END) AS revenue_mar,\n      SUM(CASE WHEN MONTH([date]) = 4  THEN CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0)-COALESCE(double_penalty,0)) AS DECIMAL(18,2)) ELSE 0 END) AS revenue_apr,\n      SUM(CASE WHEN MONTH([date]) = 5  THEN CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0)-COALESCE(double_penalty,0)) AS DECIMAL(18,2)) ELSE 0 END) AS revenue_may,\n      SUM(CASE WHEN MONTH([date]) = 6  THEN CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0)-COALESCE(double_penalty,0)) AS DECIMAL(18,2)) ELSE 0 END) AS revenue_jun,\n      SUM(CASE WHEN MONTH([date]) = 7  THEN CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0)-COALESCE(double_penalty,0)) AS DECIMAL(18,2)) ELSE 0 END) AS revenue_jul,\n      SUM(CASE WHEN MONTH([date]) = 8  THEN CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0)-COALESCE(double_penalty,0)) AS DECIMAL(18,2)) ELSE 0 END) AS revenue_aug,\n      SUM(CASE WHEN MONTH([date]) = 9  THEN CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0)-COALESCE(double_penalty,0)) AS DECIMAL(18,2)) ELSE 0 END) AS revenue_sep,\n      SUM(CASE WHEN MONTH([date]) = 10 THEN CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0)-COALESCE(double_penalty,0)) AS DECIMAL(18,2)) ELSE 0 END) AS revenue_oct,\n      SUM(CASE WHEN MONTH([date]) = 11 THEN CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0)-COALESCE(double_penalty,0)) AS DECIMAL(18,2)) ELSE 0 END) AS revenue_nov,\n      SUM(CASE WHEN MONTH([date]) = 12 THEN CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0)-COALESCE(double_penalty,0)) AS DECIMAL(18,2)) ELSE 0 END) AS revenue_dec\n    FROM proddb.dbo.ods_tmsdata_revenue\n    WHERE [date]>='{start_datetime}' AND [date]<='{end_datetime}'\n      AND project IN ('BPPTL','CSJTPL','BRTPL','DPTL','SUTPL','IHPL','DHTPL','KTTRL','KWTPL','WATL','BHTPL','HYTPL','SEL')\n    GROUP BY CASE\n        WHEN project IN ('BPPTL','CSJTPL','BRTPL','DPTL','SUTPL','IHPL') THEN 'SBU 1'\n        WHEN project IN ('DHTPL','KTTRL','KWTPL','WATL','BHTPL','HYTPL','SEL') THEN 'SBU 2'\n        ELSE 'Other' END\n    ORDER BY sbu;",
    "params": ["start_datetime", "end_datetime"],
    "keywords": [
      "sbu wise monthly revenue",
      "monthly revenue by sbu",
      "month wise revenue sbu",
      "sbu monthly revenue",
      "business unit monthly revenue"
    ]
  },
  {
    "id": "sbu_wise_monthly_traffic",
    "sql": "SELECT CASE\n        WHEN project IN ('BPPTL','CSJTPL','BRTPL','DPTL','SUTPL','IHPL') THEN 'SBU 1'\n        WHEN project IN ('DHTPL','KTTRL','KWTPL','WATL','BHTPL','HYTPL','SEL') THEN 'SBU 2'\n        ELSE 'Other' END AS sbu,\n      SUM(CASE WHEN MONTH([date]) = 1  THEN COALESCE(traffic_count,0) ELSE 0 END) AS traffic_jan,\n      SUM(CASE WHEN MONTH([date]) = 2  THEN COALESCE(traffic_count,0) ELSE 0 END) AS traffic_feb,\n      SUM(CASE WHEN MONTH([date]) = 3  THEN COALESCE(traffic_count,0) ELSE 0 END) AS traffic_mar,\n      SUM(CASE WHEN MONTH([date]) = 4  THEN COALESCE(traffic_count,0) ELSE 0 END) AS traffic_apr,\n      SUM(CASE WHEN MONTH([date]) = 5  THEN COALESCE(traffic_count,0) ELSE 0 END) AS traffic_may,\n      SUM(CASE WHEN MONTH([date]) = 6  THEN COALESCE(traffic_count,0) ELSE 0 END) AS traffic_jun,\n      SUM(CASE WHEN MONTH([date]) = 7  THEN COALESCE(traffic_count,0) ELSE 0 END) AS traffic_jul,\n      SUM(CASE WHEN MONTH([date]) = 8  THEN COALESCE(traffic_count,0) ELSE 0 END) AS traffic_aug,\n      SUM(CASE WHEN MONTH([date]) = 9  THEN COALESCE(traffic_count,0) ELSE 0 END) AS traffic_sep,\n      SUM(CASE WHEN MONTH([date]) = 10 THEN COALESCE(traffic_count,0) ELSE 0 END) AS traffic_oct,\n      SUM(CASE WHEN MONTH([date]) = 11 THEN COALESCE(traffic_count,0) ELSE 0 END) AS traffic_nov,\n      SUM(CASE WHEN MONTH([date]) = 12 THEN COALESCE(traffic_count,0) ELSE 0 END) AS traffic_dec\n    FROM proddb.dbo.ods_tmsdata_revenue\n    WHERE [date]>='{start_datetime}' AND [date]<='{end_datetime}'\n      AND project IN ('BPPTL','CSJTPL','BRTPL','DPTL','SUTPL','IHPL','DHTPL','KTTRL','KWTPL','WATL','BHTPL','HYTPL','SEL')\n    GROUP BY CASE\n        WHEN project IN ('BPPTL','CSJTPL','BRTPL','DPTL','SUTPL','IHPL') THEN 'SBU 1'\n        WHEN project IN ('DHTPL','KTTRL','KWTPL','WATL','BHTPL','HYTPL','SEL') THEN 'SBU 2'\n        ELSE 'Other' END\n    ORDER BY sbu;",
    "params": ["start_datetime", "end_datetime"],
    "keywords": [
      "sbu wise monthly traffic",
      "monthly traffic by sbu",
      "month wise traffic sbu",
      "sbu monthly traffic",
      "business unit monthly traffic",
      "sbu wise monthly traffic count"
    ]
  },
  {
    "id": "sbu_wise_monthly_exempt_traffic",
    "sql": "SELECT CASE\n        WHEN proj IN ('BPPTL','CSJTPL','BRTPL','DPTL','SUTPL','IHPL') THEN 'SBU 1'\n        WHEN proj IN ('DHTPL','KTTRL','KWTPL','WATL','BHTPL','HYTPL','SEL') THEN 'SBU 2'\n        ELSE 'Other' END AS sbu,\n      SUM(CASE WHEN MONTH(transaction_date_time) = 1  THEN CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END ELSE 0 END) AS exempt_jan,\n      SUM(CASE WHEN MONTH(transaction_date_time) = 2  THEN CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END ELSE 0 END) AS exempt_feb,\n      SUM(CASE WHEN MONTH(transaction_date_time) = 3  THEN CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END ELSE 0 END) AS exempt_mar,\n      SUM(CASE WHEN MONTH(transaction_date_time) = 4  THEN CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END ELSE 0 END) AS exempt_apr,\n      SUM(CASE WHEN MONTH(transaction_date_time) = 5  THEN CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END ELSE 0 END) AS exempt_may,\n      SUM(CASE WHEN MONTH(transaction_date_time) = 6  THEN CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END ELSE 0 END) AS exempt_jun,\n      SUM(CASE WHEN MONTH(transaction_date_time) = 7  THEN CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END ELSE 0 END) AS exempt_jul,\n      SUM(CASE WHEN MONTH(transaction_date_time) = 8  THEN CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END ELSE 0 END) AS exempt_aug,\n      SUM(CASE WHEN MONTH(transaction_date_time) = 9  THEN CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END ELSE 0 END) AS exempt_sep,\n      SUM(CASE WHEN MONTH(transaction_date_time) = 10 THEN CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END ELSE 0 END) AS exempt_oct,\n      SUM(CASE WHEN MONTH(transaction_date_time) = 11 THEN CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END ELSE 0 END) AS exempt_nov,\n      SUM(CASE WHEN MONTH(transaction_date_time) = 12 THEN CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END ELSE 0 END) AS exempt_dec\n    FROM (SELECT CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END AS proj, final_journey_type, traffic_count, transaction_date_time FROM proddb.dbo.daily_transaction_final) AS dt\n    WHERE dt.transaction_date_time>='{start_datetime}' AND dt.transaction_date_time<='{end_datetime}'\n      AND proj IN ('BPPTL','CSJTPL','BRTPL','DPTL','SUTPL','IHPL','DHTPL','KTTRL','KWTPL','WATL','BHTPL','HYTPL','SEL')\n    GROUP BY CASE\n        WHEN proj IN ('BPPTL','CSJTPL','BRTPL','DPTL','SUTPL','IHPL') THEN 'SBU 1'\n        WHEN proj IN ('DHTPL','KTTRL','KWTPL','WATL','BHTPL','HYTPL','SEL') THEN 'SBU 2'\n        ELSE 'Other' END\n    ORDER BY sbu;",
    "params": ["start_datetime", "end_datetime"],
    "keywords": [
      "sbu wise monthly exemption",
      "monthly exemption by sbu",
      "sbu monthly exempt traffic",
      "business unit monthly exemption",
      "sbu wise exempt traffic"
    ]
  },
  {
    "id": "sbu_wise_monthly_exemption_pct",
    "sql": "SELECT CASE\n        WHEN proj IN ('BPPTL','CSJTPL','BRTPL','DPTL','SUTPL','IHPL') THEN 'SBU 1'\n        WHEN proj IN ('DHTPL','KTTRL','KWTPL','WATL','BHTPL','HYTPL','SEL') THEN 'SBU 2'\n        ELSE 'Other' END AS sbu,\n      ROUND((SUM(CASE WHEN MONTH(transaction_date_time)=1  THEN CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END ELSE 0 END)*100.0)/NULLIF(SUM(CASE WHEN MONTH(transaction_date_time)=1  THEN COALESCE(traffic_count,0) ELSE 0 END),0),2) AS exemption_pct_jan,\n      ROUND((SUM(CASE WHEN MONTH(transaction_date_time)=2  THEN CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END ELSE 0 END)*100.0)/NULLIF(SUM(CASE WHEN MONTH(transaction_date_time)=2  THEN COALESCE(traffic_count,0) ELSE 0 END),0),2) AS exemption_pct_feb,\n      ROUND((SUM(CASE WHEN MONTH(transaction_date_time)=3  THEN CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END ELSE 0 END)*100.0)/NULLIF(SUM(CASE WHEN MONTH(transaction_date_time)=3  THEN COALESCE(traffic_count,0) ELSE 0 END),0),2) AS exemption_pct_mar,\n      ROUND((SUM(CASE WHEN MONTH(transaction_date_time)=4  THEN CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END ELSE 0 END)*100.0)/NULLIF(SUM(CASE WHEN MONTH(transaction_date_time)=4  THEN COALESCE(traffic_count,0) ELSE 0 END),0),2) AS exemption_pct_apr,\n      ROUND((SUM(CASE WHEN MONTH(transaction_date_time)=5  THEN CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END ELSE 0 END)*100.0)/NULLIF(SUM(CASE WHEN MONTH(transaction_date_time)=5  THEN COALESCE(traffic_count,0) ELSE 0 END),0),2) AS exemption_pct_may,\n      ROUND((SUM(CASE WHEN MONTH(transaction_date_time)=6  THEN CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END ELSE 0 END)*100.0)/NULLIF(SUM(CASE WHEN MONTH(transaction_date_time)=6  THEN COALESCE(traffic_count,0) ELSE 0 END),0),2) AS exemption_pct_jun,\n      ROUND((SUM(CASE WHEN MONTH(transaction_date_time)=7  THEN CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END ELSE 0 END)*100.0)/NULLIF(SUM(CASE WHEN MONTH(transaction_date_time)=7  THEN COALESCE(traffic_count,0) ELSE 0 END),0),2) AS exemption_pct_jul,\n      ROUND((SUM(CASE WHEN MONTH(transaction_date_time)=8  THEN CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END ELSE 0 END)*100.0)/NULLIF(SUM(CASE WHEN MONTH(transaction_date_time)=8  THEN COALESCE(traffic_count,0) ELSE 0 END),0),2) AS exemption_pct_aug,\n      ROUND((SUM(CASE WHEN MONTH(transaction_date_time)=9  THEN CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END ELSE 0 END)*100.0)/NULLIF(SUM(CASE WHEN MONTH(transaction_date_time)=9  THEN COALESCE(traffic_count,0) ELSE 0 END),0),2) AS exemption_pct_sep,\n      ROUND((SUM(CASE WHEN MONTH(transaction_date_time)=10 THEN CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END ELSE 0 END)*100.0)/NULLIF(SUM(CASE WHEN MONTH(transaction_date_time)=10 THEN COALESCE(traffic_count,0) ELSE 0 END),0),2) AS exemption_pct_oct,\n      ROUND((SUM(CASE WHEN MONTH(transaction_date_time)=11 THEN CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END ELSE 0 END)*100.0)/NULLIF(SUM(CASE WHEN MONTH(transaction_date_time)=11 THEN COALESCE(traffic_count,0) ELSE 0 END),0),2) AS exemption_pct_nov,\n      ROUND((SUM(CASE WHEN MONTH(transaction_date_time)=12 THEN CASE WHEN final_journey_type IN('Exemption','Exempt - Forced Free') THEN COALESCE(traffic_count,0) ELSE 0 END ELSE 0 END)*100.0)/NULLIF(SUM(CASE WHEN MONTH(transaction_date_time)=12 THEN COALESCE(traffic_count,0) ELSE 0 END),0),2) AS exemption_pct_dec\n    FROM (SELECT CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END AS proj, final_journey_type, traffic_count, transaction_date_time FROM proddb.dbo.daily_transaction_final) AS dt\n    WHERE dt.transaction_date_time>='{start_datetime}' AND dt.transaction_date_time<='{end_datetime}'\n      AND proj IN ('BPPTL','CSJTPL','BRTPL','DPTL','SUTPL','IHPL','DHTPL','KTTRL','KWTPL','WATL','BHTPL','HYTPL','SEL')\n    GROUP BY CASE\n        WHEN proj IN ('BPPTL','CSJTPL','BRTPL','DPTL','SUTPL','IHPL') THEN 'SBU 1'\n        WHEN proj IN ('DHTPL','KTTRL','KWTPL','WATL','BHTPL','HYTPL','SEL') THEN 'SBU 2'\n        ELSE 'Other' END\n    ORDER BY sbu;",
    "params": ["start_datetime", "end_datetime"],
    "keywords": [
      "sbu wise monthly exemption percentage",
      "sbu monthly exemption %",
      "monthly exemption percent by sbu",
      "exemption percentage per sbu"
    ]
  },
  {
    "id": "sbu_revenue_plan_vs_actual",
    "sql": "SELECT sbu,\n      SUM(COALESCE(planned_revenue,0)) AS planned_revenue,\n      SUM(actual_revenue) AS actual_revenue,\n      SUM(actual_revenue) - SUM(COALESCE(planned_revenue,0)) AS variance_amount,\n      CASE WHEN SUM(COALESCE(planned_revenue,0))=0 THEN NULL ELSE ROUND((SUM(actual_revenue)-SUM(COALESCE(planned_revenue,0)))*100.0/NULLIF(SUM(COALESCE(planned_revenue,0)),0),2) END AS variance_pct\n    FROM (\n      SELECT CASE\n               WHEN project IN ('BPPTL','CSJTPL','BRTPL','DPTL','SUTPL','IHPL') THEN 'SBU 1'\n               WHEN project IN ('DHTPL','KTTRL','KWTPL','WATL','BHTPL','HYTPL','SEL') THEN 'SBU 2'\n               ELSE 'Other' END AS sbu,\n             TRY_CONVERT(DECIMAL(18,2),budget) AS planned_revenue,\n             COALESCE(TRY_CONVERT(DECIMAL(18,2),cash),0)+COALESCE(TRY_CONVERT(DECIMAL(18,2),fastag),0)+COALESCE(TRY_CONVERT(DECIMAL(18,2),others),0)+COALESCE(TRY_CONVERT(DECIMAL(18,2),overload),0)+COALESCE(TRY_CONVERT(DECIMAL(18,2),pass_amount),0)-COALESCE(TRY_CONVERT(DECIMAL(18,2),double_penalty),0) AS actual_revenue\n      FROM proddb.dbo.ods_tmsdata_revenue\n      WHERE [date]>='{start_datetime}' AND [date]<='{end_datetime}'\n        AND project IN ('BPPTL','CSJTPL','BRTPL','DPTL','SUTPL','IHPL','DHTPL','KTTRL','KWTPL','WATL','BHTPL','HYTPL','SEL')\n    ) AS per_project\n    WHERE sbu IN ('SBU 1','SBU 2')\n    GROUP BY sbu\n    ORDER BY sbu;",
    "params": ["start_datetime", "end_datetime"],
    "keywords": [
      "sbu wise planned vs actual revenue",
      "sbu planned vs actual revenue",
      "sbu planned v/s actual revenue",
      "sbu revenue plan vs actual",
      "sbu revenue plan v/s actual",
      "business unit revenue planned vs actual",
      "business unit revenue variance"
    ]
  },
  {  {
    "id": "sbu_traffic_plan_vs_actual",
    "sql": "SELECT sbu, ROUND(COALESCE(SUM(planned_traffic),0),2) AS planned_traffic, COALESCE(SUM(actual_traffic),0) AS actual_traffic, COALESCE(SUM(actual_traffic),0)-COALESCE(SUM(planned_traffic),0) AS variance_traffic, CASE WHEN COALESCE(SUM(planned_traffic),0)=0 THEN NULL ELSE ROUND((COALESCE(SUM(actual_traffic),0)-COALESCE(SUM(planned_traffic),0))*100.0/NULLIF(COALESCE(SUM(planned_traffic),0),0),2) END AS variance_pct, CASE WHEN COALESCE(SUM(planned_traffic),0)=0 THEN NULL ELSE ROUND(COALESCE(SUM(actual_traffic),0)*100.0/NULLIF(COALESCE(SUM(planned_traffic),0),0),2) END AS achievement_pct FROM ( SELECT CASE WHEN COALESCE(a.spv,b.spv) IN ('BPPTL','CSJTPL','BRTPL','DPTL','SUTPL','IHPL') THEN 'SBU 1' WHEN spv IN ('DHTPL','KTTRL','KWTPL','WATL','BHTPL','HYTPL','SEL') THEN 'SBU 2' ELSE 'Other' END AS sbu, COALESCE(a.actual_traffic,0) AS actual_traffic, COALESCE(b.planned_traffic,0) AS planned_traffic FROM ( SELECT CASE WHEN dt.project_name='AJTL' THEN 'CSJTPL' ELSE dt.project_name END AS spv, SUM(COALESCE(dt.traffic_count,0)) AS actual_traffic FROM proddb.dbo.daily_transaction_final AS dt WHERE dt.transaction_date_time>=CAST('{start_datetime}' AS datetime) AND dt.transaction_date_time<=CAST('{end_datetime}' AS datetime) GROUP BY CASE WHEN dt.project_name='AJTL' THEN 'CSJTPL' ELSE dt.project_name END ) AS a FULL OUTER JOIN ( SELECT CASE WHEN [ SPV ]='AJTL' THEN 'CSJTPL' ELSE [ SPV ] END AS spv, SUM(CAST([Traffic Budgets] AS DECIMAL(18,2))) AS planned_traffic FROM proddb.dbo.Budget_Traffic AS bt WHERE bt.[Year]=CONCAT('FY',RIGHT(CAST(CASE WHEN MONTH(CAST('{start_date}' AS date))<4 THEN YEAR(CAST('{start_date}' AS date))-1 ELSE YEAR(CAST('{start_date}' AS date)) END AS char(4)),2),'-',RIGHT(CAST(CASE WHEN MONTH(CAST('{start_date}' AS date))<4 THEN YEAR(CAST('{start_date}' AS date)) ELSE YEAR(CAST('{start_date}' AS date))+1 END AS char(4)),2)) GROUP BY CASE WHEN [ SPV ]='AJTL' THEN 'CSJTPL' ELSE [ SPV ] END ) AS b ON b.spv=a.spv WHERE COALESCE(a.spv,b.spv) IN ('BPPTL','CSJTPL','BRTPL','DPTL','SUTPL','IHPL','DHTPL','KTTRL','KWTPL','WATL','BHTPL','HYTPL','SEL') ) AS per_project WHERE sbu IN ('SBU 1','SBU 2') GROUP BY sbu ORDER BY sbu;",
    "params": ["start_datetime", "end_datetime", "start_date"],
    "keywords": [
      "sbu planned v/s actual traffic",
      "sbu planned vs actual traffic",
      "sbu traffic plan vs actual",
      "business unit traffic planned vs actual",
      "sbu traffic variance"
    ]
  },  {
    "id": "spv_wise_revenue",
    "sql": "SELECT project, SUM( COALESCE(TRY_CONVERT(DECIMAL(18,2),cash),0) + COALESCE(TRY_CONVERT(DECIMAL(18,2),fastag),0) + COALESCE(TRY_CONVERT(DECIMAL(18,2),others),0) + COALESCE(TRY_CONVERT(DECIMAL(18,2),overload),0) + COALESCE(TRY_CONVERT(DECIMAL(18,2),pass_amount),0) - COALESCE(TRY_CONVERT(DECIMAL(18,2),double_penalty),0) ) AS revenue FROM proddb.dbo.ods_tmsdata_revenue WHERE [date]>='{start_datetime}' AND [date]<='{end_datetime}' GROUP BY project ORDER BY revenue DESC;",
    "params": ["start_datetime", "end_datetime"],
    "keywords": [
      "spv wise revenue",
      "revenue by spv",
      "revenue spv wise",
      "spv revenue",
      "revenue collection by spv",
      "revenue by project"
    ]
  },
  {
    "id": "spv_wise_traffic",
    "sql": "SELECT project, SUM(COALESCE(traffic_count,0)) AS total_traffic FROM proddb.dbo.ods_tmsdata_revenue WHERE [date]>='{start_datetime}' AND [date]<='{end_datetime}' GROUP BY project ORDER BY total_traffic DESC;",
    "params": ["start_datetime", "end_datetime"],
    "keywords": [
      "spv wise traffic",
      "traffic by spv",
      "spv traffic",
      "spv wise traffic count",
      "traffic count by spv",
      "traffic by project",
      "spvs wise traffic"
    ]
  },
  {
    "id": "yearly_plan_by_project",
    "sql": "SELECT project, SUM(CAST(budget AS DECIMAL(18,2))) AS planned_revenue FROM proddb.dbo.ods_tmsdata_revenue WHERE [date]>='{start_datetime}' AND [date]<='{end_datetime}' GROUP BY project ORDER BY planned_revenue DESC;",
    "params": ["start_datetime", "end_datetime"],
    "keywords": [
      "yearly plan for revenue",
      "yearly revenue plan",
      "annual revenue plan by project",
      "revenue plan for the year"
    ]
  },
  {
    "id": "traffic_variance_vs_plan",
    "sql": "SELECT CASE WHEN COALESCE(a.project_name,b.project_name)='AJTL' THEN 'CSJTPL' ELSE COALESCE(a.project_name,b.project_name) END AS project_name, ROUND(COALESCE(b.planned_traffic,0),2) AS planned_traffic, COALESCE(a.actual_traffic,0) AS actual_traffic, COALESCE(a.actual_traffic,0)-COALESCE(b.planned_traffic,0) AS variance_traffic, CASE WHEN COALESCE(b.planned_traffic,0)=0 THEN NULL ELSE ROUND((COALESCE(a.actual_traffic,0)-COALESCE(b.planned_traffic,0))*100.0/NULLIF(COALESCE(b.planned_traffic,0),0),2) END AS variance_pct, CASE WHEN COALESCE(b.planned_traffic,0)=0 THEN NULL ELSE ROUND(COALESCE(a.actual_traffic,0)*100.0/NULLIF(COALESCE(b.planned_traffic,0),0),2) END AS achievement_pct FROM (SELECT CASE WHEN dt.project_name='AJTL' THEN 'CSJTPL' ELSE dt.project_name END AS project_name, SUM(COALESCE(dt.traffic_count,0)) AS actual_traffic FROM proddb.dbo.daily_transaction_final AS dt WHERE dt.transaction_date_time>=CAST('{start_datetime}' AS datetime) AND dt.transaction_date_time<=CAST('{end_datetime}' AS datetime) GROUP BY CASE WHEN dt.project_name='AJTL' THEN 'CSJTPL' ELSE dt.project_name END) AS a FULL OUTER JOIN (SELECT CASE WHEN [ SPV ]='AJTL' THEN 'CSJTPL' ELSE [ SPV ] END AS project_name, SUM(CAST([Traffic Budgets] AS DECIMAL(18,2))) AS planned_traffic FROM proddb.dbo.Budget_Traffic AS bt WHERE bt.[Year]=CONCAT('FY',RIGHT(CAST(CASE WHEN MONTH(CAST('{start_date}' AS date))<4 THEN YEAR(CAST('{start_date}' AS date))-1 ELSE YEAR(CAST('{start_date}' AS date)) END AS char(4)),2),'-',RIGHT(CAST(CASE WHEN MONTH(CAST('{start_date}' AS date))<4 THEN YEAR(CAST('{start_date}' AS date)) ELSE YEAR(CAST('{start_date}' AS date))+1 END AS char(4)),2)) GROUP BY CASE WHEN [ SPV ]='AJTL' THEN 'CSJTPL' ELSE [ SPV ] END) AS b ON b.project_name=a.project_name ORDER BY project_name;",
    "params": ["start_datetime", "end_datetime", "start_date"],
    "keywords": [
      "traffic variance planned vs actual",
      "planned vs actual traffic",
      "planned v/s actual traffic",
      "traffic growth variance vs plan",
      "traffic achievement vs plan",
      "budget vs traffic",
      "budget v/s traffic",
      "spv wise traffic",
      "spv wise traffic count",
      "spvs wise traffic"
    ]
  },
  {
    "id": "daily_pcu_traffic",
    "sql": "SELECT TOP ({limit}) CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END AS project_name, CAST(transaction_date_time AS date) AS traffic_date, SUM(COALESCE(traffic_count,0)) AS total_traffic_count, SUM(CAST(COALESCE(pcu_traffic_charged,0) AS DECIMAL(18,2))) AS daily_pcu_traffic FROM proddb.dbo.daily_transaction_final WHERE transaction_date_time>='{start_datetime}' AND transaction_date_time<='{end_datetime}' GROUP BY CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END, CAST(transaction_date_time AS date) ORDER BY traffic_date DESC, project_name;",
    "params": ["limit", "start_datetime", "end_datetime"],
    "keywords": [
      "traffic pcu per day",
      "pcu traffic per day",
      "daily pcu traffic",
      "pcu count per day",
      "number of traffic pcu per day",
      "traffic pcu count per day"
    ]
  },
  {
    "id": "average_daily_traffic",
    "sql": "SELECT CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END AS project_name, ROUND(AVG(CAST(daily_traffic_count AS DECIMAL(18,2))),2) AS avg_daily_traffic_count FROM (SELECT CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END AS project_name, CAST(transaction_date_time AS date) AS traffic_date, SUM(COALESCE(traffic_count,0)) AS daily_traffic_count FROM proddb.dbo.daily_transaction_final WHERE transaction_date_time>='{start_datetime}' AND transaction_date_time<='{end_datetime}' GROUP BY CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END, CAST(transaction_date_time AS date)) AS daily_totals GROUP BY CASE WHEN project_name='AJTL' THEN 'CSJTPL' ELSE project_name END ORDER BY project_name;",
    "params": ["start_datetime", "end_datetime"],
    "keywords": [
      "average daily traffic",
      "avg daily traffic",
      "mean daily traffic count",
      "average traffic per day"
    ]
  },
  {
    "id": "yesterday_revenue_traffic",
    "sql": "SELECT project, plaza, CAST([date] AS date) AS revenue_date, SUM(CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0)-COALESCE(double_penalty,0)) AS DECIMAL(18,2))) AS total_revenue, SUM(COALESCE(traffic_count,0)) AS total_traffic FROM proddb.dbo.ods_tmsdata_revenue WHERE [date]>='{start_datetime}' AND [date]<='{end_datetime}' GROUP BY project, plaza, CAST([date] AS date) ORDER BY project, plaza;",
    "params": ["start_datetime", "end_datetime"],
    "keywords": [
      "yesterday revenue and traffic",
      "revenue yesterday",
      "traffic yesterday",
      "yesterday's revenue and traffic",
      "revenue and traffic",
      "revenue and traffic for",
      "traffic and revenue",
      "revenue & traffic"
    ]
  },
  {
    "id": "revenue_trend_vs_budget",
    "sql": "SELECT TOP ({limit}) revenue_date, project, SUM(COALESCE(planned_revenue,0)) AS planned_revenue, SUM(actual_revenue) AS actual_revenue, SUM(actual_revenue)-SUM(COALESCE(planned_revenue,0)) AS variance_amount, CASE WHEN SUM(COALESCE(planned_revenue,0))=0 THEN NULL ELSE ROUND((SUM(actual_revenue)-SUM(COALESCE(planned_revenue,0)))*100.0/NULLIF(SUM(COALESCE(planned_revenue,0)),0),2) END AS variance_pct FROM (SELECT CAST([date] AS date) AS revenue_date, project, TRY_CONVERT(DECIMAL(18,2),budget) AS planned_revenue, COALESCE(TRY_CONVERT(DECIMAL(18,2),cash),0)+COALESCE(TRY_CONVERT(DECIMAL(18,2),fastag),0)+COALESCE(TRY_CONVERT(DECIMAL(18,2),others),0)+COALESCE(TRY_CONVERT(DECIMAL(18,2),overload),0)+COALESCE(TRY_CONVERT(DECIMAL(18,2),pass_amount),0)-COALESCE(TRY_CONVERT(DECIMAL(18,2),double_penalty),0) AS actual_revenue FROM proddb.dbo.ods_tmsdata_revenue WHERE [date]>='{start_datetime}' AND [date]<='{end_datetime}') AS revenue GROUP BY revenue_date, project ORDER BY revenue_date DESC, project;",
    "params": ["limit", "start_datetime", "end_datetime"],
    "keywords": [
      "revenue trend vs budget",
      "revenue versus budget trend",
      "planned vs actual revenue trend",
      "revenue trend against plan",
      "provide the revenue trend vs budget",
      "revenue trend versus budget"
    ]
  },
  {
    "id": "fastag_collection_percentage",
    "sql": "SELECT project, plaza, SUM(fastag_amount) AS fastag_collection, SUM(total_revenue) AS total_revenue, CASE WHEN SUM(total_revenue)=0 THEN NULL ELSE ROUND(SUM(fastag_amount)*100.0/NULLIF(SUM(total_revenue),0),2) END AS fastag_pct FROM (SELECT project, plaza, COALESCE(fastag,0) AS fastag_amount, CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0)-COALESCE(double_penalty,0)) AS DECIMAL(18,2)) AS total_revenue FROM proddb.dbo.ods_tmsdata_revenue WHERE [date]>='{start_datetime}' AND [date]<='{end_datetime}') AS revenue GROUP BY project, plaza ORDER BY project, plaza;",
    "params": ["start_datetime", "end_datetime"],
    "keywords": [
      "fastag collection percentage",
      "percentage of fastag collections",
      "fastag share of revenue",
      "fastag contribution percent"
    ]
  },
  {
    "id": "last_month_revenue_traffic",
    "sql": "SELECT project, plaza, SUM(revenue_amount) AS total_revenue, SUM(traffic_count) AS total_traffic FROM (SELECT r.project, r.plaza, CAST(r.[date] AS date) AS revenue_date, COALESCE(r.traffic_count,0) AS traffic_count, COALESCE(TRY_CONVERT(DECIMAL(18,2),r.cash),0)+COALESCE(TRY_CONVERT(DECIMAL(18,2),r.fastag),0)+COALESCE(TRY_CONVERT(DECIMAL(18,2),r.others),0)+COALESCE(TRY_CONVERT(DECIMAL(18,2),r.overload),0)+COALESCE(TRY_CONVERT(DECIMAL(18,2),r.pass_amount),0)-COALESCE(TRY_CONVERT(DECIMAL(18,2),r.double_penalty),0) AS revenue_amount FROM proddb.dbo.ods_tmsdata_revenue AS r WHERE r.[date]>=DATEADD(month,-1,DATEFROMPARTS(YEAR(EOMONTH('{end_datetime}')),MONTH(EOMONTH('{end_datetime}')),1)) AND r.[date]<DATEFROMPARTS(YEAR(EOMONTH('{end_datetime}')),MONTH(EOMONTH('{end_datetime}')),1)) AS revenue GROUP BY project, plaza ORDER BY project, plaza;",
    "params": ["end_datetime"],
    "keywords": [
      "last month revenue and traffic",
      "revenue last month",
      "traffic last month",
      "last month's revenue and traffic"
    ]
  },
  {
    "id": "yoy_revenue_variance",
    "sql": "SELECT project, ROUND(curr_revenue,2) AS total_revenue_current_year, ROUND(prev_revenue,2) AS total_revenue_previous_year, COALESCE(ROUND(((curr_revenue - prev_revenue)/NULLIF(prev_revenue,0))*100,2),0) AS yoy_change_pct FROM (SELECT project, SUM(CASE WHEN [date]>='{start_datetime}' AND [date]<='{end_datetime}' THEN CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0))-COALESCE(double_penalty,0) AS DECIMAL(18,2)) ELSE 0 END) AS curr_revenue, SUM(CASE WHEN [date]>='{previous_start_datetime}' AND [date]<='{previous_end_datetime}' THEN CAST((COALESCE(cash,0)+COALESCE(fastag,0)+COALESCE(others,0)+COALESCE(overload,0)+COALESCE(pass_amount,0))-COALESCE(double_penalty,0) AS DECIMAL(18,2)) ELSE 0 END) AS prev_revenue FROM dbo.ods_tmsdata_revenue WHERE [date]>='{previous_start_datetime}' AND [date]<='{end_datetime}' GROUP BY project) r ORDER BY yoy_change_pct DESC;",
    "params": ["start_datetime", "end_datetime", "previous_start_datetime", "previous_end_datetime"],
    "keywords": [
      "yoy revenue variance",
      "revenue yoy variance",
      "year over year revenue",
      "revenue comparison year",
      "revenue variance",
      "revenue growth yoy",
      "yoy revenue change"
    ]
  }
  ,{
    "id": "target_traffic_claims_realised_summary",
    "sql": "SELECT [SPV] AS [SPV], SUM(COALESCE([SPV Claim _(in days)],0)) AS [Claim by SPV], SUM(COALESCE([HQ Approval ],0)) AS [Approval by Authority] FROM [Target Revenue1].dbo.[Target Revenue] WHERE CAST([Target Date] AS date) >= CAST('{start_date}' AS date) AND CAST([Target Date] AS date) <= CAST('{end_date}' AS date) AND (COALESCE([HQ Claims Status], '') IN ('Approved','Realised','Realized') OR COALESCE([HQ Approval ],0) > 0) GROUP BY [SPV] ORDER BY [SPV];",
    "params": ["start_date", "end_date"],
    "keywords": [
      "summary of target traffic claims realised",
      "target traffic claims realised",
      "claims realised summary",
      "realised target traffic claims",
      "realized target traffic claims"
    ]
  },
  {
    "id": "target_traffic_ie_recommended_summary",
    "sql": "SELECT [SPV] AS [SPV], SUM(COALESCE([SPV Claim _(in days)],0)) AS [Claim by SPV], SUM(COALESCE([IE Recommendation],0)) AS [Recommended by IE] FROM [Target Revenue1].dbo.[Target Revenue] WHERE CAST([Target Date] AS date) >= CAST('{start_date}' AS date) AND CAST([Target Date] AS date) <= CAST('{end_date}' AS date) AND (COALESCE([IE Recommendation], '') <> '' OR COALESCE([IE Claim Status], '') IN ('Recommended','Accepted') OR COALESCE([IE Recommendation],0) > 0) GROUP BY [SPV] ORDER BY [SPV];",
    "params": ["start_date", "end_date"],
    "keywords": [
      "summary of target traffic claim recommended by ie",
      "ie recommended target traffic",
      "ie recommendation summary",
      "claims recommended by ie"
    ]
  },
  {
    "id": "target_traffic_pd_recommended_summary",
    "sql": "SELECT [SPV] AS [SPV], SUM(COALESCE([SPV Claim _(in days)],0)) AS [Claim by SPV], SUM(COALESCE([PD Recommendation],0)) AS [Recommended by PD] FROM [Target Revenue1].dbo.[Target Revenue] WHERE CAST([Target Date] AS date) >= CAST('{start_date}' AS date) AND CAST([Target Date] AS date) <= CAST('{end_date}' AS date) AND (COALESCE([PD Recommendation], '') <> '' OR COALESCE([PD Claim Status], '') IN ('Recommended','Accepted') OR COALESCE([PD Recommendation],0) > 0) GROUP BY [SPV] ORDER BY [SPV];",
    "params": ["start_date", "end_date"],
    "keywords": [
      "summary of target traffic claim recommended by pd",
      "pd recommended target traffic",
      "pd recommendation summary",
      "claims recommended by pd"
    ]
  },
  {
    "id": "target_traffic_ro_recommended_summary",
    "sql": "SELECT [SPV] AS [SPV], SUM(COALESCE([SPV Claim _(in days)],0)) AS [Claim by SPV], SUM(COALESCE([RO Recommendation],0)) AS [Recommended by RO] FROM [Target Revenue1].dbo.[Target Revenue] WHERE CAST([Target Date] AS date) >= CAST('{start_date}' AS date) AND CAST([Target Date] AS date) <= CAST('{end_date}' AS date) AND (COALESCE([RO Recommendation], '') <> '' OR COALESCE([RO Claims Status], '') IN ('Recommended','Accepted') OR COALESCE([RO Recommendation],0) > 0) GROUP BY [SPV] ORDER BY [SPV];",
    "params": ["start_date", "end_date"],
    "keywords": [
      "summary of target traffic claim recommended by ro",
      "ro recommended target traffic",
      "ro recommendation summary",
      "claims recommended by ro"
    ]
  },
  {
    "id": "fm_claims_realised_summary",
    "sql": "SELECT [SPV] AS [SPV], SUM(COALESCE([SPV Claim Extension of time],0)) AS [Claim by SPV], SUM(COALESCE([NHAI HQ Extension of time],0)) AS [Approval by Authority] FROM sap_prod.dbo.[Force Majeure] WHERE TRY_CONVERT(date, [NHAI Date]) >= CAST('{start_date}' AS date) AND TRY_CONVERT(date, [NHAI Date]) <= CAST('{end_date}' AS date) AND (COALESCE([NHAI HQ Extension of time],0) > 0 OR COALESCE([NHAI HQ  Time Status], '') IN ('Approved','Accepted','Recommended','Realised','Realized')) GROUP BY [SPV] ORDER BY [SPV];",
    "params": ["start_date", "end_date"],
    "keywords": [
      "summary of force majeure claims realised",
      "force majeure claims realised",
      "fm claims realised",
      "force majeure realised summary"
    ]
  },
  {
    "id": "fm_ie_recommended_summary",
    "sql": "SELECT [SPV] AS [SPV], SUM(COALESCE([SPV Claim Extension of time],0)) AS [Claim by SPV], SUM(COALESCE([IE Extension of time],0)) AS [Recommended by IE] FROM sap_prod.dbo.[Force Majeure] WHERE TRY_CONVERT(date, [IE Date]) >= CAST('{start_date}' AS date) AND TRY_CONVERT(date, [IE Date]) <= CAST('{end_date}' AS date) AND (COALESCE([IE Extension of time],0) > 0 OR COALESCE([IE Claims Time Status], '') IN ('Recommended','Accepted','Approved')) GROUP BY [SPV] ORDER BY [SPV];",
    "params": ["start_date", "end_date"],
    "keywords": [
      "summary of force majeure claim recommended by ie",
      "force majeure recommended by ie",
      "fm recommended by ie",
      "ie recommendation force majeure"
    ]
  },
  {
    "id": "fm_pd_recommended_summary",
    "sql": "SELECT [SPV] AS [SPV], SUM(COALESCE([SPV Claim Extension of time],0)) AS [Claim by SPV], SUM(COALESCE([PD Extension of time],0)) AS [Recommended by PD] FROM sap_prod.dbo.[Force Majeure] WHERE TRY_CONVERT(date, [PD Date]) >= CAST('{start_date}' AS date) AND TRY_CONVERT(date, [PD Date]) <= CAST('{end_date}' AS date) AND (COALESCE([PD Extension of time],0) > 0 OR COALESCE([PD Claims Time Status], '') IN ('Recommended','Accepted','Approved')) GROUP BY [SPV] ORDER BY [SPV];",
    "params": ["start_date", "end_date"],
    "keywords": [
      "summary of force majeure claim recommended by pd",
      "force majeure recommended by pd",
      "fm recommended by pd",
      "pd recommendation force majeure"
    ]
  },
  {
    "id": "fm_ro_recommended_summary",
    "sql": "SELECT [SPV] AS [SPV], SUM(COALESCE([SPV Claim Extension of time],0)) AS [Claim by SPV], SUM(COALESCE([RO Extension of time],0)) AS [Recommended by RO] FROM sap_prod.dbo.[Force Majeure] WHERE TRY_CONVERT(date, [RO Date]) >= CAST('{start_date}' AS date) AND TRY_CONVERT(date, [RO Date]) <= CAST('{end_date}' AS date) AND (COALESCE([RO Extension of time],0) > 0 OR COALESCE([RO Claims Time Status], '') IN ('Recommended','Accepted','Approved')) GROUP BY [SPV] ORDER BY [SPV];",
    "params": ["start_date", "end_date"],
    "keywords": [
      "summary of force majeure claim recommended by ro",
      "force majeure recommended by ro",
      "fm recommended by ro",
      "ro recommendation force majeure"
    ]
  }
  ,{
    "id": "cost_top_spv_by_main_group",
    "sql": "SELECT TOP ({limit}) pm.[Project - Code] AS spv, c.[Main Group] AS main_group, SUM(COALESCE(c.Actual,0)) AS actual_cost, CASE WHEN SUM(SUM(COALESCE(c.Actual,0))) OVER (PARTITION BY c.[Main Group]) = 0 THEN NULL ELSE ROUND(SUM(COALESCE(c.Actual,0)) * 100.0 / NULLIF(SUM(SUM(COALESCE(c.Actual,0))) OVER (PARTITION BY c.[Main Group]), 0), 2) END AS pct_of_group FROM sap_prod.dbo.COP_WSL_BUDGET_UNI AS c LEFT JOIN proddb.dbo.project_master AS pm ON pm.[SAP company codes] = c.RBUKRS WHERE c.[Date] >= '{start_date}' AND c.[Date] <= '{end_date}' AND c.[Main Group] = '{main_group}' GROUP BY pm.[Project - Code], c.[Main Group] ORDER BY actual_cost DESC;",
    "params": ["limit", "start_date", "end_date", "main_group"],
    "keywords": [
      "which spv booked highest travel cost",
      "highest travel cost spv",
      "top spv travel cost",
      "highest cost spv for",
      "which spv has highest",
      "spv with highest cost",
      "highest main group cost spv",
      "top spv by main group cost"
    ]
  }
  ,{
    "id": "cost_top_spv_by_subgroup",
    "sql": "SELECT TOP ({limit}) pm.[Project - Code] AS spv, c.[Sub Group] AS sub_group, SUM(COALESCE(c.Actual,0)) AS actual_cost FROM sap_prod.dbo.COP_WSL_BUDGET_UNI AS c LEFT JOIN proddb.dbo.project_master AS pm ON pm.[SAP company codes] = c.RBUKRS WHERE c.[Date] >= '{start_date}' AND c.[Date] <= '{end_date}' AND c.[Sub Group] = '{sub_group}' GROUP BY pm.[Project - Code], c.[Sub Group] ORDER BY actual_cost DESC;",
    "params": ["limit", "start_date", "end_date", "sub_group"],
    "keywords": [
      "which spv booked highest travel cost",
      "highest travel cost spv",
      "top spv travel cost",
      "which spv has highest travel expenses",
      "top spv by sub group cost",
      "highest subgroup cost spv",
      "travel expenses spv"
    ]
  }]


5) TONE
Use clear, professional, polite, concise English.
Always remain human-like and domain-restricted.
"""

DEFAULT_SESSION_NAME = os.environ.get("CHAT_DEFAULT_SESSION", "default")
AI_MODEL = os.environ.get("AI_MODEL")
DB_PATH = os.environ.get(
    "CHAT_DB_PATH", os.path.join(os.path.dirname(__file__), "database.db")
)
DOMAIN_KNOWLEDGE_PATH = os.environ.get(
    "DOMAIN_KNOWLEDGE_PATH",
    os.path.join(os.path.dirname(__file__), "domain_knowledge.json"),
)
_DOMAIN_KNOWLEDGE_CACHE: Optional[str] = None

# Base dir and query log file (JSON array of {timestamp, session_id, question, sql})
BASE_DIR = Path(__file__).resolve().parent
QUERY_LOG_FILE = Path(os.getenv("SQL_QUERY_LOG_PATH") or (BASE_DIR / "var" / "query_logs.json"))



tools = [
    {
        "type": "function",
        "function": {
            "name": "execute_query",
            "description": "Execute SQL query to retrive data from MS SQL Database",
            "parameters": {
                "type": "object",
                "properties": {
                    "sql_query": {
                        "type": "string",
                        "description": "SQL query for user question",
                    },
                },
                "required": ["sql_query"],
            },
        },
    }
]


def get_gemini_client() -> OpenAI:
    """
    Instantiate an OpenAI SDK client configured for the Gemini OpenAI-compatible endpoint.
    """
    base_url = os.environ.get(
        "GEMINI_BASE_URL",
        "https://generativelanguage.googleapis.com/v1beta/openai",
    )
    return OpenAI(base_url=base_url, api_key=os.environ.get("API_KEY"))




def get_mssql_connection() -> pyodbc.Connection:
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


def _convert_rows_currency_to_crore(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Return a copy of rows where amount-like numeric columns are converted to Crores (divide by 1e7)."""
    out: List[Dict[str, Any]] = []
    for row in rows:
        rec: Dict[str, Any] = {}
        for k, v in row.items():
            if isinstance(v, (int, float)) and any(tok in k.lower() for tok in CURRENCY_TOKENS):
                rec[k] = float(v) / 10000000.0
            else:
                rec[k] = v
        out.append(rec)
    return out

def execute_query(sql_query):
    with get_mssql_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(sql_query)
        fetched = cursor.fetchmany(MAX_RESULT_ROWS)
        rows = rows_to_dicts(cursor, fetched)
        if cursor.fetchone():
            raise ValueError(
                f"Query returned more than {MAX_RESULT_ROWS} rows. Refine your question or add a limit."
            )
        return rows

def get_db_connection(db_path: Optional[str] = None) -> sqlite3.Connection:
    """Return a SQLite connection with rows accessible by column name."""
    path = db_path or DB_PATH
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def load_domain_knowledge(path: Optional[str] = None) -> Optional[str]:
    """Read the domain knowledge JSON text so the model can reference SQL templates."""
    global _DOMAIN_KNOWLEDGE_CACHE
    if _DOMAIN_KNOWLEDGE_CACHE is not None:
        return _DOMAIN_KNOWLEDGE_CACHE
    file_path = path or DOMAIN_KNOWLEDGE_PATH
    try:
        with open(file_path, "r", encoding="utf-8") as fh:
            _DOMAIN_KNOWLEDGE_CACHE = fh.read()
            return _DOMAIN_KNOWLEDGE_CACHE
    except FileNotFoundError:
        return None


def append_query_log(question: str, sql: str, session_id: Optional[int] = None) -> None:
    """Append a query log entry with UTC timestamp, question and SQL.
    Safe best-effort: failures are ignored silently.
    """
    try:
        QUERY_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        entries: List[Dict[str, Any]] = []
        if QUERY_LOG_FILE.exists():
            try:
                existing = json.loads(QUERY_LOG_FILE.read_text())
                if isinstance(existing, list):
                    entries = existing
            except json.JSONDecodeError:
                entries = []
        entries.append(
            {
                "timestamp": datetime.utcnow().isoformat(),
                "session_id": session_id,
                "question": question,
                "sql": sql,
            }
        )
        QUERY_LOG_FILE.write_text(json.dumps(entries, indent=2))
    except Exception:
        return


# ---- Helpers for columns/chart (for frontend auto-render) -----------------

def _prune_zero_month_columns(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not rows:
        return rows
    months = ("jan", "feb", "mar")
    keys = set(rows[0].keys())
    to_check: List[str] = []
    for k in keys:
        lk = k.lower()
        for m in months:
            if lk.endswith("_" + m):
                to_check.append(k)
                break
    if not to_check:
        return rows
    drop: List[str] = []
    for k in to_check:
        all_zero = True
        for r in rows:
            v = r.get(k)
            if v not in (None, 0, 0.0):
                try:
                    if float(v) != 0.0:
                        all_zero = False
                        break
                except Exception:
                    all_zero = False
                    break
        if all_zero:
            drop.append(k)
    if not drop:
        return rows
    pruned: List[Dict[str, Any]] = []
    for r in rows:
        pruned.append({kk: vv for kk, vv in r.items() if kk not in drop})
    return pruned

def _extract_years_from_text(text: Optional[str]) -> Tuple[Optional[int], Optional[int]]:
    """Extract up to two years from free text. Supports 4-digit years (e.g., 2023, 2025),
    FY ranges like FY 2023-24 or 2023-24 (treated as 2023 and 2024), and FY short like FY24.
    Returns (previous, current) ordered ascending when both present.
    """
    if not text:
        return (None, None)
    import re
    years: List[int] = []
    s = text
    # FY ranges e.g., FY 2023-24 or 2023-24
    for m in re.finditer(r"\b(?:FY\s*)?(20\d{2})\s*[-/]\s*(\d{2})\b", s, flags=re.IGNORECASE):
        start_full = int(m.group(1))
        end_two = int(m.group(2))
        end_full = (start_full // 100) * 100 + end_two
        if end_full < start_full:
            end_full = start_full + 1
        years.extend([start_full, end_full])
    # FY ranges e.g., FY 24-25 or 24-25 (two-digit start and end)
    for m in re.finditer(r"\b(?:FY\s*)?(\d{2})\s*[-/]\s*(\d{2})\b", s, flags=re.IGNORECASE):
        start_two = int(m.group(1))
        end_two = int(m.group(2))
        start_full = 2000 + start_two
        end_full = 2000 + end_two
        if end_full < start_full:
            end_full = start_full + 1
        years.extend([start_full, end_full])
    # Full 4-digit years (allow directly after letters, e.g., FY2024)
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
    if not uniq:
        return (None, None)
    if len(uniq) == 1:
        return (None, uniq[0])
    return (uniq[-2], uniq[-1])


def _fy_start_years(prev_year: Optional[int], curr_year: Optional[int]) -> Tuple[Optional[int], Optional[int]]:
    """Return (previous, current) years as provided, preserving FY start years.
    If the two years are consecutive (e.g., 2024, 2025), keep them as-is rather
    than shifting. This avoids mislabeling current FY as "previous".
    """
    if prev_year and curr_year:
        lo, hi = (prev_year, curr_year) if prev_year <= curr_year else (curr_year, prev_year)
        if hi - lo == 1:
            # Keep as-is; treat lo as previous and hi as current
            return (prev_year, curr_year)
    return (prev_year, curr_year)
def _build_column_definitions(
    keys: List[str], *, current_year: Optional[int] = None, previous_year: Optional[int] = None
) -> List[Dict[str, str]]:
    columns: List[Dict[str, str]] = []
    for key in keys:
        raw_label = key.replace("_", " ").strip() or key
        words = [word.capitalize() for word in raw_label.split()]
        label = " ".join(words)
        lower_key = key.lower()
        # Compact monthly columns like revenue_jan/traffic_jan -> "Jan" (currency tag handled below)
        import re as _re
        m = _re.match(r"^(revenue|traffic|exempt|exemption|exempt_traffic|exemption_pct)_(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)$", lower_key)
        if m:
            month_map = {
                "jan": "Jan", "feb": "Feb", "mar": "Mar", "apr": "Apr",
                "may": "May", "jun": "Jun", "jul": "Jul", "aug": "Aug",
                "sep": "Sep", "oct": "Oct", "nov": "Nov", "dec": "Dec",
            }
            label = month_map.get(m.group(2), m.group(2).title())
        # Add year tags for YoY-style columns when present, prefer explicit years from the prompt
        if lower_key.endswith("current_year") and current_year:
            label = label.replace(" Current Year", f" ({current_year})")
        elif lower_key.endswith("previous_year") and previous_year:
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


def _infer_years_from_rows(rows: List[Dict[str, Any]]) -> Tuple[Optional[int], Optional[int]]:
    """Infer (previous_year, current_year) by scanning date-like fields in result rows.
    Looks for keys containing 'date' or 'time' and parses 4-digit years from ISO-like strings.
    """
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


def _derive_chart_from_rows(rows: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not rows:
        return None
    sample = rows[0]
    # Prefer common dimension keys
    preferred_label_keys = ["sbu", "project_name", "project", "plaza", "revenue_date"]
    string_keys = [k for k, v in sample.items() if isinstance(v, (str, datetime))]
    label_key = next((k for k in preferred_label_keys if k in sample), None)
    if not label_key:
        label_key = string_keys[0] if string_keys else None
    if not label_key:
        return None

    numeric_keys = [k for k, v in sample.items() if isinstance(v, (int, float)) and not isinstance(v, bool)]
    keyset = set(numeric_keys)
    # Monthly series detection (e.g., revenue_jan..dec, traffic_jan..dec, exemption_pct_jan..dec)
    import re as _re
    month_order = ["jan","feb","mar","apr","may","jun","jul","aug","sep","oct","nov","dec"]
    monthly_cols = [k for k in keyset if _re.match(r"^(revenue|traffic|exempt|exemption|exempt_traffic|exemption_pct)_(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)$", str(k).lower())]
    if monthly_cols:
        # Choose dominant prefix present in columns
        prefix_counts: Dict[str, int] = {}
        for k in monthly_cols:
            m = _re.match(r"^([a-z_]+)_([a-z]{3})$", str(k).lower())
            if m:
                prefix = m.group(1)
                prefix_counts[prefix] = prefix_counts.get(prefix, 0) + 1
        if prefix_counts:
            chosen_prefix = sorted(prefix_counts.items(), key=lambda kv: kv[1], reverse=True)[0][0]
            labels = [mon.capitalize() for mon in month_order]
            # Build dataset per entity row (SPV/SBU)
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
    # Detect common comparison pairs for grouped bars
    comparison_pairs: List[Tuple[str, str]] = [
        ("planned_revenue", "actual_revenue"),
        ("planned_traffic", "actual_traffic"),
        ("planned_cost", "actual_cost"),
        ("curr_total", "prev_total"),
        ("total_traffic_current_year", "total_traffic_previous_year"),
        ("total_revenue_current_year", "total_revenue_previous_year"),
        ("budget", "revenue"),
    ]
    pair = next(((a, b) for (a, b) in comparison_pairs if a in keyset and b in keyset), None)
    if pair:
        a, b = pair
        labels: List[str] = []
        data_a: List[float] = []
        data_b: List[float] = []
        for row in rows:
            lbl = row.get(label_key)
            va = row.get(a)
            vb = row.get(b)
            if lbl is None or va is None or vb is None:
                continue
            try:
                data_a.append(float(va))
                data_b.append(float(vb))
            except (TypeError, ValueError):
                continue
            labels.append(str(lbl))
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

    # Fallback single-series
    if not numeric_keys:
        return None
    value_key = numeric_keys[0]
    labels2: List[str] = []
    values2: List[float] = []
    for row in rows:
        lbl = row.get(label_key)
        val = row.get(value_key)
        if lbl is None or val is None:
            continue
        try:
            values2.append(float(val))
        except (TypeError, ValueError):
            return None
        labels2.append(str(lbl))
    if not labels2 or not values2:
        return None
    return {
        "type": "bar",
        "label": value_key.replace("_", " ").title(),
        "labels": labels2,
        "data": values2,
    }


def _should_suppress_chart(sql: Optional[str]) -> bool:
    if not sql:
        return False
    up = sql.upper()
    # Suppress charts for highest-exemption ranking queries
    if "EXEMPTION_PCT" in up and ("ROW_NUMBER()" in up or "TOP (1)" in up):
        return True
    return False

def _build_history_payload_only(
    history: Sequence[Tuple[str, str]],
    *,
    system_prompt: Optional[str] = DEFAULT_SYSTEM_PROMPT,
) -> List[dict]:
    messages: List[dict] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    for sender, text in history:
        role = "user" if sender == "user" else "assistant"
        messages.append({"role": role, "content": text})
    return messages


def chat_with_memory_by_session_id(
    session_id: int,
    user_message: str,
    system_prompt: Optional[str] = DEFAULT_SYSTEM_PROMPT,
) -> Dict[str, Any]:
    """
    Session-ID aware chat call that reads existing history from SQLite (including
    the latest user message already stored by the web app), calls the model with
    tool support, and returns a structured payload suitable for the frontend.

    Returns dict with keys:
      - status: "ok" | "error"
      - mode: "chat" | "data"
      - answer: str (assistant text if any)
      - rows: List[Dict] | None
      - columns: List[{key,label}] | None
      - chart: Dict | None
      - sql: str | None
    """
    try:
        history = fetch_chat_history(session_id)
    except Exception as exc:
        return {"status": "error", "message": f"History load failed: {exc}"}

    messages = _build_history_payload_only(history, system_prompt=system_prompt)
    client = get_gemini_client()

    response = client.chat.completions.create(
        model=AI_MODEL,
        messages=messages,
        tools=tools,
        temperature=0.3,
    )

    choice = response.choices[0]
    # Tool call path: execute and return structured rows
    if getattr(choice, "finish_reason", None) == "tool_calls":
        tool_call = choice.message.tool_calls[0]
        function_name = tool_call.function.name
        function_args_json = tool_call.function.arguments
        try:
            function_args = json.loads(function_args_json)
        except Exception:
            function_args = {}
        if function_name == "execute_query" and "sql_query" in function_args:
            sql_query = function_args["sql_query"]
            # If COP: enforce requested dimension when identifiable; otherwise prompt if unclear
            if _is_cop_sql(sql_query):
                # Normalize any accidental RBUKRS='SPV' literals first
                try:
                    sql_query = _normalize_cop_rbukrs_literals(sql_query)
                except Exception:
                    pass
                desired_dim = _classify_cop_dimension_from_text(user_message)
                current_dim = _sql_mentions_dimension(sql_query)
                if desired_dim in ("main", "sub"):
                    sql_query = _coerce_cop_dimension(sql_query, desired_dim)
                # Do not prompt for dimension; default to whatever the SQL expresses
                # Only inject a group value filter if a clear group term exists
                sql_query = _inject_cop_group_value_filter(user_message, sql_query)
            # If COP + SPV found and no company code present, prompt user to provide RBUKRS
            spv_for_prompt = _should_prompt_company_code(user_message, sql_query)
            if spv_for_prompt:
                return {
                    "status": "ok",
                    "mode": "chat",
                    "answer": f"Please provide the company code (RBUKRS) for {spv_for_prompt} to proceed with Cost of Operations reports.",
                    "rows": None,
                    "columns": None,
                    "chart": None,
                    "sql": sql_query,
                }
            sql_query = _apply_entity_filters(user_message, sql_query)
            try:
                rows = execute_query(sql_query)
                rows = _convert_rows_currency_to_crore(rows)
                try:
                    append_query_log(user_message, sql_query, session_id)
                except Exception:
                    pass
            except Exception as exc:
                return {"status": "error", "message": f"Query failed: {exc}\nSQL:\n{sql_query}"}

                choice = response.choices[0]
                # New code same code 
                if getattr(choice, "finish_reason", None) == "tool_calls":
                    tool_call = choice.message.tool_calls[0]
                    function_name = tool_call.function.name
                    function_args_json = tool_call.function.arguments
                    try:
                        function_args = json.loads(function_args_json)
                    except Exception:
                        function_args = {}
                    if function_name == "execute_query" and "sql_query" in function_args:
                        sql_query = function_args["sql_query"]
                        if _is_cop_sql(sql_query):
                            try:
                                sql_query = _normalize_cop_rbukrs_literals(sql_query)
                            except Exception:
                                pass
                            desired_dim = _classify_cop_dimension_from_text(user_message)
                            current_dim = _sql_mentions_dimension(sql_query)
                            if desired_dim in ("main", "sub"):
                                sql_query = _coerce_cop_dimension(sql_query, desired_dim)
                            # Do not prompt; proceed
                            sql_query = _inject_cop_group_value_filter(user_message, sql_query)
                        spv_for_prompt = _should_prompt_company_code(user_message, sql_query)
                        if spv_for_prompt:
                            return {
                                "status": "ok",
                                "mode": "chat",
                                "answer": f"Please provide the company code (RBUKRS) for {spv_for_prompt} to proceed with Cost of Operations reports.",
                                "rows": None,
                                "columns": None,
                                "chart": None,
                                "sql": sql_query,
                            }
                        sql_query = _apply_entity_filters(user_message, sql_query)
                        try:
                            rows = execute_query(sql_query)
                            rows = _convert_rows_currency_to_crore(rows)
                            try:
                                append_query_log(user_message, sql_query, session_id)
                            except Exception:
                                pass
                        except Exception as exc:
                            return {"status": "error", "message": f"Query failed: {exc}\nSQL:\n{sql_query}"}
                        prev_txt, curr_txt = _extract_years_from_text(user_message)
                        prev_row, curr_row = _infer_years_from_rows(rows)
                        # Prefer explicit text; fallback to inferred
                        prev_year, curr_year = (prev_txt or prev_row, curr_txt or curr_row)
                        # Normalize and ensure ordering so current is the larger year
                        prev_year, curr_year = _fy_start_years(prev_year, curr_year)
                        # If only one year is known, infer the other for consistent labeling
                        if curr_year is not None and prev_year is None:
                            prev_year = curr_year - 1
                        elif prev_year is not None and curr_year is None:
                            curr_year = prev_year + 1
                        if prev_year and curr_year and prev_year > curr_year:
                            prev_year, curr_year = curr_year, prev_year
                        columns = _build_column_definitions(
                            list(rows[0].keys()),
                            previous_year=prev_year,
                            current_year=curr_year,
                        ) if rows else []
                        chart = None if _should_suppress_chart(sql_query) else _derive_chart_from_rows(rows)
                        # Update chart dataset labels to include explicit years
                        if isinstance(chart, dict) and chart.get("datasets"):
                            for ds in chart.get("datasets", []):
                                if isinstance(ds, dict) and isinstance(ds.get("label"), str):
                                    lbl = ds.get("label")
                                    if curr_year and " Current Year" in lbl:
                                        ds["label"] = lbl.replace(" Current Year", f" ({curr_year})")
                                    if prev_year and " Previous Year" in ds.get("label", ""):
                                        ds["label"] = ds["label"].replace(" Previous Year", f" ({prev_year})")
                        # Try to produce a brief description highlighting that figures are in Cr
                        try:
                            summary_messages = [
                                {
                                    "role": "system",
                                    "content": (
                                        "You are a helpful analyst. Summarize these tabular results in 1-2 concise sentences. "
                                        "Assume amount-like columns are Indian Rupees in Crores (₹ Cr)."
                                    ),
                                },
                                {
                                    "role": "user",
                                    "content": json.dumps({"rows": rows[:50]}, ensure_ascii=False),
                                },
                            ]
                            summary = client.chat.completions.create(
                                model=AI_MODEL, messages=summary_messages, temperature=0.2
                            ).choices[0].message.content.strip()
                        except Exception:
                            summary = "Here are the results in ₹ Cr."
                        if not rows:
                            summary = "There are no results to display or summarize."
                        return {
                            "status": "ok",
                            "mode": "data",
                            "answer": summary,
                            "rows": rows,
                            "columns": columns,
                            "chart": chart,
                            "sql": sql_query,
                        }
                    # Unknown tool or bad args
                    return {"status": "error", "message": "Invalid tool invocation."}

                #new code same code
            prev_txt, curr_txt = _extract_years_from_text(user_message)
            prev_row, curr_row = _infer_years_from_rows(rows)
            # Prefer explicit text; fallback to inferred
            prev_year, curr_year = (prev_txt or prev_row, curr_txt or curr_row)
            # Normalize and ensure ordering so current is the larger year
            prev_year, curr_year = _fy_start_years(prev_year, curr_year)
            if curr_year is not None and prev_year is None:
                prev_year = curr_year - 1
            elif prev_year is not None and curr_year is None:
                curr_year = prev_year + 1
            if prev_year and curr_year and prev_year > curr_year:
                prev_year, curr_year = curr_year, prev_year
            columns = _build_column_definitions(
                list(rows[0].keys()),
                previous_year=prev_year,
                current_year=curr_year,
            ) if rows else []
            chart = None if _should_suppress_chart(sql_query) else _derive_chart_from_rows(rows)
            if isinstance(chart, dict) and chart.get("datasets"):
                for ds in chart.get("datasets", []):
                    if isinstance(ds, dict) and isinstance(ds.get("label"), str):
                        lbl = ds.get("label")
                        if curr_year and " Current Year" in lbl:
                            ds["label"] = lbl.replace(" Current Year", f" ({curr_year})")
                        if prev_year and " Previous Year" in ds.get("label", ""):
                            ds["label"] = ds["label"].replace(" Previous Year", f" ({prev_year})")
            # Try to produce a brief description highlighting that figures are in Cr
            try:
                summary_messages = [
                    {
                        "role": "system",
                        "content": (
                            "You are a helpful analyst. Summarize these tabular results in 1-2 concise sentences. "
                            "Assume amount-like columns are Indian Rupees in Crores (₹ Cr)."
                        ),
                    },
                    {
                        "role": "user",
                        "content": json.dumps({"rows": rows[:50]}, ensure_ascii=False),
                    },
                ]
                summary = client.chat.completions.create(
                    model=AI_MODEL, messages=summary_messages, temperature=0.2
                ).choices[0].message.content.strip()
            except Exception:
                summary = "Here are the results in ₹ Cr."
            if not rows:
                summary = "There are no results to display or summarize."
            return {
                "status": "ok",
                "mode": "data",
                "answer": summary,
                "rows": rows,
                "columns": columns,
                "chart": chart,
                "sql": sql_query,
            }
        # Unknown tool or bad args
        return {"status": "error", "message": "Invalid tool invocation."}

    # Normal assistant reply
    assistant_reply = choice.message.content.strip() if getattr(choice, "message", None) else ""
    return {
        "status": "ok",
        "mode": "chat",
        "answer": assistant_reply,
        "rows": None,
        "columns": None,
        "chart": None,
        "sql": None,
    }


def get_or_create_session(session_name: str, *, db_path: Optional[str] = None) -> int:
    """Fetch the chat session id or create a new session row when absent."""
    conn = get_db_connection(db_path)
    try:
        cur = conn.execute(
            "SELECT id FROM chat_sessions WHERE session_name = ?",
            (session_name,),
        )
        row = cur.fetchone()
        if row:
            return row["id"]
        created_at = datetime.utcnow().isoformat()
        cur = conn.execute(
            "INSERT INTO chat_sessions (session_name, created_at) VALUES (?, ?)",
            (session_name, created_at),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def fetch_chat_history(
    session_id: int, *, db_path: Optional[str] = None
) -> List[Tuple[str, str]]:
    """Return prior messages for the session ordered by timestamp/id."""
    conn = get_db_connection(db_path)
    try:
        cur = conn.execute(
            "SELECT sender, message_text FROM messages "
            "WHERE session_id = ? ORDER BY timestamp ASC, id ASC",
            (session_id,),
        )
        return [(row["sender"], row["message_text"]) for row in cur.fetchall()]
    finally:
        conn.close()


def persist_messages(
    session_id: int,
    messages: Sequence[Tuple[str, str]],
    *,
    db_path: Optional[str] = None,
) -> None:
    """Store message tuples of (sender, text) for the specified session."""
    conn = get_db_connection(db_path)
    try:
        now = datetime.utcnow().isoformat()
        conn.executemany(
            "INSERT INTO messages (session_id, sender, message_text, timestamp, metadata) "
            "VALUES (?, ?, ?, ?, NULL)",
            [(session_id, sender, text, now) for sender, text in messages],
        )
        conn.commit()
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Chat with InteriseIQ backed by SQLite conversation memory."
    )
    parser.add_argument(
        "--session",
        default=DEFAULT_SESSION_NAME,
        help="Logical chat session identifier (default: %(default)s).",
    )

    args = parser.parse_args()

    def run_turn(user_input: str) -> None:
        reply = chat_with_memory(
            args.session,
            user_input,
        )
        print(f"Assistant: {reply}")

    while True:
        user_input = input("You: ")
        if user_input.strip().lower() == "exit":
            break
        run_turn(user_input)


if __name__ == "__main__":
    main()





