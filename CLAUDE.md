# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# Start Streamlit (no local DB needed — vector store is GCP BigQuery)
./start.sh

# Start Streamlit directly
streamlit run src/ui/app.py --server.port 8501 --server.headless true

# Ingest PDFs into BigQuery
python scripts/run_ingestion.py               # all unprocessed PDFs
python scripts/run_ingestion.py --dry-run     # preview only
python scripts/run_ingestion.py --force       # re-ingest all
python scripts/run_ingestion.py --pdf FILE    # single file

# Verify individual modules
python src/core/llm_client.py        # prints active backend + test call
python src/core/bq_client.py         # health check + ensure dataset/table
python src/agent/graph.py            # compiles and prints graph structure

# Syntax check a file
python -m py_compile src/ui/app.py
```

Tests live in `tests/`:

```bash
# Run unit tests (offline; no API keys needed)
pytest tests/ -v

# Run end-to-end benchmark (30 questions, requires LLM API + BigQuery)
python tests/benchmark.py

# Benchmark with RAGAS metrics (faithfulness / relevancy / precision)
pip install -r requirements-dev.txt
python tests/benchmark.py --ragas --ragas-sample 5  # smoke test on 5 queries
python tests/benchmark.py --ragas                   # full RAGAS run (~$1 USD)
```

- `tests/test_contradiction.py` — boilerplate filtering (English + Chinese), evidence verifier (exact + fuzzy), `batch_detect` quarter-pair logic
- `tests/test_llm_client.py` — backend fallback, quota / 429 / 401 / 404 / 503 detection, friendly error messages
- `tests/test_telemetry.py` — token / cost / latency registry, thread-safe accumulation, llm_client integration
- `tests/test_ragas_eval.py` — RAGAS wrapper graceful-degradation paths
- `tests/benchmark.py` — end-to-end agent assertions: contradiction accuracy ≥ 80%, hallucination ≤ 5%, citation ≥ 90%, self-reflection trigger ≥ 30%, promise tracking ≥ 75%, out-of-corpus abstain/off-topic trigger ≥ 90% (`--type outofcorpus`, spec 003 SC-004); `--ragas` adds faithfulness / answer_relevancy / context_precision (LLM-as-judge via GPT-4o)

## Architecture

### Data Flow

```
PDF files (data/raw_pdfs/)
  → smart_parser.py    # pdfplumber for text; LlamaParse fallback for tables
  → chunker.py         # QA-pair splitting / sliding-window / whole-page for tables
  → embedder.py        # gemini-embedding-2 (768-dim, Vertex AI), MRL truncated
  → BigQuery           # table "earnings_data.earnings_calls", cosine distance
                       # columns: company, quarter, section, content, page, embedding

Query (Streamlit UI)
  → LangGraph Agent (7 nodes)
  → BigQuery VECTOR_SEARCH + Cohere Rerank
  → LLM contradiction detection
  → Streamlit display + CSV/PDF export
```

### LangGraph Agent (`src/agent/`)

Seven nodes in `graph.py`, implemented in `nodes.py`, typed via `state.py`:

| Node | Function | Key behaviour |
|---|---|---|
| `classify` | `intent_classifier` | Extracts company/topic/quarters from query (uses UI values directly if set) |
| `decompose` | `query_decomposer` | Breaks query into sub-queries per quarter |
| `route` | `dynamic_tool_router` | Decides which tools to use (RAG / news / stock) |
| `retrieve` | `parallel_retrieval` | Vector search + **coverage sweep** for missing quarters |
| `detect` | `contradiction_detect` | Calls `batch_detect()` + `detect_promises()` |
| `reflect` | `self_reflect` | Scores confidence; loops back to `retrieve` (max 3 iterations) |
| `report` | `report_generator` | Produces final Markdown report |

The conditional edge `reflect → retrieve` (retry) or `reflect → report` (end) is the self-reflection loop. `should_continue` ends the loop when (a) confidence ≥ 0.75, (b) iteration ≥ 3, or (c) `cost_guard_triggered` is set.

### Coverage Sweep (`src/core/retriever.py`)

After the initial top-k retrieval, `parallel_retrieval` calls `get_company_quarters()` (BigQuery `SELECT DISTINCT quarter`) then `retrieve_coverage()` for any quarters missing from the result set. Coverage sweep uses a shared embedding vector and applies a `min_score` gate (default `0.25`, configurable via `COVERAGE_MIN_SCORE` env var; non-float / out-of-range values fall back to default with a warning) to skip quarters with no relevant content.

### Self-Reflection Feedback Loop (`src/agent/nodes.py:self_reflect`)

`self_reflect` builds two complementary retry plans:

1. **Gap-driven** (LLM `gaps` field) — generates topic-specific retry queries; routes to Tavily when the gap mentions news / market / external context, otherwise BigQuery.
2. **Coverage-driven** (`coverage_matrix`) — flags quarters where `chunk_count<2` OR `max_score<0.4` OR `quote_verified=False` as "weak quarters" and emits up to 3 quarter-targeted retry queries with a `target_quarter` field. `parallel_retrieval` honors `target_quarter` by overriding `quarters_filter` for that single retrieval, concentrating retrieval power on the weak quarter.

When the LLM judge gives a low score, both plans run together (gap fill + coverage fill), giving the next iteration material to fix both topic gaps and per-quarter retrieval blind spots. When neither plan produces queries, the original sub_queries are reused unchanged.

### Cost Guard (`src/agent/nodes.py:self_reflect`)

`self_reflect` checks per-query LLM spend against `LLM_BUDGET_USD` (default $0.50). The baseline is captured at `intent_classifier` entry so multi-company parallel runs don't double-count each other's costs. When triggered, `cost_guard_triggered` is written to state — `should_continue` reads this flag and forces `end`, regardless of confidence. `report_generator` displays a notice in the report.

### HyDE Query Expansion (`src/core/retriever.py`)

When `LLM_HYDE_ENABLED=true`, `_maybe_expand()` runs before each `embed_query()` call: an LLM (mode=dev / cheap model) generates a hypothetical earnings-call-style answer in 80–150 Chinese characters, and the retriever embeds the answer instead of the raw query. Improves recall on short queries by aligning the embedding vocabulary with target chunks. LRU-cached by query string (size 128). Adds 1 LLM call per unique query — disabled by default.

### Contradiction Detection (`src/core/contradiction.py`)

`batch_detect(retrieved, topic)` sends sequential quarter-pair comparisons to the LLM (all pairs formed from sorted quarter keys). Each comparison returns structured JSON:
- `stance_change`: 更樂觀 / 維持不變 / 更保守 / 無關
- `has_contradiction`: bool
- `evidence_early` / `evidence_later`: quoted text
- `confidence`: float

`detect_promises(retrieved)` does a separate LLM pass looking for forward guidance and whether it was met.

Boilerplate filtering (two layers):
1. `min_score=0.25` in `retrieve_coverage()` — retrieval gate
2. `ev_a == ev_b` identity check in the UI and `build_stance_series()` — removes repeated legal disclaimers

### LLM Backend (`src/core/llm_client.py`)

Single `chat(prompt, max_tokens, mode)` entrypoint. Four active backends — auto-detect order: `gemini → openai → anthropic → cohere` (free Gemini first, then paid OpenAI / Claude). `mode="dev"` uses cheaper/faster models; `mode="demo"` uses best quality.

Models (per `BACKEND_MODELS`): OpenAI `gpt-6.2-sol` / `gpt-6.1-terra`, Gemini `gemini-3.1-flash-lite`, Anthropic `claude-sonnet-4-6` / `claude-haiku-4-5-20251001`, Cohere `command-r-plus-08-2024` / `command-r7b-12-2024`. Names were verified against live `models.list()` on 2026-05-08 after `gpt-5o` / `gemini-3.0-flash` returned 404. Rerank uses Cohere `rerank-v3.5`.

OpenAI retired `gpt-5` / `gpt-5-mini` on 2026-12-11; the replacements above follow [its deprecations page](https://developers.openai.com/api/docs/deprecations) and have **not** been checked against the live API — run `scripts/probe_llm_models.py` once an OpenAI key works. Google lists `gemini-3.1-flash-lite` (the primary model) for shutdown on 2027-05-07, replacement `gemini-3.5-flash-lite` ([page](https://ai.google.dev/gemini-api/docs/deprecations), dated 2026-10-22).

⚠️ **OpenAI is currently unusable on this account** (2026-07-26): no `gpt-4o` family access, no embedding models, and `insufficient_quota` on the key. `LLM_BACKEND=openai` in `.env` will fail over. Use `gemini` (free tier) or `anthropic` (paid, topped up).

When a backend hits quota / 429 rate limit / 401-403 auth / 404 model-not-found / 503 unavailable, `chat()` prints a friendly Chinese message (e.g. `⚠️  OpenAI (GPT-6.2 Sol) 今日 token / 配額已用完，自動切換下一個後端…`) and falls through to the next backend. Network/timeout errors retry once on the same backend before falling through. Non-transient errors raise immediately.

**Pinned backend (benchmarks):** `pin_backend()` turns the cross-backend fallback off so one run never mixes providers. The first failure is latched, because agent nodes swallow LLM exceptions: later `chat()` calls raise `LLMPinnedBackendError` at once, and `check_pinned_backend()` surfaces it to the caller. `tests/benchmark.py` always pins (`--backend`, else `LLM_BACKEND` / auto-detect), exits 2 on failure and writes no report.

Anthropic returned in 2026-05 (after user top-up) — `LLM_BACKEND=anthropic` selects Claude Sonnet 4.6 for demo mode and Haiku 4.5 for dev. Auto-detect places it after free Gemini so paid credit is only consumed on fallback. Groq is still rejected with a warning.

### Rate Limiting (`src/core/rate_limiter.py`)

Two-layer protection in `app.py`:
1. **Session-based** (existing): `st.session_state["last_run_time"]`, 10s cooldown — bypassable by clearing cookies / opening a new tab.
2. **IP-based** (P1-9): module-level thread-safe in-memory dict keyed on client IP from `X-Forwarded-For` (preferred) or `X-Real-IP`, with 600s TTL eviction. Survives session resets. Single-pod only — for multi-pod deployments, swap the in-memory backend for Redis.

Both layers are checked before enabling the run button. The longer of the two cooldowns wins.

### Telemetry (`src/core/telemetry.py`)

Every `chat()` call records prompt/completion tokens, duration, and an estimated USD cost (via the hardcoded 2026-05 pricing table in `_PRICING`) into a thread-safe singleton registry. Both successful and failed calls are recorded. The Streamlit sidebar polls `telemetry.summary()` and shows session totals; `benchmark.py` calls `telemetry.reset()` between questions to compute per-query token cost. The pricing table is intentionally static — when prices change, edit `_PRICING` directly. A unit test (`tests/test_telemetry.py::TestPricingCoverage`) gates that every `BACKEND_MODELS` entry has a `_PRICING` row, so swapping models without updating pricing fails the offline suite instead of silently zeroing the cost guard.

### RAGAS Evaluation (`src/core/ragas_eval.py`)

Optional dependency. `benchmark.py --ragas` runs LLM-as-judge metrics against retrieved contexts:

- `faithfulness` — does the answer cite from retrieved contexts (hallucination inverse)
- `answer_relevancy` — semantic relevance of answer to query
- `context_precision` — relevance of retrieved chunks to query; uses the **without-reference** variant (`LLMContextPrecisionWithoutReference`), scored against the answer
- `context_recall` — **not computed.** It needs a real reference answer; benchmark only has the test *description*, which produces a meaningless score. Enabling it requires a hand-labelled gold answer set.

Judge and embeddings are explicit, not RAGAS defaults:

| Env var | Default | Purpose |
|---|---|---|
| `RAGAS_JUDGE_PROVIDER` | `openai` | `openai` or `anthropic` |
| `RAGAS_JUDGE_MODEL` | `gpt-6-luna` / `claude-sonnet-4-6` | judge model per provider; scores from different judges are not comparable |
| `RAGAS_TIMEOUT_SEC` | `900` | per-metric timeout (RAGAS default 180s is too short) |
| `RAGAS_MAX_CONTEXTS` | `30` | caps contexts — `context_precision` costs 1 LLM call **per context** |

Embeddings reuse the project's Vertex `gemini-embedding-2` (`answer_relevancy` needs them; the OpenAI account has no embedding access). They only compare question↔reverse-generated questions, so they don't grade retrieval.

**Interpreting the scores:** `context_precision` assumes single-answer QA — "was each chunk needed to answer?" Contradiction detection deliberately retrieves broad cross-quarter context (the coverage sweep exists to do exactly that), which this metric penalises by construction. Expect it to read low even on a healthy pipeline; `faithfulness` is the metric that maps to the benchmark's 幻覺率 target. Also verify rerank is actually alive before quoting retrieval numbers: `rerank()` degrades to raw vector ordering on any Cohere failure and prints only a single warning line, so retrieval quality can collapse silently. A Cohere **Trial key is capped at 1000 calls/month** and one 20-question benchmark burns 100+ rerank calls — once exhausted, every call 429s and `context_precision` measures a pipeline with reranking switched off. Grep the run log for `Cohere rerank 失敗` before trusting any retrieval metric.

The wrapper degrades gracefully: missing package, unusable API key, or empty contexts all return `{}` instead of raising. **That silence is a hazard** — a broken judge, a timeout, or a shape mismatch also surface as `ragas_aggregate: None` rather than an error. When scores go missing, check the log for `[RAGAS] ⚠` lines before assuming the model scored badly.

### BigQuery Client (`src/core/bq_client.py`)

Singleton via `lru_cache`. Credentials resolve in two steps: if `st.secrets["gcp_service_account"]` exists (Streamlit Cloud — no ADC there), service-account credentials are built from it; otherwise Application Default Credentials (local dev, Cloud Run, Compute Engine). Project ID resolves as `GOOGLE_CLOUD_PROJECT` env → `project_id` inside the SA secret → `"earningswatch-demo"`, so the client and `get_table_path()` always agree. This is the one sanctioned core-layer soft-import of `streamlit` (guarded; degrades to ADC). All modules must import via `get_bq_client()` — never instantiate `bigquery.Client` directly. Table path: `{project}.earnings_data.earnings_calls`.

### Secrets Management (`src/core/secrets.py`)

`get_secret(name)` resolves API keys in order:
1. If `GCP_SECRET_PROJECT` is set and `google-cloud-secret-manager` is available → GCP Secret Manager
2. Otherwise → `os.environ` / `.env`

`bridge_to_env(name)` fetches a key from Secret Manager and writes it to `os.environ`, used at startup in `app.py` for keys that LangChain reads directly from env (e.g. `LANGSMITH_API_KEY`).

`bridge_streamlit_secrets_to_env()` mirrors top-level *string* secrets from `st.secrets` into `os.environ` (Streamlit Cloud never exposes secrets as env vars). Called once in `app.py` right after `load_dotenv`, before any `src.core` import. Never overwrites existing env vars; missing `secrets.toml` is a silent no-op; a malformed one prints a warning instead of crashing the boot. TOML tables and unquoted numbers are skipped — secrets must be quoted strings (see `.streamlit/secrets.toml.example`).

### Streamlit UI (`src/ui/app.py`)

`app.py` is a thin shell: page config, sidebar, agent dispatch. Rendering lives in `src/ui/views/single.py` and `src/ui/views/multi.py`.

**UIState pattern** (`src/ui/state.py`) — all session fields declared in a single `@dataclass`; `UIState.get()` returns (or creates) the singleton instance stored in `st.session_state["_ui_state"]`. Avoids string-key typos (AttributeError instead of silent `None`).

Key fields:
- `mode` — `"single"` or `"multi"`
- `result` / `meta` — single-company agent output + UI params
- `multi_results` / `multi_companies` / `multi_topic` — multi-company parallel results
- `single_pdf_bytes` / `multi_pdf_bytes` — cached export bytes

**Fragment pattern** — `@st.fragment` is applied to trend chart radio buttons so clicking them only re-runs the chart block, not the full page (prevents tab reset).

Multi-company mode: `run_multi_company()` in `src/core/comparison.py` uses `ThreadPoolExecutor(max_workers=2)` to run agents in parallel.

### Chart (`src/ui/chart.py`)

`build_stance_series(contradictions)` groups by `quarter_b`, takes the most significant non-zero delta per quarter, and includes "無關" quarters as `delta=0` (so the full timeline is visible). Rendered via `chart_to_scrollable_html()` which wraps the Plotly figure in `overflow-x: auto` for wide charts.

### Export (`src/ui/export.py`)

- CSV: `utf-8-sig` encoding (BOM for Excel compatibility)
- PDF: `fpdf2` with a CJK-font cascade resolved at export time by `_resolve_cjk_font()` — first match wins:
  1. **macOS** — `/System/Library/Fonts/STHeiti {Light,Medium}.ttc` (preinstalled)
  2. **Debian/Ubuntu** — `/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc` (or `NotoSerifCJK`/`truetype` paths)
  3. **Linux 萬用後備** — `/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc`, `/usr/share/fonts/truetype/arphic/uming.ttc`
  - Streamlit Cloud / Linux deploy: install `fonts-noto-cjk` via `packages.txt` to satisfy step 2.
  - If nothing matches, `to_pdf_*()` raises `RuntimeError` with a remediation message rather than emitting unreadable boxes.
- Emoji are replaced with ASCII via `_strip_emoji()` before writing because STHeiti / Noto don't ship full emoji glyph coverage.

## Environment Variables

Required in `.env` (or GCP Secret Manager when `GCP_SECRET_PROJECT` is set):

```
# GCP (required for BigQuery + Vertex AI embedding)
GOOGLE_CLOUD_PROJECT=earningswatch-demo   # GCP project ID

# At least one LLM key (active backends: gemini / openai / anthropic / cohere)
GEMINI_API_KEY=...       # Gemini 2.5 Flash (large free tier) ★ primary
OPENAI_API_KEY=...       # GPT-6.2 Sol / GPT-6.1 Terra
ANTHROPIC_API_KEY=...    # Claude Sonnet 4.6 / Haiku 4.5 (paid)
COHERE_API_KEY=...       # Command R+ (also used for Rerank)

# Optional
LLM_BACKEND=gemini       # force a specific backend
GCP_SECRET_PROJECT=...   # GCP project for Secret Manager (omit to use .env)
LLAMA_CLOUD_API_KEY=...  # enables LlamaParse for table-heavy PDFs
COVERAGE_MIN_SCORE=0.25  # coverage sweep cosine-similarity gate; non-float / out-of-range → fallback to 0.25 with warning
LLM_HYDE_ENABLED=false   # set true to enable HyDE query expansion
LLM_BUDGET_USD=0.50      # per-query LLM spend cap (USD)
COHERE_MAX_RPM=10        # Cohere rerank sliding-window throttle (Trial key = 10); 0 disables; non-integer → fallback to 10 with warning
RAGAS_JUDGE_PROVIDER=openai   # RAGAS judge: openai | anthropic
RAGAS_JUDGE_MODEL=            # override judge model (default per provider)
RAGAS_TIMEOUT_SEC=900         # RAGAS per-metric timeout
RAGAS_MAX_CONTEXTS=30         # cap contexts sent to RAGAS (cost bound)
LLM_REASONING_EFFORT=low      # reasoning_effort for gpt-5* / gpt-6* models; GPT-6 rejects "minimal", which is sent as "low"
LLM_REASONING_HEADROOM_TOKENS=2000  # extra max_completion_tokens for reasoning, so it cannot starve the output
```

## PDF Ingestion Filename Conventions

Two formats are recognised by `run_ingestion.py`:
- **MOPS format**: `{4-digit stock code}{YYYYMMDD}{M|E}{3-digit seq}.pdf` — e.g. `233020260115M001.pdf`
- **English transcript**: `TSMC {Q}{2-digit year} Transcript{suffix}.pdf` — e.g. `TSMC 4Q25 Transcript.pdf`

Place PDFs in `data/raw_pdfs/`. Processed state is tracked in `data/processed/ingestion_log.json`.

## 程式規範對應

### a. 程式架構合理性

層次分明的三層架構，各層職責單一、不互相滲透：

| 層 | 目錄 | 職責 |
|---|---|---|
| UI 層 | `src/ui/` | Streamlit 頁面、圖表、匯出；不含任何業務邏輯 |
| Agent 層 | `src/agent/` | LangGraph 7 節點；orchestration only，不直接呼叫 BigQuery |
| Core 層 | `src/core/` | LLM client、BigQuery client、retriever、矛盾偵測；可獨立測試 |

關鍵設計決策：
- `get_bq_client()` 單例（`lru_cache`）→ 全域只有一個連線，避免資源浪費
- `AgentState` TypedDict → 節點間傳遞有型別約束，IDE 可做靜態檢查
- `@st.fragment` → UI re-render 隔離，radio 按鈕不觸發全頁重繪

### b. 程式容錯與防呆

| 位置 | 機制 | 說明 |
|---|---|---|
| `contradiction.py` `_extract_json()` | 三層 JSON parse fallback | 直接 parse → markdown fence → greedy `{}` → 降級回傳 confidence=0 |
| `contradiction.py` `batch_detect()` | 每組季度對獨立 try/except | 單一 LLM 呼叫失敗不中止整批偵測 |
| `contradiction.py` `batch_detect()` | content 空值檢查 | 兩季任一無內容 → `print` 警告後 `continue`，不進入 LLM 呼叫 |
| `contradiction.py` `detect_contradiction()` | `isinstance` 型別驗證 | 傳入非 dict 時 raise ValueError，快速暴露呼叫方錯誤 |
| `nodes.py` `parallel_retrieval()` | `as_completed` + try/except | Tavily / yfinance 個別失敗不影響 RAG 結果 |
| `app.py` Agent 執行 | try/except + Demo 快取 fallback | Agent 失敗時嘗試載入快取，保底顯示結果 |
| `quarters.py` `get_available_quarters()` | BigQuery SELECT DISTINCT → hardcoded fallback | BQ 連線失敗時仍能顯示預設季度列表 |
| `retriever.py` `retrieve_coverage()` | `min_score=0.25` gate | 向量相似度不足的季度不強行補充，避免雜訊 |

### c. 程式效率

| 機制 | 實作位置 | 說明 |
|---|---|---|
| **並行 I/O** | `nodes.py` `parallel_retrieval()` | `ThreadPoolExecutor(max_workers=8)`：RAG + Tavily + yfinance 三路同時發出 |
| **並行分析** | `comparison.py` `run_multi_company()` | `ThreadPoolExecutor(max_workers=2)`：多公司 Agent 同時執行 |
| **BigQuery SELECT DISTINCT** | `quarters.py` `get_available_quarters()` | 單次 SQL 查詢取所有唯一季度值，BQ 失敗才降級 hardcoded list |
| **PDF bytes 快取** | `UIState.pdf_cache_key` | PDF 僅在結果改變時重新生成，以 `{mode}_{company}_{topic}` 為 key |
| **Streamlit 函數快取** | `quarters.py` `@st.cache_data(ttl=300)` | 季度列表快取 5 分鐘，不每次重查 BigQuery |
| **LLM token 截斷** | `contradiction.py` `_MAX_CONTENT=2000` | 每季內容上限 2000 字，防止 prompt 過長導致 API 超時或費用暴增 |
| **Coverage sweep 門檻** | `retriever.py` `min_score=0.25` | 相似度過低的季度直接跳過，不浪費 LLM 呼叫 |

### d. 適當註解

本專案註解原則：
- **模組開頭 docstring**：說明模組職責、設計決策（`why`）、不說 `what`（程式碼本身就是 `what`）
- **函數 docstring**：Args / Returns 型別、容錯行為、副作用
- **行內注釋**：標示安全標籤 `[f]`、容錯標籤 `[b]`、效能標籤 `[c]`，方便 code review 快速定位
- **TODO/FIXME 禁用**：已知技術債以 GitHub Issue 追蹤，不散落在程式碼中

安全相關注釋統一標記為 `# [f]`，例如：
```python
# [f] 對任意值套用 html.escape，防止 XSS
return html.escape(str(val)) if val is not None else ""
```

### e. 能解釋每一行程式碼

關鍵設計選擇說明：

**為何用 LLM 做矛盾偵測而非規則？**
「需求強勁」→「庫存調整」的語氣轉變需要語境理解，if/else 規則無法處理細微措辭變化。LLM 回傳 structured JSON（含 `confidence`），讓 Self-Reflection 可量化評估。

**為何 `batch_detect` 只比相鄰季度而非全組合？**
N 季有 N*(N-1)/2 組合，10 季 = 45 次 LLM 呼叫。相鄰比對（N-1 次）在偵測「趨勢轉變」上已足夠，且 cost 線性而非平方。

**為何 `agent.stream()` 而非 `agent.invoke()`？**
`stream_mode="updates"` 讓每個節點完成後立即推送 state diff 到 UI，使用者能即時看到 Agent 進度，不需等到全部完成。

**為何 `operator.add` 在 `steps_log`？**
LangGraph 預設後節點的 state key 會覆蓋前節點。`Annotated[list, operator.add]` 改為累加語意，每個節點的 log 都能保留，不互相覆蓋。

**為何遷移至 BigQuery 而非繼續使用 Qdrant？**
BigQuery Vector Search 讓整個檢索層 serverless 化：無需本機 Docker 容器、免管理向量索引、直接享 GCP IAM 存取控制、與 GCP Secret Manager / Cloud Run 整合零額外設定。

### f. 高安全性

| 威脅 | 防禦措施 | 實作位置 |
|---|---|---|
| **XSS（跨站腳本）** | 所有 LLM 輸出插入 HTML 前統一 `html.escape()` | `app.py` `_sanitize_str()` + `[f]` 標記 |
| **Prompt Injection** | 使用者輸入截斷至 500 字 + 移除 HTML 標籤 | `app.py` `run_btn` 區塊 |
| **API 濫用 / DoS** | Rate limiting：兩次查詢間最短 10 秒冷卻 | `app.py` `_COOLDOWN_SEC = 10` |
| **非法參數注入** | 公司 / 主題白名單驗證（即使 Streamlit widget 被繞過） | `app.py` `if company not in COMPANIES` |
| **Token 爆炸攻擊** | LLM prompt 內容截斷（每季 2000 字上限） | `contradiction.py` `_MAX_CONTENT` |
| **BigQuery SQL injection** | 公司名稱只能從 COMPANIES 列表取得；SQL 使用 parameterized query | `quarters.py` + 白名單驗證 |
| **API key 洩漏** | GCP Secret Manager 整合；LLM 錯誤訊息脫敏（不回傳 raw HTTP body） | `secrets.py` + `llm_client.py` |
| **投資建議責任** | UI 明顯標示「不提供選股建議」+ 頁腳免責聲明 | `app.py` sidebar + footer |
