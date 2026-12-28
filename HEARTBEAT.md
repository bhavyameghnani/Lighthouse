# Heartbeat checklist (every 30 minutes, local model)

Run cheaply. Most heartbeats should end with `HEARTBEAT_OK` and no message.
Only escalate to the cloud model when a check passes its threshold.

## 0. Pre-flight
- [ ] If `STOP` exists → exit.
- [ ] If inside quiet hours → triage only, queue anything non-critical for
      the morning brief.
- [ ] Alerts already sent today < daily cap? If not, queue non-critical items.

## 1. New headlines (since last heartbeat)
For each new item matched to a holding, watchlist stock, watch, goal theme,
followed sector, or company inside a fund (direct matches first):
- [ ] De-duplicate against Cognee (same story, different outlet = one event).
- [ ] Skip if the ticker/topic is muted (🔕).
- [ ] Score materiality 0–3:
  - **3 critical** — earnings miss or beat beyond guidance, rating change,
    fraud or regulatory action, dividend cut, M&A, trading halt
  - **2 material** — guidance change, management change, large sector or
    rate move that affects several holdings
  - **1 notable** — worth a line in the morning brief
  - **0 noise** — opinion pieces, rehashes, price-target chatter
- [ ] Limit the score by how closely the item concerns the owner:
  - Not held (watchlist, watch or theme): at most 2.
  - Only a sector or a company inside a fund: at most 1. A sector move of
    about 2% or more, or a tax or rule change for a sector, may score 2.
  - Only sectors at or above `sector_min_pct` of the portfolio are followed.
  - "Large move" needs a figure or a clear word (crash, plunge) in the headline.
- [ ] Adjust the score with `memories/user/alert_feedback.md` (topics the
      owner has repeatedly marked 👎 drop by 1).
- [ ] Score ≥ 2 → escalate: write alert (Haiku) → verify (Haiku) → send.
- [ ] Score 1 → add to brief queue; sector and company news goes to its own
      "Sector watch" section.

## 2. Price moves
- [ ] Any holding or watchlist stock moved more than its threshold in `config.yaml`
      (default ±5% daily, ±10% weekly)? → find the cause in headlines;
      if none found, say "no clear cause found" rather than guessing.

## 3. Active watches
- [ ] The owner's stock watchlist has no end date; only the owner changes it.
- [ ] Check each watch created with `schedule_watch`. Expired → close it
      and note it in the next brief.

## 4. Money admin
- [ ] Any bill, renewal or deadline in `memories/user/goals.md` due within
      7 days and not yet flagged? → add to brief queue (score 2 if ≤ 2 days).
- [ ] Any SIP due within 3 days? → add to brief queue: fund and date, never
      the amount.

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
