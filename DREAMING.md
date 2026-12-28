# Dreaming — nightly memory consolidation (02:00, Haiku)

The white paper defines dreaming as a scheduled background run that reads
recent traces, updates memory, and prunes stale or contradictory entries.
This is where Sentinel gets better over time.

## Inputs
- Last 24 h of traces (heartbeats, alerts, briefs, verifier results)
- All feedback taps (👍 👎 🔕 ❓) with their alert IDs
- Current `memories/user/`, `memories/agent/`, Cognee graph

## Steps

### 1. Learn from feedback → `memories/user/alert_feedback.md`
- For each 👍/👎, record: topic, ticker, materiality score given, event type.
- Look for patterns over the last 30 days, for example "owner marks
  price-target changes 👎 4 of 5 times" → write a rule:
  `- [learned 2027-01-14] Price-target changes: score −1 (4/5 👎)`
- A rule needs at least 3 consistent signals. One tap is not a pattern.

### 2. Update security narratives → `memories/agent/security_narratives.md`
- For each holding with new events, rewrite its 3–5 line narrative:
  what the story is now, what changed this week, what to watch next.
- Keep the event count per quarter ("3rd downgrade this quarter").

### 3. Consolidate into Cognee
- Add the day's verified events; merge duplicates; link events to
  securities, themes and goals.
- Run Cognee's graph enrichment so related events connect.

### 4. Prune
- Remove narrative lines older than 90 days that later events contradict.
- Expire 🔕 mutes past 7 days.
- Drop `watchlist.md` items (not the owner's stock watchlist) with no events
  and no owner interest in 60 days (note them in `lessons.md` first).

### 5. Lessons → `memories/agent/lessons.md`
- What went wrong today (missed event, false alarm, verifier rejection)
  and one proposed fix.
- Threshold or `HEARTBEAT.md` changes are **proposals only**; send them
  to the owner in the next morning brief for approval.

### 6. Metrics
- Update rolling 7-day and 30-day usefulness rate, noise rate and missed
  events; include them in the Sunday review.

## Guardrails
- Never write to `memories/org/`.
- Never store account numbers, balances or raw statement lines in
  memory files or Cognee; store holdings by ticker and weight only.
- Keep each memory file under ~300 lines; summarise older entries.
