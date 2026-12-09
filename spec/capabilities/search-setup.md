# Capability: Search Setup (Keywords + Offerings Catalogue)
**Phase 1; Phase 1.4 adds the buyer-intent keyword library and per-keyword yield stats**

## What It Does
Lets the team manage the LinkedIn search keywords (seeded with a library of buyer-intent phrases), and the grouped catalogue of smallTech offerings that triage matches against.

## Inputs
| Input | Type | Source | Required |
|---|---|---|---|
| Keyword text | string 2–100 chars | Setup form | Yes (add) |
| Keyword active flag | bool | Setup toggle | No |
| Keyword edit (text, group) | strings | Setup row (Phase 1.4) | No |
| Add suggested keywords click | action | Setup (Phase 1.4) | No |
| Offering name | string 1–80 | Setup form | Yes |
| Offering group name | string 1–60 (existing or new) | Setup form | Yes |
| Offering description | string 0–500 | Setup form | No |

## Outputs
| Output | Type | Destination |
|---|---|---|
| Keyword list | rows (text, group, active, last run, scanned/relevant yield) | Setup page; consumed by discovery runs |
| Offerings list grouped by group | rows | Setup page; triage prompt; inbox offering selects |

## External Calls
| System | Operation | On Failure |
|---|---|---|
| — | none | — |

## Business Rules
- Keyword text is trimmed and inner whitespace is collapsed to single spaces. Uniqueness is case-insensitive: "AI Workshop" and "ai workshop" are the same keyword.
- Removing a keyword keeps its history. Run logs and enquiry keyword chips keep the text snapshot.
- Inactive keywords are skipped by runs.
- Four offerings are seeded on first migration, in three groups (see `data.md`). All four can be edited and deleted.
- An offering referenced by any enquiry cannot be hard-deleted. It is deactivated instead and the user is told why. Inactive offerings disappear from triage and from the inbox selects. Existing enquiries keep showing the name.
- Typing a new group name creates the group. Empty groups are hidden.
- Offering names are unique (case-insensitive).
- Triage always uses the active catalogue at the moment of the call.
- (Phase 1.1) A keyword whose search was running when LinkedIn stopped a run (logout, checkpoint, captcha or rate limit) shows that stop time as its "Last run" time. The next run therefore searches it last, not first.
- (Phase 1.1) The keywords `checkpoint-test`, `captcha-test`, `ratelimit-test`, `ratelimit-scroll-test`, `checkpoint-scroll-test`, `lazy-scroll-test`, `layout-drift-test` and `logout-test` only have a special meaning in fixture mode. In live mode they are ordinary keywords, and no keyword text is rejected for that reason.
- (Phase 1.1) The read-only **Safety limits** on Setup also list the browser in use and both safety cool-downs (`architecture.md` → Configuration).

## Phase 1.4 — Buyer-intent keyword library and yield stats
Evidence: the single topic keyword "agentic ai training" found 9 posts, 5 new, and Haiku rightly discarded all 5 (event promos and thought leadership). A TOPIC finds people talking about AI; a BUYER-INTENT phrase finds people asking for it. The library therefore ships phrases in the language of real enquiries. Topic-only phrases stay allowed (the user can add any), but none is seeded.

- **Seed library.** 60 phrases, 15 per offering group (list below), stored as ordinary keywords with `group_name` and a stable `suggested_key` (slug of the phrase: lower-case, non-alphanumerics → `-`, ≤60 chars). Defined in code in `services/keyword_library.py` (`SUGGESTED_KEYWORDS`), not in the migration.
- **Idempotent seeding that never overwrites edits.** `seed_suggested(db)` inserts a suggested phrase only when no keyword row has its `suggested_key` AND no keyword has the same `text_key`. It never updates, re-activates, re-groups or re-texts an existing row. A user's edit of a seeded keyword's text keeps its `suggested_key`, so the original is not added again. A user's own keyword with the same text is left as is (no `suggested_key`). Seeding runs (a) once at first startup after 0003 (guarded by `app_meta.keywords_seeded_v1`, and off when `SALES0_SEED_SUGGESTED_KEYWORDS=false`) and (b) on the **Add suggested keywords** button, which also re-adds suggested phrases the user deleted (it is an explicit request) and reports "Added N · M already present".
- **Editable.** Each keyword row can be edited (text, group) in place, toggled active, or removed, as before. Edited text goes through the same normalisation and duplicate check (`keyword_duplicate`).
- **Grouped.** The Keywords card lists keywords under the 4 offering names (suggested) and "Your keywords" (no group), each group collapsible.
- **Yield stats per keyword**, updated at the end of each keyword's scan: `scanned_total`, `relevant_total` (posts the AI called genuine), `last_scanned`, `last_relevant`, `last_run_at`. A row shows "Scanned 412 · Relevant 6 (1.5%) · last run 2h ago". A keyword scanned ≥ 80 posts across runs with 0 relevant is badged "No yield" (a hint to turn it off; nothing is deactivated automatically).
- **Planning.** A run takes up to `SALES0_SCRAPE_MAX_KEYWORDS_PER_RUN` (40) active keywords, un-run keywords of an interrupted run first, then least-recently-run (never-run first). With 60 seeded keywords every phrase is searched about every 1.5 runs.

**The 60 suggested phrases** (group → phrases):
- **AI corporate workshops**: looking for AI trainer · corporate AI training · urgent trainer requirement AI · GenAI workshop for employees · AI enablement workshop · AI training partner · AI upskilling program · AI corporate workshop · AI training for managers · AI workshop for leadership team · ChatGPT training for our team · corporate generative AI training · AI awareness session for employees · AI literacy workshop for teams · looking for AI training vendor
- **Technical AI training**: Claude Code trainer · agentic AI workshop · build AI agents training for developers · LLM training for engineers · prompt engineering workshop for company · Claude Code training for developers · AI agent workshop for engineering team · RAG workshop for developers · hands-on GenAI bootcamp for engineers · AI coding assistant training · LangChain training for team · LLM application development training · AI upskilling for software engineers · agentic AI training for engineers · GenAI hackathon workshop for tech team
- **AI consulting & build services**: hiring AI consultant · build AI agent for our company · AI automation partner · need chatbot developer company · looking for AI development company · RAG chatbot over company documents · AI automation agency for business · GenAI implementation partner · AI solution for customer support · AI consulting firm India · enterprise AI assistant development · AI proof of concept partner · AI strategy consultant for company · need AI agent development vendor · custom AI chatbot for our website
- **Products**: AI tool for our sales team · AI meeting notes tool for company · AI knowledge base software for company · AI document search tool for enterprise · AI chatbot platform for business · AI customer support software · AI workflow automation platform · AI copilot for our employees · GenAI platform vendor for enterprise · AI tool for HR team · AI lead generation tool · private LLM for our company · AI content generation tool for marketing team · AI analytics assistant for business · AI voice agent for our business

> **Assumed:** these phrases are the seed, chosen from the wording of real enquiries in the team's sheets. The team edits them freely; the per-keyword yield stats tell which to keep. Fixture mode (offline) matches them to the synthetic bulk corpus (`architecture.md` → Thorough discovery).

## Success Criteria
- [ ] (Phase 1.4) `seed_suggested` on an empty keyword table adds exactly 60 rows (15 per group, all active, all with `suggested_key`). A second call adds 0. After the user edits one seeded keyword's text, deletes another and adds their own "corporate AI training" (before seeding), `seed_suggested` leaves the edited row's text untouched, does not duplicate the edited one, and does not create a duplicate of the user's own; the button path re-adds the deleted one.
- [ ] (Phase 1.4) `/setup` shows the **Add suggested keywords** button (`#add-suggested-keywords`); pressing it on a fresh DB lists the 60 phrases under 4 group headings with a toast "Added 60 · 0 already present", and pressing it again toasts "Added 0 · 60 already present".
- [ ] (Phase 1.4) After a run, a keyword row shows its scanned/relevant counts and last-run time, equal to the run's per-keyword row; `scanned_total` accumulates across runs.
- [ ] After migration, `/setup` lists exactly: AI corporate workshops, Technical AI training (Training), AI consulting & build services (Services), Products (Products).
- [ ] Adding "  Corporate   AI training " stores "Corporate AI training". Adding "corporate ai training" afterwards returns the `keyword_duplicate` toast, and the list still has one row.
- [ ] Adding a 1-character keyword shows the `keyword_invalid` toast.
- [ ] Removing a keyword after a run leaves the run's per-keyword row showing the keyword text.
- [ ] Creating the offering "AI audits" in the new group "Services+" makes it show under that group, and the next triage prompt contains "AI audits".
- [ ] Deleting an offering used by an enquiry returns "deactivated". The offering vanishes from the selects, and that enquiry card still shows its name.
- [ ] Deleting an unused offering removes its row.
- [ ] (Phase 1.1) After a fixture run whose first keyword is `checkpoint-test`, `/setup` shows that keyword's "Last run" as the stop time. The next run's plan lists it last.
- [ ] (Phase 1.1) With the default cool-down settings (the test sets 60/15 explicitly), `/setup` Safety limits contain "Cool-down after rate limit / captcha" with "60 min", "Cool-down after checkpoint / logout" with "15 min", and a "Browser" row. They no longer contain "Browser window during runs".

## Merge offerings (SMA-139)

An admin merges two or more offerings into **one of them** or into **a new offering**. Every reference to the merged-away offerings (the *sources*) moves to the survivor (the *target*), and the sources are deleted. It runs in one database transaction: either everything moves or nothing does.

### Where and who
- On **Setup > Offerings** (`/setup/offerings`), a card **Merge offerings** (`#offering-merge`), below the list. It is a `<details>` that is closed by default.
  - It has one checkbox per offering (`name="offering_ids"`, value = id), grouped like the list, with inactive offerings marked "(off)" and each offering's enquiry count.
  - It has a **Merge into** choice: one radio per offering (`name="target"`, value = id; only a ticked one is valid), or **A new offering** (`value="new"`). The new offering has the fields `new_name` (1–80), `new_group` (1–60, datalist of groups; blank = the group of the first ticked offering in catalogue order) and `new_description` (≤ 500, blank allowed).
  - It has the button **Review merge**.
- **Confirm step.** **Review merge** posts to `POST /setup/offerings/merge/preview`. That route changes nothing and renders `#offering-merge-confirm`. The confirm card shows "Merge A, B into C" and what will move, using the counts from `merge_preview`: enquiries (offering or AI pick), keywords, triage rules (and how many duplicate rules will be dropped), company tags (and how many duplicates will be dropped), email templates and decks. It ends with "A and B will be deleted. This cannot be undone." It has a **Merge** button that posts the same fields plus `confirm=1` to `POST /setup/offerings/merge`, and a **Cancel** button that clears the card. The merge route refuses a post without `confirm=1` with 400 `confirm_required` and changes nothing.
- Both routes are **admin-only** (`Depends(require_admin)`, the same as every other offering write on Setup). A member gets the existing 403 answer, and nothing changes.

### Validation (service `offerings.merge_offerings` / `offerings.merge_preview`; each failure is a `DomainError` shown as a toast or flash, and nothing changes)
- Fewer than two distinct existing offerings ticked: 400 `offering_merge_invalid`, "Pick two or more offerings to merge." Unknown ids: 404 `not_found`.
- `target` must be one of the ticked ids, or `new`. Anything else: 400 `offering_merge_invalid`, "Choose which offering to merge into."
- `target=new`: name and group follow `_validate` (400 `offering_invalid`). If the name's `name_key` equals any existing offering, 409 `offering_duplicate`:
  - an offering that is not ticked (active or not): "An offering named 'X' already exists. Tick it to merge it too, or pick another name.";
  - a ticked one: "'X' is one of the offerings you are merging. Choose 'Merge into X' instead."
  > **Assumed:** a clash with a switched-off offering is refused rather than reviving it (unlike `create_offering`), because a silent revive inside a merge would surprise the admin.
- The target **into an existing offering** keeps its own name, group, description and sort order. A **new** target is created in the chosen group at the end of that group (`_next_sort_order`).
- The target is **active** if any merged offering (target included) was active. Otherwise it stays inactive.
  > **Assumed:** merging must never switch off keywords and rules that were live before the merge.

### What moves (every reference to an offering in the schema; grounded in the models)
| Reference | How it is merged |
|---|---|
| `enquiries.offering_id` (FK RESTRICT) | `UPDATE ... SET offering_id = target WHERE offering_id IN sources` |
| `enquiries.ai_offering_id` (FK RESTRICT) | same, on `ai_offering_id` (the AI's original pick follows the merge, so analytics and "AI vs edited" diffs compare like with like) |
| `keywords.offering_id` (FK SET NULL) + `keywords.group_name` (the offering **name** as text, ≤ 40) | set `offering_id = target` and `group_name = target.name[:40]` on those rows. `text_key` is globally unique, so no keyword can collide. |
| `triage_criteria.offering_id` (FK SET NULL) | repoint to target, then **dedupe**: among the target's rules with the same `kind` and case-folded `text`, keep one (an active row first, then the lowest id) and delete the others. Afterwards, if any rule moved or was dropped, write **one** new criteria snapshot (`triage_criteria_sets`, note "Merged offerings A, B into C", actor = the admin), so the next triage call's `criteria_version` is new. |
| `company_offerings` (FK CASCADE; UNIQUE `company_id, offering_id`) | per company: if it already has a target row, delete its source rows; otherwise repoint its lowest-id source row to target and delete the rest. The surviving row's `source` is `manual` if any of the merged rows for that company was `manual`, else `ai`. No row is ever left on a source, so the CASCADE delete removes nothing. |
| `message_templates.offering_id` (plain int, no FK) | repoint to target (all rows, active or not) |
| `decks.offering_id` (plain int, no FK) | repoint to target (all rows) |
| `offerings` (the sources) | **deleted** after the moves above (every FK reference is gone, so RESTRICT / SET NULL / CASCADE are never triggered) |
| Global offering filter cookie `sales0_offering` | if the admin's own cookie names a source, the merge response sets it to the target. Other members' cookies that name a deleted id are already ignored by `offering_filter.current_offering` (it shows every offering). |

**Sources are deleted, not retired.**
> **Assumed:** offerings do have an `active` flag, but retiring would leave empty "(off)" entries in every offering select, the header filter, Analytics and the Keywords tab, with nothing behind them. The existing `delete_offering` rule already hard-deletes an offering with no references, and after the moves a source has none. A new offering with a deleted source's name can be created later as usual.

**Not rewritten (history stays as it was recorded).**
> **Assumed:**
> - `triage_decisions.field_overrides` JSON (old ids in `{"offering_id": [a, b]}` diffs)
> - earlier `triage_criteria_sets.rules` snapshots
> - timeline and outreach-event text
> - `llm_calls`, digests and suggestions
> - research briefs' free-text `matched_offering_name` / `suggested_offering`
>
> They are records of what happened then. The keyword library constants (`services/keyword_library.py`, `group` = an offering name) are seed data: a later re-seed links a phrase to an offering by name and finds none for a deleted source name. This is the same as after a rename today.

**Audit.** Offerings are not timeline subjects and `status_history.entity_type` has a CHECK that would need a migration, so the audit trail is:
- (a) the structured log event `offerings_merged` with fields `actor_member_id`, `source_ids`, `target_id`, `target_new` (bool), `enquiries`, `ai_picks`, `keywords`, `rules_moved`, `rules_dropped`, `company_tags_moved`, `company_tags_dropped`, `templates`, `decks`;
- (b) the criteria snapshot note above, when rules moved.

**No migration**: every table and constraint already exists.

**Result.** `MergeResult` (a dataclass in `services/offerings.py`) holds `target: OfferingView`, `merged_names: list[str]` and the counts above. The htmx answer re-renders `#offering-list` (the sources are gone, and the target shows the summed enquiry count) and adds a toast: "Merged A, B into C: 12 enquiries, 9 keywords, 3 rules (1 duplicate dropped), 7 company tags (2 duplicates dropped), 1 template, 2 decks moved." A plain form gets a 303 to `/setup/offerings` with that flash. JSON gets the envelope with the `MergeResult` fields.

### Success criteria (SMA-139)
- [ ] Seed offerings A, B, C, and records that reference A and B:
  - 2 enquiries with `offering_id = A`, 1 with `ai_offering_id = B`;
  - 2 keywords on A, 1 on B;
  - rule "Exclude: recruiters" on both A and B, plus "Include: L&D heads" on B;
  - company X tagged A (`ai`) **and** B (`manual`), company Y tagged B only;
  - 1 template on A, 1 deck on B.

  Merging into existing A (`offering_ids=A,B`, `target=A`, `confirm=1`) leaves:
  - `offerings` without B;
  - 3 enquiries with `offering_id = A` or `ai_offering_id = A`, and 0 rows anywhere with B's id;
  - 3 keywords with `offering_id = A` and `group_name = A.name`;
  - A with exactly 2 rules (the duplicate dropped);
  - X with exactly one `company_offerings` row (A, `source = manual`), Y with (A);
  - the template and deck on A;
  - a new `triage_criteria_sets` version.
- [ ] Merging A and B into **new** "AI enablement" (group "Training") creates that offering, moves everything from both, and deletes A and B. Its enquiry count on Setup equals the sum of the old counts.
- [ ] Ticking one offering, choosing a target that is not ticked, or a new name equal to an existing offering's name returns the stated error, and a row count of every table above is unchanged.
- [ ] `POST /setup/offerings/merge/preview` returns the confirm card with the counts and changes no row. `POST /setup/offerings/merge` without `confirm=1` returns 400 `confirm_required` and changes nothing.
- [ ] A member (non-admin) gets 403 on both routes, and nothing changes.
- [ ] Atomicity: with a fault injected after the enquiry update (the test patches the deck repoint to raise), every enquiry, keyword, rule, tag and offering row is as it was before.
- [ ] With the admin's `sales0_offering` cookie = B, the merge response sets `sales0_offering` to A's id.
- [ ] The next triage prompt (`triage.active_offering_refs`) lists the target and none of the deleted sources.
