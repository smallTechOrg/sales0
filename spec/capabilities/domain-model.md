# Domain model: company, person, enquiry (migration `q17_company_model_c5e9a2d7`)

The team found four record types (Enquiry, Prospect, Lead, Client) confusing. The owner decided this model; the UI, services and sheet sync follow it.

## The three records

* **Company** is the main record. Prospect, Lead and Client are not separate records: they are the **stage** of one company.
* **Person** is a record of their own (a contact). A person can belong to several companies or to none, has a **role per company** (decision maker, HR / L&D, influencer, other; free text allowed) and is who outreach is sent to.
* **Enquiry** is one specific requirement (an opportunity). A company can have several. The word "Enquiry" is kept everywhere. Inbox review: *to review* -> *accepted* / *discarded*. After accept the enquiry has its own **deal status**.

## Company lifecycle

| Stage | Status inside the stage |
|---|---|
| **Prospect** | new -> contacted -> follow_up_1 -> follow_up_2 -> final_follow_up |
| **Lead** | meeting_scheduled -> proposal_sent |
| **Client** | active |

Off-ramps (the company is *closed*; a person can reopen it; the stage it was in is remembered and restored): **not_interested**, **dormant** (no response after the follow-ups), **do_not_contact** (blocks ALL outreach, drafting, sending and follow-up drafting; reopening needs an admin), **lost_client** (a former client that churned).

Rules:

1. Accepting an enquiry for a company we never dealt with creates it as Prospect / new. For an existing company the enquiry is attached and the stage is never demoted. A company with no enquiry may exist (cold list, sheet row); a company that only appears as someone's employer has no stage until someone presses *Add to pipeline*.
2. **Prospect -> Lead is a person's decision** ("Mark as lead"; no contact / response preconditions). The app may *suggest* it (a reply classified interested / question / not_now, an enquiry marked Meeting scheduled / Proposal sent, a meeting or proposal date from the sheet) as a visible "Suggested: Lead" hint the person accepts or dismisses. It never moves the stage by itself, and never reopens a closed company.
3. **Client**: a person marks any enquiry **Won** -> the company becomes a client and stays one (later enquiries are upsell). A person can also mark a company client directly (*Mark client*).
4. **Outreach and follow-ups belong to the company**, are sent to a chosen person and may be tagged "about enquiry X". The cadence (3 follow-ups) is per company. Stage / status changes are in the timeline.

## Enquiry deal status (after accept)

The enquiry status and the company's (prospect) status are **different things**. One list for every accepted enquiry (the Active Enquiries sheet vocabulary): `open, contacted, follow_up_1, follow_up_2, final_follow_up, meeting_scheduled, proposal_sent, won, lost, no_response, on_hold`, plain labels (Open, Contacted, Follow-up 1, Follow-up 2, Final follow-up, Meeting scheduled, Proposal sent, Won, Lost, No response, On hold). A person (Enquiries board card, company page) or the sheet can set any of them on any accepted enquiry. *Hot / Warm* are a temperature / priority tag, not a status. The company's own outreach / follow-up cadence never changes an enquiry's status.

5. **Enquiry -> prospect link (the only coupling, one way).** For ANY accepted enquiry of a company that is stage prospect with no off-ramp (a new prospect): setting the enquiry to `contacted / follow_up_1 / follow_up_2 / final_follow_up` sets the company's prospect sub-status to the same stage, **forward only** (if the prospect is already at or past that stage nothing happens and there is no error), and writes the prospect / company / enquiry timeline entries. `meeting_scheduled / proposal_sent` show *Suggested: Lead* (a person confirms); `won` makes the company a client; `open / lost / no_response / on_hold` do not touch the company. A company that is a lead, a client or on an off-ramp, or an enquiry with no company: the status simply changes, no effect, no error. The sheet's Active Enquiries status reaches the same rule (`deals.set_status`); a stage set in the app (`stage_source = 'app'`) is never overwritten by the sheet. The company never writes back to the enquiry, so there is no loop.

## Pipeline and pages

* **Pipeline** (`/pipeline?tab=enquiries|prospects|leads|clients`, default **Enquiries**; each tab label carries its count, each tab has a one-line "What is this?"). A company is in exactly one tab by its stage.
  * **Enquiries**: accepted enquiries grouped by deal status (open, contacted, follow_up_1, follow_up_2, final_follow_up, meeting_scheduled, proposal_sent, won), company name as the card label, a collapsed lane for lost / no_response / on_hold. Enquiries still to review stay in the Inbox. Each card has a status control; the ORIGIN enquiry also offers contacted / follow-up N (see the coupling rule below).
  * **Prospects** (stage prospect): columns New -> Contacted -> Follow-up 1 -> Follow-up 2 -> Final follow-up, a **Became lead** lane (companies that became leads in the last 30 days; cards link to the Leads tab), off-ramp prospects in a collapsed *Closed* lane. Never shows leads or clients in the other columns. Board | List layout, filters (search, priority, category, characteristic, flag, owner via the company page), "New company".
  * **Leads** (stage lead): Meeting scheduled -> Proposal sent, a **Won** lane (became clients in the last 30 days; links to Clients), closed leads in a collapsed lane.
  * **Clients**: a list (company, priority, characteristics, enquiries, owner, next follow-up); *Show closed* adds lost clients.
  * Old links: `?view=companies` = Prospects, `?view=enquiries` = Enquiries, `?stage=prospect|lead|client|closed` and `?tab=` pick the tab. The word *Companies* still names the company list page (`/companies`) and the record; only the pipeline tab is *Prospects*.
* **Company page** (`/companies/{id}`), one page for every stage: header (name, stage + status control, Mark as lead / Mark client / Close menu / Reopen, priority, characteristics, links, owner), People (role, e-mail / phone editor, add person), Enquiries (status control, source link, Won / Lost), Outreach & follow-ups, Research + account summary + notes, Timeline.
* Old URLs redirect: `/leads`, `/clients`, `/prospects` -> `/pipeline?tab=leads|clients|prospects`; `/prospects/{id}`, `/leads/{id}`, `/clients/{id}` and the `/pipeline/...` versions -> the company page.

## A person's role at a company is edited on the person's page (SMA-134)

The role is stored per (person, company) on the person's company link (`contact_links` row with `entity_type = 'company'`, column `role`, free text ≤ 40 characters). The company page shows the role a person has there: the company link's role, otherwise the role on one of the company's prospect links (e.g. `buyer`). This is `lifecycle.person_roles`, unchanged.

* **Company page, People section (`#company-people`)**: each person shows their role as a **read-only** badge (`data-role`), or "Role not set". Next to it is a link, **Change role** (`a.role-edit-link`, href `/contacts/{contact_id}#contact-roles`). The per-person role `<select>`, the "or type a role" input and the **Save role** button are removed. The **Add person** form keeps its optional Role field: it sets the first role when the person is created and is not an edit control.
  > **Assumed:** the role on Add person stays. The issue asks to remove only the per-person *edit* control, and a role chosen while adding someone is not an edit.
* **Person page (`/contacts/{id}`), new card "Roles" (`#contact-roles`)**: one row per company the person belongs to. The rows are the union of their company links and their employer (`contacts.company_id`), with no duplicates, ordered by company name. Each row (`#contact-role-{company_id}`) has the company name (a link to `/companies/{company_id}`), the current role (same rule as the company page), and a form that posts to `POST /contacts/{contact_id}/companies/{company_id}/role`. The form has a `role` select (Not set / Decision maker / HR / L&D / Influencer / Other), a `role_other` text input (≤ 40, "or type a role") and **Save role**. The select is pre-selected when the current role equals one of the labels. Otherwise the free text sits in `role_other`. A person with no company shows "Not at any company yet. Add them from a company page's People section."
* **Saving** uses the old company route's mapping: `role=other` with a non-blank `role_other` saves that text; a known key saves its label; blank clears the role (`NULL`). It calls `lifecycle.set_person_role(db, company_id, contact_id, role)`, which creates the company link when it is missing. An unknown company or contact returns 404 (`not_found`). A browser form gets a 303 back to `/contacts/{contact_id}#contact-roles` with the flash "Role saved."; JSON gets the envelope `{"contact_id", "company_id", "role"}`.
* The old route `POST /companies/{company_id}/people/{contact_id}/role` is **removed**: no page posts to it any more.
  > **Assumed:** removed rather than kept as an alias. Nothing else (MCP, JS, sheet sync) calls it, and keeping a hidden second edit path would reintroduce the control the issue removes.

**Success criteria (SMA-134)**
- [ ] `GET /companies/{id}` for a company with person P (role "HR / L&D") contains P's role badge text and the link `/contacts/{P}#contact-roles`. It contains no `name="role_other"` input inside `#company-people` other than the one in the Add person form, and no element with an `action` ending in `/people/{P}/role`.
- [ ] `POST /contacts/{P}/companies/{C}/role` with `role=other, role_other=Procurement lead` returns 303. Afterwards `GET /companies/{C}` shows "Procurement lead" and `GET /contacts/{P}` shows it in `#contact-role-{C}`.
- [ ] `role=` (blank) clears it: `lifecycle.person_roles(db, C)` has no entry for P that comes from the company link.
- [ ] A person linked to two companies shows two rows in `#contact-roles`. Saving the role at one leaves the other unchanged.
- [ ] `POST /companies/{C}/people/{P}/role` now returns 404 or 405, and the role is unchanged.

## Enquiry pipeline: filter by company owner (SMA-172)

The **Enquiries** tab of `/pipeline` gains an **Owner** filter (`select#f-owner`, name `owner`) in `#pipeline-filters`, after Priority. The owner is the enquiry's company's `companies.owner_member_id` (a `team_members` row).

* Options: **Any** (value empty, the default), **Unassigned** (value `none`), then one option per team member (value = member id), ordered by name. Inactive members are listed with " (inactive)" after their name.
* `owner=<id>` shows only enquiries whose company has `owner_member_id = id`. `owner=none` shows enquiries whose company has no owner, **and** enquiries with no company.
  > **Assumed:** an enquiry with no company counts as Unassigned, because nobody owns it.
* An `owner` value that is not `none` and not the id of an existing member is ignored (treated as Any). The filter applies only on `tab=enquiries`. On the other tabs it is normalised away, the same as `closed` is on the Enquiries tab.
  > **Assumed:** the issue asks for the Enquiry Pipeline only. The company tabs keep their current filters.
* It combines (AND) with search, priority, category, characteristic and offering, both the per-page offering and the global header offering.
* It is a query parameter, so it persists exactly like the other filters. It is in `params`, so it is part of the `next` URL every card form posts back with (`/pipeline?...&owner=...`). The board re-render after a status change or a Move therefore keeps it, and so do the htmx `hx-push-url` and the browser back button. The Enquiries board has no pages: each column shows its first 50 cards and "N more". With the filter on, each column's `total` and "N more" count only the filtered enquiries.
* The tab count pills (`.count-pill` in `#pipeline-tabs`) are **not** narrowed by owner. They keep following only the offering filter, as today.
  > **Assumed:** the counts describe the tabs, and narrowing them by a filter that exists on one tab only would make the other tabs' numbers inconsistent.

**Success criteria (SMA-172)**
- [ ] Seed 3 accepted on-board enquiries: E1 at a company owned by member A, E2 at a company owned by B, and E3 with a company with no owner. `GET /pipeline?tab=enquiries&owner=<A>` contains `#enquiry-E1` and not E2 or E3. `owner=none` contains E3 only. With `owner` empty, all three are shown.
- [ ] `GET /pipeline?tab=enquiries&owner=<A>&priority=high` with E1 high and a 4th A-owned enquiry low shows E1 only. The open column's `.count-pill` is 1.
- [ ] Every card's hidden `next` input on the filtered page contains `owner=<A>`. `POST /pipeline/enquiries/{E1}/status` with that `next` redirects to a URL containing `owner=<A>`.
- [ ] `owner=999999` (no such member) renders the same cards as no owner filter, and `select#f-owner` has Any selected.
- [ ] `GET /pipeline?tab=prospects&owner=<A>` renders the Prospects tab unfiltered by owner, and `#f-owner` is absent there.

## Storage (how it is built)

`companies` gained `stage, sub_status, off_ramp, off_ramp_reason, off_ramp_at, resume_stage, resume_sub_status, stage_source, stage_changed_at, lead_suggestion, owner_member_id`; `enquiries` gained `deal_status, deal_status_source`. The `prospects`, `leads` and `clients` tables stay as the company's **outreach + deal ledger** (follow-ups, outreach messages, research, notes, flags, characteristics and the timeline hang off them) and `services/crm/lifecycle.py` is the only service the UI uses to move a company; `db/company_projection.py` (a Session `after_flush` hook) derives the company columns from the ledger rows, so every writer (services, event hooks, sheet sync, importers) keeps them current. See `data.md` -> *Glossary and the company model*.

## Sheet sync (one-way, read-only; unchanged contract)

Prospects / Outreach / Working tabs -> companies at stage Prospect (sub-status from `status_map`); Active Enquiries -> enquiries (deal status per `status_map`, attached to a company); Contacts -> people; Competitors unchanged. The sheet owns a field until a person changes it in the app; an app value stands until the sheet cell itself changes. A stage set by a person (`stage_source = 'app'`) is not overwritten. An enquiry row saying Meeting scheduled / Proposal sent sets the enquiry status and the Lead suggestion; it does not create a lead.
