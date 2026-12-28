# Lighthouse

**A persistent personal-finance agent that runs on your own Mac and stays quiet until something
matters.** Its Telegram bot is called **Sentinel**.

Lighthouse watches market news and prices against your holdings, the sectors and companies inside
your funds, and a stock watchlist. It sends a short morning brief and the occasional alert, and
learns from your 👍 and 👎. You manage your data in a small admin UI that only your Mac can open. It is read-only: it **never** trades, pays,
transfers money, or logs in to a bank or broker, and it does not give investment advice.

> **Status:** the agent, jobs and Telegram bot work and are being tested in shadow mode, where
> alerts are logged but not sent. Starting automatically at boot (launchd) is not built yet.
> Development is paused. The market scout works in manual runs and is off by default.

[Architecture](#architecture) · [Relation to the paper](#relation-to-building-persistent-agents) ·
[Setup](#setup) · [Admin UI](#admin-ui) · [Commands](#commands) · [Privacy](#privacy) · [Known limits](#known-limits)

## Architecture

![Lighthouse architecture: sources are collected and triaged on the Mac, pass limits in code, are written and verified with Claude Haiku, and reach the owner through the Sentinel bot; feedback feeds nightly dreaming, which updates memory; an optional market scout adds findings from public articles](docs/architecture.svg)

Yellow marks where rules are enforced in code; blue marks services outside your Mac;
purple marks the optional scout. Dreaming, the terminal agent and the scout also use Claude Haiku.

1. **Collect.** Headlines are de-duplicated and matched to your holdings, watchlist, watches and
   themes, and to the larger sectors and top companies inside your funds.
2. **Triage.** A small local model labels each match, and fixed rules turn the label into a score
   from 0 to 3. News that only concerns a sector or a company inside a fund scores at most 1, unless
   a whole sector moves sharply or a tax or rule changes. Price moves are checked without a model.
3. **Limit.** Items scoring 2 or 3 become alerts if the daily cap and quiet hours allow it. Only
   critical items (3) bypass those two limits. Everything else worth knowing waits for the brief.
4. **Write and verify.** One Haiku call writes; separate calls check every claim. Code then confirms
   that the quoted evidence really appears in the source. Unproven lines are dropped.
5. **Learn.** Overnight, Lighthouse turns repeated feedback into scoring rules, updates its
   narratives and stores events. It can only *propose* threshold changes; you approve them.

### The market scout (optional)

RSS gives only headlines and summaries. The [market scout](scout/README.md), a small agent built on
LangSmith Managed Agents (beta), opens the public articles that matter and saves passages from them.

- **It never learns what you hold.** It covers every sector, and Lighthouse sends it the same fixed
  requests whatever is in your portfolio. Filtering happens in the main program.
- **It adds evidence, not authority.** Code copies the passages from the page, and lines written from
  them still go through the verifier.
- **It can fail safely.** If it is off or broken, the brief goes out as before.

It splits the work: a ready-made agent platform for public research, and our own code for anything
private. It runs locally with the beta's development server and is not deployed.

**Silence is the normal result.** Most heartbeats end in `HEARTBEAT_OK` and send nothing.

## Relation to *Building Persistent Agents*

Lighthouse is an independent, small-scale implementation of ideas from LangChain's white paper
[*Building Persistent Agents*](https://www.langchain.com/blog/building-persistent-agents) (Sydney
Runkle, Victor Moreira, Harrison Chase and Nathan Drezner, 8 December 2026). It is not affiliated
with LangChain. The paper describes four pillars:

| Pillar | In Lighthouse | Coverage |
|---|---|---|
| **Goal-oriented:** a goal is an ongoing outcome, not one task | The mandate in [`AGENTS.md`](AGENTS.md): never miss a material event, never be bothered by noise. Judged by usefulness, not by number of alerts | Yes; missed events are not measured |
| **Always-on:** event-driven, highly available, proactive | News polling, a 30-minute heartbeat, scheduled jobs, and watches the agent can set for itself | Partly: polling rather than push events, one Mac, no start at boot yet. The optional scout uses Managed Agents schedules |
| **Improves over time:** memory and dreaming | User, agent and read-only organisation memory, consolidated by a nightly [dreaming](DREAMING.md) job | Yes |
| **Multiplayer and multi-surface** | One owner, on Telegram and in the terminal | Deliberately minimal: this is private, personal data |

The paper also looks at agents through three lenses:

| Lens | In Lighthouse |
|---|---|
| **Designed behaviour:** harness and runtime | Deep Agents harness, LangGraph checkpoints for resuming interrupted turns, APScheduler |
| **Observed behaviour:** traces and evals | Optional LangSmith traces with prompts and replies hidden, labelled triage tests, and weekly metrics |
| **Governed behaviour:** limits enforced deterministically | Tool allowlist, alert cap, quiet hours, spending cap, locked rules and a `STOP` file, all in code |

**What Lighthouse adds for finance:** a *cite or drop* verifier, and a split between a local model
that does the routine sorting and a cloud model that is called only when there is something to say.

## Stack

| Layer | Choice |
|---|---|
| Agent | LangChain Deep Agents 0.7, with only six allowlisted tools |
| Durable state | LangGraph SQLite checkpointer; interrupted agent turns can be resumed |
| Local model | Ollama `qwen3:8b` for triage (about 7 GB of RAM); fallback `qwen3:4b` |
| Cloud model | Claude Haiku 5.5 on Amazon Bedrock for writing, verifying and dreaming |
| Event memory | Cognee with embedded SQLite, LanceDB and Ladybug, and `nomic-embed-text` embeddings |
| Rules and preferences | Markdown files in `memories/`, which you can edit |
| Prices and fund contents | `yfinance` (unofficial Yahoo Finance data) |
| Channel | Telegram bot that answers only its owner |
| Market scout | LangSmith Managed Agents (beta), run locally, optional |
| Admin UI | FastAPI and plain HTML, CSS and JavaScript, on 127.0.0.1 only |
| Scheduling | APScheduler |
| Tracing | LangSmith, optional, with inputs and outputs hidden |

Exact versions are in `uv.lock`.

## Schedule

Times are set in `config.yaml` and use its timezone.

| When | Job | Model |
|---|---|---|
| Every 15 min | `news`: collect headlines | none |
| Every 30 min | `heartbeat`: triage news, prices, watches and deadlines | local; Haiku for alerts |
| 07:30, Mon–Fri | market scout, if it is running: read public articles | Haiku |
| 08:30, Mon–Fri | `brief`: morning brief with a sector section | Haiku |
| 10:00, Sunday | `weekly`: allocation drift, watches and metrics | Haiku |
| 10:00, 1st of the month | `monthly`: bills, renewals and SIPs | none |
| 02:00, daily | `dreaming`: learn from feedback, update and prune memory | Haiku and local |

## Setup

You need an Apple Silicon Mac with at least 16 GB of RAM, [uv](https://docs.astral.sh/uv/),
[Ollama](https://ollama.com), an AWS account with access to Claude Haiku on Bedrock, and a
Telegram bot from [@BotFather](https://t.me/BotFather).

1. Install the dependencies and local models:
   ```
   uv sync
   ollama pull qwen3:8b
   ollama pull nomic-embed-text
   ```
2. Keep one local model in memory at a time, then restart Ollama. A Mac restart clears these:
   ```
   launchctl setenv OLLAMA_MAX_LOADED_MODELS 1
   launchctl setenv OLLAMA_KEEP_ALIVE 10m
   ```
3. Run `cp .env.example .env` and fill it in. Use an AWS key that can only call Bedrock, and set an
   AWS budget alarm: Sentinel's own spend cap relies on the estimated prices in `config.yaml`.
4. Check the feeds, themes, timezone and schedules in `config.yaml`. Put anything that reveals your
   holdings in `config.local.yaml`, which is merged over it and ignored by git:
   ```yaml
   aliases:
     EXAMPLMC: ["Examplia Mutual Fund"]   # other names to look for in headlines
   prices:
     symbols:
       EXAMPLMC: 0P0000XXXX.BO            # Yahoo symbol, needed for mutual funds
   ```
5. Run `cp -R templates/memories memories`, then fill in `user/goals.md`, `user/preferences.md` and
   `org/dealing_rules.md`. Leave out balances and account numbers.
6. Run `uv run sentinel web`, open http://127.0.0.1:8765 and add your assets, or import a CSV export.
   It needs a symbol or name, and a market value or a quantity and price. Values can be percentages.
7. Check the setup with `uv run python ops/check_phase1.py`, then start it with `uv run sentinel`.
8. Optional: run `uv run sentinel scout` in another terminal and set `scout: enabled: true` in
   `config.yaml`. See [scout/README.md](scout/README.md).

## Admin UI

`uv run sentinel web` serves five pages: overview, funds and assets, SIPs, watchlist, and goals and
bills. It is separate from the bot, so either can run without the other.

- **Percentages first, then amounts.** Until every asset has a value, the percentages you entered are
  used. After that, weights come from amounts, and assets held in units are revalued before each brief.
- **SIPs are reminders only.** They do not add units; update those yourself or import a new export.
- **There is no login.** The server listens on this Mac only, accepts only local host names, and
  takes changes only from its own pages. Anyone logged in to this Mac can open it while it runs.

## Commands

| Terminal | What it does |
|---|---|
| `uv run sentinel` | Start the bot and scheduler; Ctrl-C stops them |
| `uv run sentinel web` | Start the admin UI |
| `uv run sentinel scout` | Start the optional market scout |
| `uv run sentinel scout now` | Ask the running scout for a scan |
| `uv run sentinel run <job>` | Run one job from the schedule now |
| `uv run sentinel ingest` | Import the CSV files in `data/inbox/` without the admin UI |
| `uv run sentinel ask "<question>"` | One agent turn; its answer is not run through the verifier |
| `uv run sentinel resume` | Finish an agent turn that was interrupted |
| `uv run sentinel status` | Show the same text as `/status` |

In Telegram: `/status`, `/brief`, `/sectors`, `/watchlist`, `/watch <target> <days> <reason>`, `/pause`, `/resume`, `/help`.
Alerts carry four buttons: 👍 useful, 👎 noise, 🔕 mute for 7 days, ❓ explain.

Set `shadow_mode: false` in `config.yaml` to start sending alerts.

## Privacy

| Data | Where it goes |
|---|---|
| Units, amounts, values and SIP amounts | Stay on the Mac, in `data/portfolio.db` |
| Raw CSV exports | Stay on the Mac; files imported in the admin UI are not kept. For unfamiliar layouts, the local model sees only the column names |
| Symbols, names, weights, sector shares, your watchlist, headlines, and the files in `memories/` | Amazon Bedrock |
| Symbols of your assets, watchlist stocks and companies inside your funds | Yahoo Finance |
| Public headlines and articles read by the scout, and its notes on them | Amazon Bedrock; nothing about you is included |
| Briefs and alerts | Telegram |
| Timings, model names and token counts | LangSmith, if a key is set |

A Bedrock model ID starting with `global.` may process requests in any region; use a regional
profile, such as `in.anthropic.claude-haiku-5-5`, to limit that.

Git ignores `.env`, `config.local.yaml`, `memories/`, databases, CSV exports and `holdings.csv`.
Approved threshold changes are written to `config.yaml`, which is tracked.

## Project layout

```
├── AGENTS.md            identity, mandate and hard rules, loaded into the prompt
├── HEARTBEAT.md         triage specification
├── DREAMING.md          nightly consolidation specification
├── CLAUDE.md            build instructions for Claude Code
├── config.yaml          models, schedules, thresholds, feeds, limits
├── config.local.yaml    your holdings' aliases and symbols (git-ignored)
├── docs/                architecture diagram
├── templates/memories/  blank memory files to copy
├── memories/            (git-ignored)
│   ├── user/            your goals, preferences and learned alert taste
│   ├── agent/           narratives, watchlist, lessons and metrics
│   └── org/             your employer's dealing rules; read-only for the agent
├── data/                inbox, holdings, databases (git-ignored)
├── src/sentinel/        the agent's code; the command is also called `sentinel`
│   ├── main.py          command line and long-running process
│   ├── scheduler.py     job runner and cron schedule
│   ├── jobs/            heartbeat, alert, brief, weekly, monthly, dreaming
│   ├── agent.py         Deep Agents agent and tool guard
│   ├── tools.py         the six tools
│   ├── governance.py    limits enforced in code
│   ├── memory.py        Cognee and Markdown memory
│   ├── portfolio.py     assets, amounts and SIPs in a private database
│   ├── sectors.py       what the funds hold, and news that concerns it
│   ├── goals.py         edits the tables in goals.md
│   ├── web/             admin UI
│   ├── scout.py         client for the market scout
│   ├── store.py         queue, triage, watchlist, mutes and feedback in SQLite
│   ├── ingest.py  news.py  prices.py
│   └── models.py  config.py  telegram_bot.py
├── scout/               the market scout, a separate project with its own packages
├── ops/                 live checks that use real models
└── tests/               unit tests; no network or models
```

## Tests

```
uv run pytest                        # unit tests
(cd scout && uv run pytest)          # the scout's own tests
uv run python ops/check_triage.py    # local model against labelled, invented headlines
uv run python ops/check_jobs.py      # every job with real models, in a temporary copy
```

## Known limits

- Triage uses a small local model and sees only headlines and feed summaries, so it can miss or
  misjudge events.
- Events you heard about elsewhere first are not measured.
- Yahoo lists only 8 to 10 companies per fund, so news on smaller positions is not recognised.
- Fund prices can be a few days old, especially around holidays.
- Storing events in Cognee takes about 10 seconds each, so it happens overnight.
- In `data/inbox/`, two CSV exports with identical columns count as versions of one report; only the newest is used.
- Jobs do not run while the Mac is asleep.
- The scout uses a beta package and a development server, and has its own budget on top of the main one.

This is a personal project, not financial advice.
