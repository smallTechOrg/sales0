# Capability: Timeline + Follow-up Reminders
**Phase 2** · data: `data.md` → timeline_events, follow_ups

## What It Does
Keeps a full, timestamped timeline for every prospect, lead, client, contact, company, competitor and group (status changes, notes, emails sent, replies, proposals, linked enquiries, flags, sheet changes) and schedules follow-up reminders that surface under **Due today** and **Overdue**.

## Inputs
| Input | Type | Source | Required |
|---|---|---|---|
| Note | text (1-4000) | User | No |
| Custom follow-up (date + note), change date, mark done with channel (WhatsApp / LinkedIn / Email / Call) + note | action | User | No |
| Log contact (first contact by hand: channel, note, contact date, the three follow-up dates) | action | User | No |
| Contact observed (send hook / human move to Contacted) | event | Outreach, Pipeline | Triggers the three reminders |
| Any CRM change | internal | Services, hooks, sheet sync | Writes an event |

## Outputs
| Output | Type | Destination |
|---|---|---|
| Timeline (newest first, 200 per page) | list | Prospect, lead, client, contact, company pages |
| Due today / Overdue panel and count badge | list | Pipeline page header, nav badge, digest |

## External Calls
| System | Operation | On Failure |
|---|---|---|
| — | none | — |

## Business Rules
- **Every** state change writes a `timeline_events` row with actor (member name, `system`, `sheet-sync`, `import`) and time: stage changes, notes, emails sent, replies, lead and client creation, proposal sent, enquiry links, flags set/cleared, follow-up added/done/cancelled, tracked toggled, contact merges, imports, and every sheet-driven create/update/remove/restore (body = changed field NAMES only, no cell values). Timeline rows are append-only.
- A page's timeline is the union of its scope: a prospect's page shows its own events plus those of its leads, client, enquiries and emails; a company's page shows all of its prospects' and enquiries'. The Phase 1 `status_history` of linked enquiries is merged into the read.
- **Reminders** (`Settings`: `SALES0_FOLLOWUP_DAYS_1/_2/_FINAL` = 3 / 7 / 14, calendar days from the contact date): when a prospect is observed Contacted, three open reminders are created (Follow-up 1, Follow-up 2, Final follow-up). Completing one moves the prospect to that stage and completes earlier ones; moving the prospect forward by hand completes the reminders up to that stage. A recorded response, a lead, closing, or the `no_follow_up` flag cancels the open ones (kept, with the cancel reason). Sheet-derived stages and the migration backfill create no reminders. Custom reminders can be added to prospects and leads. Completing a reminder records its channel (`follow_ups.channel` and the timeline `data.channel`); a Gmail-sent follow-up completes the earliest open one with channel `email`. Before first contact the three dates are shown as a plan in the Log contact form (editable there) and become reminders when the contact is logged.
- **Due today** = open reminders with `due_on` = today in `SALES0_TIMEZONE`; **Overdue** = earlier open ones, listed until done, snoozed or cancelled. `prospects.next_follow_up_on` mirrors the earliest open one.
- Marking a proposal as sent sets `leads.proposal_sent_on` and the origin enquiry's `date_proposal_sent`.
- **Line breaks are kept (SMA-230).** Follow-up notes, review notes and requests, and timeline notes keep the line and paragraph breaks they were typed or pasted with. They are saved as entered (CRLF becomes LF, outer whitespace is trimmed) and shown with those breaks in History, Next up and the timeline. The one-line "What to do next" text stays one line. See `ui.md` → *Free-form text keeps its line breaks*.

## Success Criteria
- [ ] Moving a prospect to Contacted with the clock frozen at D creates reminders at D+3, D+7, D+14 and a `stage_change` event; changing `SALES0_FOLLOWUP_DAYS_1` to 2 gives D+2.
- [ ] With the clock at D+3, the D+3 reminder is under Due today, D+7 is not; at D+4 the first is Overdue; marking it done removes it and moves the prospect to Follow-up 1.
- [ ] A recorded response cancels the open reminders (cancel reason stored) and the count badge drops.
- [ ] A company's timeline lists events from all of its prospects and enquiries in reverse chronological order, with Phase 1 status history merged.
- [ ] A sheet-driven update writes an event whose actor is `sheet-sync` and whose body contains field names but no cell value.
- [ ] (SMA-230) A New follow-up saved with "What happened" = `"Line one\r\nLine two\r\n\r\nSecond paragraph"` is stored as `"Line one\nLine two\n\nSecond paragraph"`. The company page History entry renders that text inside an element with class `pre-wrap`, and a browser shows "Line one" and "Line two" on separate lines, then a blank line, then "Second paragraph". The same holds for a review note and a timeline note.

## Re-opening restores the follow-ups the close cancelled (SMA-166)

**Bug.** Closing a company, prospect or lead soft-cancels its open follow-ups through `followups.cancel_open`, which sets `cancelled_at = <close stamp>` and `cancel_reason = <reason>`. Nothing ever un-cancels them: `prospects.reopen`, `lifecycle.reopen` and `leads.move_stage` back to an open stage leave them cancelled. After a reopen, the Follow-ups card (`#follow-ups`), Due today / Overdue and `next_follow_up_on` are therefore empty.

Enquiry deal statuses (`deals.set_status`, e.g. Lost then Open) never cancel follow-ups today and still do not. "Closing an enquiry" in the issue is the company / prospect / lead close reached from the company page or the board.
> **Assumed:** this is not a separate path.

**Rule.** A reopen restores exactly the follow-ups that **that close** cancelled. A follow-up is restored when **all** of these hold:
1. it belongs to the record being reopened (same `prospect_id`, or same `lead_id`);
2. `done_at IS NULL`, so a completed follow-up is never touched;
3. `cancelled_at IS NOT NULL` and `cancel_reason` is the reason **that close path writes** (table below), so follow-ups cancelled for any other reason (`response_received`, `lead_created`, `no_follow_up`, ...) stay cancelled;
4. `cancelled_at >= the close timestamp`, read **before** the reopen clears it. Every close path stamps the record and its follow-ups with the same `stamp`, so this matches the close exactly, and it excludes an older cancellation with the same reason from an earlier close.

| Close path (writer) | `cancel_reason` written | Close timestamp | Reopen path that restores |
|---|---|---|---|
| `prospects.close` (also reached by `lifecycle.go_off_ramp` not_interested / dormant when there is no open lead, and by sheet sync) | `prospect_closed` | `prospects.closed_at` | `prospects.reopen` (called by the pipeline Reopen route, `lifecycle.reopen` → `_restart_as_new`, `lifecycle.mark_lead`, the accept-enquiry heal paths and sheet sync's `on_enquiry_restored`) |
| `leads.move_stage` to a terminal stage (`won` / `lost` / `no_response`; also reached by `go_off_ramp` not_interested / dormant with an open lead) | `lead_<stage>` | `leads.closed_at` | `leads.move_stage` from a terminal stage to a non-terminal one: restores on the lead **any** `lead_won` / `lead_lost` / `lead_no_response` follow-up cancelled at or after the lead's `closed_at`, not only `lead_<previous stage>` |
| `lifecycle.move_to(company, "lead:<stage>")` → `lifecycle.mark_lead` on a company whose **most recently closed lead** ended `lost` / `no_response` (reached by the board drag, the "..." menu and the MCP `move_company` tool) | `lead_won` / `lead_lost` / `lead_no_response` | that closed lead's `closed_at`, used **only** when it is part of the company's current close (see the gate below) | `lifecycle.mark_lead`, after the new lead is opened: **only if** the company has a current close and that lead's `closed_at >= companies.off_ramp_at` (read before `mark_lead` clears it), that closed lead's follow-ups with any `lead_<terminal>` reason since its `closed_at` are restored **and re-attached** to the newly opened lead (`lead_id = new lead`, `prospect_id = NULL`). Otherwise nothing is restored from it |
| Sheet sync re-opening a closed prospect (`services/sheetsync/mapping.py`, the spot that sets a prospect's status back to open) | `prospect_closed` | `prospects.closed_at` | that sheet-sync reopen spot: restores `prospect_closed` follow-ups cancelled at or after that prospect's `closed_at`, exactly like `prospects.reopen` |
| `lifecycle.go_off_ramp` with a company-only off-ramp (`do_not_contact`, `lost_client`), on every ledger prospect and every open lead of the company | `do_not_contact` / `lost_client` | `companies.off_ramp_at` | `lifecycle.reopen`, company-only branch: restores on every ledger prospect and every lead of the company (only an admin can reopen `do_not_contact`, as today) |
| Lead closed `lost` / `no_response` by a not_interested / dormant close, then the **company** is reopened and `_restart_as_new` starts a **fresh** prospect row (the lead stays closed in history) | `lead_won` / `lead_lost` / `lead_no_response` | that lead's `closed_at`, used **only** when it is part of the company's current close (see the gate below) | `lifecycle._restart_as_new`, fresh-row branch: **only if** the company's most recently closed lead has `closed_at >= companies.off_ramp_at` (read before `lifecycle.reopen` clears it), the follow-ups of that lead with **any** `lead_<terminal>` reason cancelled at or after its `closed_at` are restored **and re-attached** to the new prospect row (`lead_id = NULL`, `prospect_id = new row`; the `one_owner` CHECK allows it) |
| Lead closed `lost` / `no_response` on one prospect row, then the **company** is reopened and `_restart_as_new` reopens the company's latest closed prospect row, which is a **different** row from the lead's | `lead_won` / `lead_lost` / `lead_no_response` | that lead's `closed_at`, used **only** when it is part of the company's current close (see the gate below) | `lifecycle._restart_as_new`, reopen-row branch: besides `prospects.reopen` restoring the row's own `prospect_closed` follow-ups, and **only if** the lead's `closed_at >= companies.off_ramp_at` (read before `lifecycle.reopen` clears it), the lead's follow-ups with any `lead_<terminal>` reason since its `closed_at` are restored **and re-attached** to the reopened prospect row (`lead_id = NULL`, `prospect_id = reopened row`) |

> **Gate for the lead re-attach rows** (`lifecycle.mark_lead`, `_restart_as_new` fresh-row and reopen-row). A closed lead's follow-ups are restored only when that lead's close is **part of the close being undone**: `leads.closed_at >= companies.off_ramp_at`, with `off_ramp_at` captured before the reopen (or `mark_lead`) clears it. A lead closed by the off-ramp itself carries the same `stamp`, so it passes. If the company has no current close (`off_ramp_at IS NULL`), nothing is restored from any older lead. This follows from "restores exactly the follow-ups that that close cancelled" and "no backfill": a lead lost months before an unrelated later close must not bring its reminders back as Overdue. (orchestrator decision)

> **Why any `lead_<terminal>` reason.** `leads.closed_at` is set on the **first** terminal move only. A lead closed Lost and then moved to No response keeps its first `closed_at`, and its follow-ups carry `lead_lost`, not `lead_no_response`. Matching only `lead_<previous stage>` would miss them.

> **Assumed:** (orchestrator decision) the `lifecycle.move_to` → `mark_lead` row, the sheet-sync reopen row and the `_restart_as_new` reopen-row branch are restore paths too, so no route that reopens work leaves its follow-ups cancelled.

> **Assumed:** re-attaching in the re-attach rows is needed because the company page lists only the primary prospect's and the open lead's follow-ups. If they were restored onto a lead that stays closed, nobody would see them, which is the bug again.

**Restoring** sets `cancelled_at = NULL`, `cancel_reason = NULL` and `updated_at = now`. Everything else is kept: `due_on`, `kind`, `auto`, `note`, `planned_channel`, assignee, reviewer and review state.
- A restored follow-up whose `due_on` is before today (`SALES0_TIMEZONE`) is **Overdue** at once, through the existing rule (`overdue = open and due_on < today`). It appears under Overdue, in the count badge and in the digest. Its date is not moved.
- `followups.refresh_next` is called for the owning prospect, so the company / prospect `next_follow_up_on` is current.
- If the owning prospect has an active `no_follow_up` flag, nothing is restored for that prospect and no event is written. The flag means "never remind".
- Email drafts that `stop_drafts` rejected at close stay `rejected`.
  > **Assumed:** a rejected draft is never revived silently, because approval binds to an exact message. The follow-up's **Draft email** button makes a new one.
- On `lifecycle.mark_lead` of a closed company, `prospects.reopen` restores and the lead creation then cancels again with `lead_created`. Both events show on the timeline. This is the existing "a lead cancels the prospect's reminders" rule, not a regression. The previous closed lead's follow-ups (table row for `lifecycle.move_to`, only when it passes the gate above) are restored **after** the new lead is created, onto that new lead, so `lead_created` never cancels them.
- Undoing a mistaken customer (`lifecycle.undo_client`) is unchanged.
  > **Assumed:** it is a correction, not a reopen after a close.
- There is **no backfill**: follow-ups lost by reopens before this change stay cancelled.

**Where the code lives.** A new `followups.restore_cancelled(db, *, prospect_id=None, lead_id=None, reasons: tuple[str, ...], since: datetime | None, move_to_prospect_id: int | None = None, move_to_lead_id: int | None = None, actor, now) -> int` in `services/crm/followups.py`. It takes exactly one of `prospect_id` / `lead_id`, at most one of `move_to_prospect_id` / `move_to_lead_id`, returns 0 when `since is None`, and returns the count restored. The lead paths pass `reasons = ("lead_won", "lead_lost", "lead_no_response")`. It is called from:
- `prospects.reopen`;
- `leads.move_stage` (on the closed→open transition);
- `lifecycle.reopen` (company-only branch);
- `lifecycle._restart_as_new` (fresh-row branch, and the reopen-row branch for a lead on a different prospect row; both with `move_to_prospect_id`);
- `lifecycle.mark_lead` (with `move_to_lead_id = new lead`);
- the sheet-sync reopen spot in `services/sheetsync/mapping.py`.

Each caller captures the close timestamp before clearing it.

**Timeline.** One event per restore source with something restored (one per `restore_cancelled` call that restores at least one follow-up). The same owner can therefore get two events from one reopen: in the `_restart_as_new` reopen-row branch the reopened prospect gets one for its own `prospect_closed` follow-ups and one for the re-attached `lead_*` follow-ups. It reuses the existing kind `follow_up_added`, because the `timeline_events.kind` CHECK would need a migration for a new kind:
- subject: the owner after the restore: the prospect (including a re-attach target prospect), or the lead (including a re-attach target lead);
- body: "N follow-up(s) restored (reopened)";
- `data`: `{"restored": true, "count": N, "reason": "<cancel_reason>", "follow_up_ids": [...]}`;
- actor: whoever reopened.

**No migration.**

### Success criteria (SMA-166)
- [ ] A prospect contacted on D has reminders at D+3, D+7 and D+14, and a custom reminder at D+5. Mark the D+3 one **done**, then close the company Not interested on D+4. The three open ones are cancelled with `prospect_closed`. Reopen on D+10. The D+5, D+7 and D+14 reminders are open again with unchanged `due_on`. D+5 and D+7 are listed under **Overdue**. The done D+3 reminder is still done. `next_follow_up_on = D+5`. The prospect timeline has one `follow_up_added` event with `data.restored = true` and `count = 3`.
- [ ] A reminder cancelled earlier by **Response received** (`response_received`) is still cancelled after the close + reopen.
- [ ] Close as **Do not contact**, then an admin reopens: the follow-ups cancelled with `do_not_contact` at `off_ramp_at` are open again.
- [ ] A lead with an open custom follow-up is moved to **Lost**, then back to **Meeting scheduled**: the follow-up is open again on the lead.
- [ ] A company whose lead was closed **No response** through the Dormant close is reopened, and `_restart_as_new` creates a fresh prospect. The lead's follow-ups cancelled with `lead_no_response` are open on the **new prospect** (`lead_id IS NULL`) and shown on the company page `#follow-ups`.
- [ ] Close a prospect, add the `no_follow_up` flag, reopen: nothing is restored and no restore event is written.
- [ ] Two closes: close (T1), reopen (restores), the follow-up is cancelled by **Response received**, close again (T2), reopen. The `response_received` one is not restored.
- [ ] A lead with an open custom follow-up is moved to **Lost** (follow-up cancelled `lead_lost`, `closed_at` set), then to **No response** (`closed_at` unchanged), then back to **Meeting scheduled**: the follow-up is open again on the lead. A lead closed **Lost** by the company's Not interested close (`leads.closed_at = companies.off_ramp_at`, follow-up cancelled `lead_lost`), then moved to **No response** (`closed_at` unchanged), has the `lead_lost` follow-up open on the new prospect when the company is reopened and `_restart_as_new` starts a fresh row.
- [ ] Assumed: a company whose most recently closed lead ended **Lost** through the company's Not interested close (so `leads.closed_at = companies.off_ramp_at`) with a cancelled custom follow-up is dragged on the board to a lead column (`lifecycle.move_to(company, "lead:<stage>")`): a new lead is opened, the follow-up is open with `lead_id = new lead`, `prospect_id IS NULL`, `due_on` unchanged, and it shows on the company page `#follow-ups`. The MCP `move_company` tool to a lead stage gives the same result.
- [ ] Assumed: a prospect closed on T1 with two open reminders (cancelled `prospect_closed`) is set back to open by a sheet sync row: both reminders are open again, `next_follow_up_on` is the earlier `due_on`, and one restore event with `actor = sheet-sync` is written. A reminder cancelled `response_received` before T1 stays cancelled.
- [ ] Assumed: a company has a closed prospect row A and a lead on prospect row B closed **No response** with a cancelled follow-up, and A is the latest closed row. Reopening the company makes `_restart_as_new` reopen row A: A's own `prospect_closed` follow-ups are open again, and the lead's `lead_no_response` follow-up is open with `prospect_id = A`, `lead_id IS NULL`. Here the lead was closed by the company's Dormant close, so `leads.closed_at = companies.off_ramp_at`. Row A's timeline has two restore events, one with `data.reason = "prospect_closed"` and one with `data.reason = "lead_no_response"`.
- [ ] A lead with an open custom follow-up is moved to **Lost** on day 2 (cancelled `lead_lost`, `closed_at` = day 2). The company is closed **Dormant** on day 60 (`off_ramp_at` = day 60) and reopened on day 61. Whichever `_restart_as_new` branch runs, the day-2 `lead_lost` follow-up stays cancelled and is not listed under Overdue, and no `lead_lost` restore event is written. Dragging the same company to a lead column instead (`lifecycle.mark_lead`) also leaves it cancelled. A company with no current close (`off_ramp_at IS NULL`) dragged to a lead column restores nothing from its older closed lead.
