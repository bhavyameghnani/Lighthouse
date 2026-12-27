# CLAUDE.md — Build instructions for Sentinel

You (Claude Code) are setting up and building **Sentinel**, a persistent,
read-only personal-finance agent, on the owner's **Mac mini (Apple Silicon,
16 GB RAM)**. Read these files first, in this order, and treat them as the spec:

1. `README.md` — stack, architecture, layout, schedules
2. `AGENTS.md` — the agent's runtime instructions and hard rules
3. `HEARTBEAT.md` — 30-minute triage logic
4. `DREAMING.md` — nightly memory consolidation
5. `config.yaml` — models, schedules, thresholds, governance

Do not change the design in those files without asking the owner. If something
in them is impossible or a library API differs from what they assume, stop,
explain the gap in one short paragraph, and propose the smallest fix.

---

## Working rules for you (Claude Code)

- **Work in phases (below). After each phase: run its checks, show the
  results, and wait for the owner's "go" before the next phase.**
- **Check current docs before using a library.** `deepagents`, `langgraph`,
  `cognee`, `cognee-integration-langgraph`, `langchain-aws` and Ollama change
  often. Look up the installed version's API (`uv pip show`, package source,
  official docs) instead of relying on memory. Pin versions in `pyproject.toml`
  once things work.
- **Secrets:** never write tokens, keys or chat IDs into any tracked file,
  memory file, log or trace. Read them from `.env` (git-ignored) or macOS
  Keychain. Ask the owner to paste secrets into `.env` themselves — do not ask
  them to paste secrets into chat.
- **Never** add tools that trade, pay, transfer, log in to financial sites, or
  submit forms. The tool allowlist in `config.yaml` is enforced in code, not
  just in the prompt.
- **Privacy:** raw CSV statement content goes only to the local Ollama model.
  Only tickers, weights, headlines and summaries go to Bedrock. Strip account
  numbers on ingest.
- **RAM budget:** keep one local chat model loaded at a time. Set
  `OLLAMA_MAX_LOADED_MODELS=1`, `OLLAMA_KEEP_ALIVE=10m`, `num_ctx` 16384.
  If memory pressure shows (Activity Monitor yellow/red, swap growing), switch
  to `qwen3:4b` and tell the owner.
- Use **uv** for Python 3.12. Keep code small, typed, and readable; no
  framework beyond what the stack lists.
- Initialise git; commit at the end of each phase with a clear message.

---

## Target code layout

```
src/sentinel/
├── __init__.py
├── config.py          # load config.yaml + .env; validate; expose typed settings
├── governance.py      # tool allowlist, STOP-file check, daily alert cap,
│                      # quiet hours, Bedrock spend tracking, path guards
├── models.py          # get_local_llm(), get_cloud_llm(), get_embeddings();
│                      # routing by job name from config.models.routing
├── ingest.py          # parse broker CSVs in data/inbox/ → data/holdings.csv
│                      # (ticker, name, weight, asset_class); mask account IDs
├── news.py            # RSS/news polling, normalise, de-dupe by URL + title hash
├── memory.py          # Cognee setup (local Ollama LLM + embeddings, embedded
│                      # stores) + helpers to read/write memories/*.md with
│                      # scope guards (org/ read-only)
├── tools.py           # agent tools: fetch_news, read_holdings, search_memory,
│                      # write_memory, schedule_watch, send_telegram
├── agent.py           # Deep Agents agent: system prompt = AGENTS.md + memory
│                      # files; SQLite checkpointer at data/sentinel.db;
│                      # verifier subagent
├── jobs/
│   ├── heartbeat.py   # implements HEARTBEAT.md (local model)
│   ├── brief.py       # morning brief (cloud model)
│   ├── alert.py       # write → verify → send pipeline
│   ├── weekly.py      # drift + goals + metrics review
│   ├── monthly.py     # money-admin review
│   └── dreaming.py    # implements DREAMING.md (cloud model)
├── telegram_bot.py    # owner-only bot; inline buttons 👍 👎 🔕 ❓;
│                      # stores feedback with alert_id; /status /pause /watch
├── scheduler.py       # APScheduler jobs from config.schedules (timezone aware)
└── main.py            # entry point: start bot + scheduler; graceful shutdown
tests/                 # pytest; mock LLMs and network
ops/com.sentinel.agent.plist   # launchd job
.env.example
```

Feedback and alert records go in a small SQLite table (`data/sentinel.db`,
separate tables from the checkpointer): `alerts(id, ts, ticker, topic, score,
text, sources, verifier_ok)` and `feedback(alert_id, ts, signal)`.

---

## Phases

### Phase 0 — Environment check
- Confirm macOS, Apple Silicon, RAM, Python 3.12, Homebrew, uv, Ollama.
- Install what's missing (ask before installing system packages).
- `ollama pull qwen3:8b` and `ollama pull nomic-embed-text`; run a one-line
  tool-calling smoke test against qwen3:8b.
- Create `pyproject.toml`, `.gitignore` (include `.env`, `data/*.db`,
  `data/inbox/`, `.cognee*`, `__pycache__`), `.env.example` with:
  `AWS_PROFILE`, `AWS_REGION`, `BEDROCK_MODEL_ID`, `TELEGRAM_BOT_TOKEN`,
  `TELEGRAM_CHAT_ID`, `LANGSMITH_API_KEY`, `LANGSMITH_PROJECT=sentinel`.
- **Check:** `ollama list` shows both models; smoke test returns a tool call.

### Phase 1 — Config, governance, models
- `config.py`, `governance.py`, `models.py`.
- Bedrock via `langchain-aws` (`ChatBedrockConverse`). Verify the chosen
  inference profile supports structured output; if not, tell the owner and
  suggest the global profile.
- LangSmith tracing on, with inputs and outputs hidden (use the current
  LangSmith env var / client option for hiding — check the docs).
- **Check:** unit tests for allowlist, STOP file, quiet hours, alert cap,
  org/ write block; a live "hello" to both local and cloud models.

### Phase 2 — Memory
- `memory.py`: configure Cognee for local Ollama LLM + `nomic-embed-text`
  embeddings and its embedded default stores (no extra servers). Use
  `cognee-integration-langgraph` tools if they fit the installed version.
- File-memory helpers with scope rules: `user/` and `agent/` writable,
  `org/` read-only (raise on write).
- **Check:** add 3 sample events → search returns them; write to `org/` fails.

### Phase 3 — Data in
- `ingest.py`: ask the owner for one sample CSV export (they place it in
  `data/inbox/`; you inspect columns locally). Build a mapper; mask account
  identifiers; output `data/holdings.csv`.
- `news.py`: RSS polling via feedparser; match items to holdings by ticker,
  company name and aliases; de-dupe.
- **Check:** holdings.csv has no account numbers; a news poll prints matched
  items for at least one holding.

### Phase 4 — Agent + tools
- `tools.py` and `agent.py` with Deep Agents. System prompt = `AGENTS.md` +
  current `memories/user/*` + `memories/agent/*` + `memories/org/*`.
- SQLite checkpointer at `data/sentinel.db`.
- Verifier as a separate subagent/call that checks each claim against the
  fetched source text and drops unmatched claims.
- **Check:** run one agent turn end-to-end in the terminal; kill the process
  mid-run, restart, confirm it resumes from the checkpoint.

### Phase 5 — Jobs
- Implement heartbeat, alert pipeline, brief, weekly, monthly, dreaming
  exactly per the MD specs. Heartbeat must usually end `HEARTBEAT_OK` with no
  message.
- Each job runnable on demand: `uv run sentinel run <job>`.
- **Check:** run each job once manually with live data; show outputs.

### Phase 6 — Telegram + scheduler
- Owner-only bot (reject any other chat ID). Inline feedback buttons write
  to the feedback table. Commands: `/status`, `/pause`, `/resume`,
  `/watch <target> <days> <reason>`, `/brief`.
- APScheduler jobs from `config.schedules` in the configured timezone.
- **Check:** owner receives a test brief; tapping 👍 records feedback;
  `/pause` creates the STOP file and halts runs.

### Phase 7 — Always-on
- `ops/com.sentinel.agent.plist` (RunAtLoad, KeepAlive, logs to
  `~/Library/Logs/sentinel/`). Install to `~/Library/LaunchAgents/` only
  after the owner approves.
- Recommend: macOS Energy settings → prevent automatic sleep; start after
  power failure.
- **Check:** reboot test (owner-run) → agent back online and sends `/status`.

### Phase 8 — Shadow week
- Config flag `shadow_mode: true` for 7 days: briefs only, alerts logged but
  not sent. At the end, show the owner what would have been sent with scores,
  and propose threshold tweaks.

---

## Definition of done
- Runs unattended on boot; survives restart mid-run.
- Morning brief arrives on schedule; heartbeats are mostly silent.
- Every alert has sources and passed the verifier.
- Feedback taps change scoring after dreaming (show a before/after).
- No secrets, account numbers or balances in git, memory files, Cognee or
  traces (run a grep check and show it).
- `tests/` pass; `README.md` updated with real run commands and pinned
  versions.
