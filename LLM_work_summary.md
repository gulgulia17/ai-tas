# LLM Training & Integration – Work Summary

## 1. Project Context
- Goal: enable business users to query toll analytics (traffic, revenue, exemptions, costs) through natural language prompts answered by an LLM-backed SQL assistant.
- Source systems: Microsoft SQL Server schemas (`proddb`, `sap_prod`, `msdb`, etc.) exposed through ODBC.
- Current status: data preparation and orchestration layers are in place; the LLM still needs tuning to return consistent SQL/answers for business questions.

## 2. Data & Knowledge Preparation
- **Automated schema extraction (`db_schema_extract.py`)**  
  - Connects to MSSQL via ODBC and exports full table/column metadata, primary/foreign keys, and view support.  
  - Generated JSON snapshots such as `schema.json` and `schema_daily_transaction_final.json` and an Excel workbook (`schema_export_20251011_010055.xlsx`) with sheets for tables, columns, relationships, business metrics, synonyms, and golden queries.
- **Domain knowledge pack (`domain_knowledge.json`)**  
  - Curated business metrics with formulas, source tables, column mappings, keywords, and synonyms.  
  - Captures critical KPIs requested by the client, e.g.:
    - `Total Revenue` = `cash + fastag + others + overload + pass_amount – double_penalty`
    - `Net Revenue Variance` = variance vs. budget across actuals/budget tables
    - `Average Daily Traffic` derived from daily transaction aggregates  
  - Defined business dimensions (SPV, Plaza, Vehicle Class) and synonym dictionaries so the LLM can resolve user vocabulary to canonical fields.
- **Golden query catalog**  
  - Example SQL answers for high-value questions (“Top Performing SPVs”, “Daily Traffic Trend”) used to ground the model and validate outputs.

## 3. Retrieval-Augmented Generation (RAG) & Prompting
- **SQL orchestration engine (`sql_rag.py`)**
  - Loads domain knowledge on demand with caching, scores user questions against metrics/synonyms, and prepares the payload sent to the LLM.
  - Handles conversation logic (greetings, out-of-scope filters, clarification prompts) and guards against unsafe SQL by returning fallback responses.
  - Integrates with OpenAI-compatible endpoints (supports Ollama/OpenAI) and enforces row limits, IST timezone, and configurable time windows.
- **Template library (`sql_templates.json`)**
  - >25 natural-language matched templates for recurring analytics (top/bottom SPVs, exemption analysis, YoY traffic, revenue plan vs actual, ETC penetration, etc.).
  - Each template includes phrase triggers, parameter limits, and ready-to-run SQL skeletons to improve reliability and reduce LLM hallucination.
- **Chroma + Vanna setup (`run.py`)**
  - Wrapped `ChromaDB_VectorStore` with `OpenAI_Chat` to provide vector search + text-to-SQL via Vanna.
  - Connected directly to MSSQL using environment-driven ODBC strings to support live querying.

## 4. Application Layer & Tooling
- **Flask web app (`app.py`, templates/**)**
  - User authentication, chat session management, and persistent message storage in `database.db`.
  - Modern chat UI (`templates/chat.html`) with side-by-side session list, clarifying question workflow, tabular answer rendering, and profile management.
- **Configuration & secrets (`config.py`, `.env`)**
  - Centralized environment variables for MSSQL, Ollama/OpenAI endpoints, query limits, and schema paths.
- **Local persistence**
  - SQLite cache (`chroma.sqlite3`, `database.db`) for vector embeddings and chat history, enabling reproducible demos without re-ingesting data.

## 5. Work Completed (Client-Facing Highlights)
- Delivered structured JSON knowledge base covering business metrics and dimensions.
- Exported comprehensive schema documentation for all connected databases, with Excel handover for business review.
- Implemented reusable Python tooling to refresh schema/knowledge dumps on demand.
- Built the RAG + template stack that constrains LLM output and incorporates business formulas.
- Developed an authenticated web interface to showcase the analytics assistant end-to-end.

## 6. Current Blockers
- LLM responses are inconsistent: despite the prepared knowledge/templates, the current model frequently fails to produce acceptable SQL or narratives.
- Root causes under investigation:
  1. Model quality: Ollama-hosted model may not understand the domain prompts; need to test higher-capacity checkpoints.
  2. Prompt alignment: system and user prompts might require tightening to bias toward provided templates.
  3. Template coverage gaps: some user queries fall outside defined phrases, triggering fallback behavior.

## 7. Next Steps Toward Production-Ready Responses
1. Benchmark alternative models (e.g., GPT-4.1, higher-parameter open-source) against a golden-query test set.
2. Expand template `match_phrases` with real user utterances captured during UAT sessions.
3. Add automated linting/validation for generated SQL before execution (schema-aware parsing).
4. Iterate on answer summarization prompt to ensure clear, business-friendly narratives.
5. Schedule working session with client SMEs to validate metric definitions and fill any remaining knowledge gaps.

## 8. Supporting Artifacts
- Source repository: `/Users/cybertiwari/Code/TAS`
- Key files: `domain_knowledge.json`, `sql_templates.json`, `schema_daily_transaction_final.json`, `db_schema_extract.py`, `sql_rag.py`, `app.py`, `run.py`, `templates/chat.html`, `schema_export_20251011_010055.xlsx`
- Environment requirements: see `requirements.txt`

---
*Prepared to demonstrate visible progress on the LLM training and SQL analytics assistant for the client review.* 
