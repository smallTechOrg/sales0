# Capability: Email Outreach (Templates, Decks, AI Draft, Human Approval, Gmail Send)
**Phase 3**. Composition in `agent.md` → Capability 3.

## What It Does
Drafts a personalised email per prospect from the matched offering's template, attaches the matching deck (PDF library), and sends it from the team's Gmail / Google Workspace account only after a human approves that exact message.

## Inputs
| Input | Type | Source | Required |
|---|---|---|---|
| Per-offering (or per-group) template | subject + body with placeholders | User (Outreach → Templates) | Yes |
| Deck PDFs mapped to an offering or group | `decks/<sha256>.pdf` in the attachment store (local: `<data_dir>/decks/`; hosted: GCS bucket `SALES0_ATTACHMENTS_BUCKET`), metadata in `decks` | User upload (max 10 MB) | No |
| Prospect + company brief + timeline | records | CRM, research | Yes |
| Approve / Edit / Reject | action | User | Yes before any send |

## Outputs
| Output | Type | Destination |
|---|---|---|
| Draft (versioned) | record | Approval queue |
| Sent email (Gmail message/thread id) | record | Timeline, enquiry date_email_sent, Phase 5 reply tracking |

## External Calls
| System | Operation | On Failure |
|---|---|---|
| Gmail API (OAuth, one-time consent) | send message with attachment | Draft stays approved-but-unsent with the error and a Retry. Never re-sent automatically. |
| Anthropic (Haiku) | one drafting call | Draft not created; error toast |

## Business Rules
- **No send without approval of that exact version.** Editing an approved draft resets it to unapproved.
- Drafts never invent prices, are ≤180 words, and have no unfilled placeholders (if one remains, Approve is blocked).
- Sending records the timeline event, the prospect stage (New → Contacted) and date_email_sent.
- **The attachment is never dropped silently.** Compose pre-selects the deck mapped to the offering (else the newest generic deck) and says why; when none applies it warns "this email will go out WITHOUT an attachment". The draft, the approval control and the sent record show the attachment (file name + size) or "No attachment"; the `approved` / `sent` audit events record it. A deck whose file is missing is flagged "file missing - upload again" and blocks approval (`deck_missing`). An edit post without a `deck_id` field keeps the deck (only an explicit `none` removes it).
- Each PDF is stored once per content; messages reference the deck by id and the approval hash covers its bytes, re-read and re-verified at send time. Hosted mode without `SALES0_ATTACHMENTS_BUCKET` refuses uploads/sends (`attachments_not_configured`) rather than using the ephemeral `/tmp`.
- **Recipient picker:** Compose lists the prospect's contacts (primary first) and its company's contacts, one option per address (all of a contact's emails); choosing one fills To and Contact name; suppressed addresses are listed disabled; free text stays for someone new; a search box finds any contact.

## Success Criteria
- [ ] Drafting for the P1 prospect uses the "AI corporate workshops" template, mentions Acme Logistics, and has no `{{` left.
- [ ] Clicking Send on an unapproved draft is impossible (no control rendered), and the API route refuses it with `not_approved`.
- [ ] Real Gmail `drafts.create` + `drafts.delete` succeed in the gate. Send is exercised only against the test account itself (admin@smalltech.in mails itself; the message is trashed afterwards). There is no recipient setting.

## Flowing paragraphs: text + HTML alternative (SMA-170)

**Cause (from the code).** Every message is built **text/plain only**:
- `services/outreach/messages._build_content` and `_execute` pass `html_body=None`, and so does the digest's "Draft to Gmail" (`services/digest.py`);
- `integrations/gmail/mime.build_message` then calls `EmailMessage(policy=policy.SMTP).set_content(text)`. The stdlib heuristic sends a body with any line over `max_line_length = 78` as quoted-printable or base64, and an all-short body as 7bit / 8bit.

A plain-text-only email has no layout of its own. Gmail stores an API-created text/plain draft as a plain-text message, and recipients' clients show a plain-text body as fixed lines at about 78 columns. That is the "hard line breaks" mid-sentence that recipients see. The fix stops depending on how any client re-flows plain text: every outgoing message carries an HTML alternative in which a paragraph is a `<p>` and flows to the window width.

**What is sent (`build_message`, `integrations/gmail/mime.py`).** This applies to every caller: outreach send, follow-up send and the digest draft, because all of them go through `GmailClient.create_draft` → `build_message`.
- MIME structure:
  - no attachment: `multipart/alternative` { `text/plain; charset=utf-8`, `text/html; charset=utf-8` };
  - with a deck: `multipart/mixed` { `multipart/alternative` { text/plain, text/html }, `application/pdf` (the deck, unchanged) }.

  `EmailMessage.set_content` → `add_alternative` → `add_attachment` produces exactly this nesting.
- **text/plain part** = the approved `text_body` verbatim (the author's own line breaks kept, nothing joined or split) plus a final `\n`. It is sent with `cte="quoted-printable"` explicitly. QP soft breaks (`=` at the end of a raw line) are removed by every MIME decoder, so the **decoded** part equals `text_body` exactly: no line break is inserted, and no raw line exceeds 76 characters on the wire (the quoted-printable limit, RFC 2045 §6.7).
- **text/html part** = `text_to_html(text_body)` when the caller passes `html_body=None` (every caller today), sent with `cte="quoted-printable"`. `text_to_html` is a new **pure, deterministic** function in `mime.py`:
  1. Input: the normalised text (`\n` line ends, trailing newlines stripped, `_norm_text`).
  2. Blocks: split on one or more blank lines (a line that is empty or only spaces / tabs). Leading and trailing empty blocks are dropped.
  3. Each block becomes `<p>…</p>`. Inside a block, each line is autolinked and HTML-escaped (step 4), and the lines are joined with `<br>\n`. So signature lines ("Best,\nPriya\nsmallTech") stay on separate lines.
  4. Autolink, then escape: links are found in the **raw** (unescaped) line. A URL is `https?://` followed by characters up to the first whitespace, `<`, `>`, `"` or `'`; trailing `.,;:!?)]}` characters are left outside the link. Each URL becomes `<a href="URL">URL</a>`, with both the href and the link text HTML-escaped (`html.escape(…, quote=True)`), so `&` is `&amp;`. All text outside links is HTML-escaped the same way. Because links are found before escaping, an escaped entity (`&lt;`, `&quot;`, …) can never be pulled into a link. Nothing else is linked.
     > **Assumed:** e-mail addresses and bare `www.` hosts are not linked. Gmail links them itself, and fewer rules mean fewer surprises in an approved message.
  5. The document is `<html><body>` + the paragraphs joined with `\n` + `</body></html>`. There are no styles, no tracking and no remote content. The same input always gives byte-identical output.
- A caller-supplied non-None `html_body` is still sent as given. No caller does this today.

**Approval hash: same meaning, same value.** `content_sha256` is **unchanged**. It hashes to, cc, subject, `text`, `html` and the attachment (filename, mime, sha256 of the bytes). An outreach `DraftContent` keeps `html_body=None`: the HTML is a pure function of the approved text, so it adds nothing to what the human approved. A message approved before this change therefore has the same hash after it, and sends normally.

`parse_raw` keeps the round trip exact. When the parsed message has an HTML part whose normalised content equals `text_to_html(<parsed plain text>)`, it reports `html_body=None` (derived). Any other HTML (for example someone edited the draft's HTML in Gmail after approval) is reported as-is. The draft's hash then differs from the approved one, and `verify_approval` refuses the send ("changed after approval"), as it does for an edited text today. A caller-supplied `html_body` that happens to equal `text_to_html(text_body)` is likewise reported as `None`; this fails safe (the parsed hash differs from the approved one, so the send is refused), and no caller does this today.

The deck bytes are covered exactly as before (`NOTES.md`: the approval hash includes the deck PDF bytes).

If Gmail ever rewrites a stored draft's HTML, the send **fails closed** (hash mismatch, approval cleared, nothing sent) and never sends an unapproved variant.
> **Assumed:** Gmail returns an API-uploaded draft's MIME unchanged on `drafts.get?format=raw`, which the existing text-only design already relies on. The user's self-send check below confirms it for HTML.

**Out of scope:** rich-text editing, and HTML in templates or the compose box (they stay plain text; the drafting prompts still require plain text).

### Success criteria (SMA-170)
- [ ] `build_message` on a body with a 400-character paragraph, a blank line, and the 3-line signature "Best,\nPriya\nsmallTech" gives a message whose `get_body(("plain",)).get_content()` equals the body + `\n` exactly. Its `get_body(("html",)).get_content()` contains exactly 2 `<p>` elements, the signature joined by 2 `<br>`, and no `<br>` inside the long paragraph. No raw line of the message exceeds 76 characters (RFC 2045 §6.7).
- [ ] With a deck attached: the top level is `multipart/mixed`, its first part is `multipart/alternative` with `text/plain` then `text/html`, and its second part is `application/pdf` with the deck's exact bytes.
- [ ] Escaping and links: the text `Use <b>x</b> & see https://smalltech.in/ai?a=1&b=2.` gives HTML containing `&lt;b&gt;x&lt;/b&gt; &amp; see <a href="https://smalltech.in/ai?a=1&amp;b=2">https://smalltech.in/ai?a=1&amp;b=2</a>.`, with the final full stop outside the link.
- [ ] Hash stability: for a fixed `DraftContent` (html None, with and without an attachment), `parse_raw(build_message(c)).sha256 == c.sha256`, and `c.sha256` equals the hex value the test pins. The test computes the pinned value with the pre-change code and hard-codes it.
- [ ] Tamper: replacing the HTML part of a built message with different HTML makes `parse_raw(...).sha256 != c.sha256`. With `FakeGmailClient`, a send of such a draft fails with `ApprovalMismatch` and nothing is sent.
- [ ] Outreach send through `FakeGmailClient`, with a deck: the sent raw message has the structure above, and the message reaches `sent` with the approval it had before.
- [ ] The digest's "Draft to Gmail" draft (`FakeGmailClient`) has both text/plain and text/html parts.
