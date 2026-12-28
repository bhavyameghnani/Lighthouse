# Market scout

A small agent on [LangSmith Managed Agents](https://docs.langchain.com/langsmith/python/managed-deep-agents-overview)
(beta, `managed-deepagents` 0.11.7). Every weekday at 07:30 it reads public market news, opens the
articles that matter and saves passages from them. Lighthouse collects these for its 08:30 brief.

**It knows nothing about the owner.** It covers all 11 sectors in the public `config.yaml`. Lighthouse
sends it the same fixed requests whatever is held, and decides on the Mac which findings matter.

| Managed Agents feature | Used for |
|---|---|
| `define_deep_agent()` in `agent.py` | the agent, its three tools and its limits |
| `define_schedule()` in `schedules/` | the weekday scan |
| `define_memory()` in `memory.py` | notes on ongoing stories |
| `define_identity()` in `identity.py` | required for schedules |

## Enforced in code

- **It cannot misquote.** The model picks paragraph numbers; code copies the text from the page.
- **It cannot browse freely.** It opens articles by ID from the known feeds, and redirects to other
  sites are refused.
- **Limits:** a tool allowlist, 30 model calls per run, a monthly budget and Lighthouse's `STOP` file.

## Run it

From the main project folder:

```
uv run sentinel scout        # start it; Ctrl-C stops it
uv run sentinel scout now    # in another terminal: scan now instead of waiting for 07:30
```

Then set `scout: enabled: true` in `config.yaml` so that Lighthouse uses the findings.

It runs with `mda dev`, on this Mac only and without a LangSmith account. It receives the AWS settings
from `.env` and nothing else. Tests: `cd scout && uv run pytest`.

## Limits of the beta, as of 0.11.7

- `mda dev` fails if the project path contains a space, so Lighthouse runs a copy in
  `~/.lighthouse-scout`. The scout's memory is in there too.
- The local store is lost on restart. Lighthouse copies findings every 15 minutes, and spending is
  kept in `data/scout_spend.json`. Memory survives.
- `mda dev` is a development server. The schedule fires only while it runs and the Mac is awake.
- Deploying with `mda deploy` has not been tried. The limits rely on local files and the client sends
  no API key, so both would need work first.
