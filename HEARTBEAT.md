# Heartbeat checklist (every 30 minutes, local model)

Run cheaply. Most heartbeats should end with `HEARTBEAT_OK` and no message.
Only escalate to the cloud model when a check passes its threshold.

## 0. Pre-flight
- [ ] If `STOP` exists → exit.
- [ ] If inside quiet hours → triage only, queue anything non-critical for
      the morning brief.
- [ ] Alerts already sent today < daily cap? If not, queue non-critical items.

## 1. New headlines (since last heartbeat)
For each new item matched to a holding, watch or goal theme:
- [ ] De-duplicate against Cognee (same story, different outlet = one event).
- [ ] Skip if the ticker/topic is muted (🔕).
- [ ] Score materiality 0–3:
  - **3 critical** — earnings miss or beat beyond guidance, rating change,
    fraud or regulatory action, dividend cut, M&A, trading halt
  - **2 material** — guidance change, management change, large sector or
    rate move that affects several holdings
  - **1 notable** — worth a line in the morning brief
  - **0 noise** — opinion pieces, rehashes, price-target chatter
- [ ] Adjust the score with `memories/user/alert_feedback.md` (topics the
      owner has repeatedly marked 👎 drop by 1).
- [ ] Score ≥ 2 → escalate: write alert (Haiku) → verify (Haiku) → send.
- [ ] Score 1 → add to brief queue.

## 2. Price moves
- [ ] Any holding moved more than its threshold in `config.yaml`
      (default ±5% daily, ±10% weekly)? → find the cause in headlines;
      if none found, say "no clear cause found" rather than guessing.

## 3. Active watches
- [ ] Check each watch created with `schedule_watch`. Expired → close it
      and note it in the next brief.

## 4. Money admin
- [ ] Any bill, renewal or deadline in `memories/user/goals.md` due within
      7 days and not yet flagged? → add to brief queue (score 2 if ≤ 2 days).

## 5. Org rules
- [ ] Does any queued item involve a security or action covered by
      `memories/org/dealing_rules.md`? → add a plain note to the item.

## 6. Close
- [ ] Log the heartbeat (items seen, scored, escalated) to the trace.
- [ ] Nothing escalated → `HEARTBEAT_OK`.

---
### Editing this file
The agent may propose edits to thresholds or add checks during dreaming.
Proposed edits are written to `memories/agent/lessons.md` with a reason
and applied only after the owner approves them in Telegram.
