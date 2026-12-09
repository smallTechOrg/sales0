"""SMA-170 end to end through the outreach service and the digest draft (FakeGmailClient: nothing leaves the process).

Every outgoing message is multipart/alternative (plain + HTML derived from the approved text), a deck rides along in
multipart/mixed, the approval hash is what it was before the change, and a draft whose HTML was changed after approval
is refused (fail closed).
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from email import policy
from email.parser import BytesParser

import pytest
from sqlalchemy.orm import Session

from sales0.integrations.gmail.client import FakeGmailClient
from sales0.integrations.gmail.mime import Attachment, normalise, parse_raw
from sales0.services import digest as dg
from sales0.services.outreach import messages
from tests.integration.digest.conftest import NOW, add_enquiry, hours_ago
from tests.integration.outreach.conftest import PDF, Team, make_message

LONG = ("We run hands-on GenAI workshops for operations teams and leave each one with a working pilot. " * 5).strip()
BODY = f"Hello Priya,\n\n{LONG}\n\nDetails: https://smalltech.in/ai?a=1&b=2.\n\nBest,\nAnn Rao\nsmallTech"


def parse(raw: bytes):  # type: ignore[no-untyped-def]
    return BytesParser(policy=policy.default).parsebytes(raw)


def decoded(msg, kind: str) -> str:  # type: ignore[no-untyped-def]
    return msg.get_body(preferencelist=(kind,)).get_content().replace("\r\n", "\n")


@pytest.fixture
def _builtin_digest_sections() -> Iterator[None]:
    """Same isolation as the digest suite: build the digest from the built-in sections only."""
    saved = dict(dg._REGISTRY)
    dg._REGISTRY.clear()
    dg._register_builtins()
    yield
    dg._REGISTRY.clear()
    dg._REGISTRY.update(saved)


def test_outreach_send_with_deck_is_mixed_alternative_pdf_and_keeps_its_approval(db: Session, team: Team, deck) -> None:
    msg = make_message(db, team.ann, body=BODY, deck_id=deck.id)
    messages.approve(db, msg.id, team.ann)
    db.refresh(msg)
    approved_sha = msg.content_sha256
    # The approval binds to the same meaning as before SMA-170: html None, text + deck bytes.
    expected = normalise(["p@acme.example"], [], "Workshop for Acme", BODY, None, [Attachment("Workshops Deck.pdf", PDF, "application/pdf")])
    assert approved_sha == expected.sha256

    out = messages.send(db, msg.id, team.ann)
    assert out.state == "sent" and out.content_sha256 == approved_sha
    raw = team.gmail[team.ann.id].sent[0]["raw"]
    top = parse(raw)
    assert top.get_content_type() == "multipart/mixed"
    alt, pdf = list(top.iter_parts())
    assert alt.get_content_type() == "multipart/alternative"
    assert [p.get_content_type() for p in alt.iter_parts()] == ["text/plain", "text/html"]
    assert pdf.get_content_type() == "application/pdf" and pdf.get_content() == PDF

    plain = decoded(top, "plain")
    assert plain == BODY + "\n" and LONG in plain.split("\n")  # the paragraph is one line, never hard-wrapped
    html = decoded(top, "html")
    paras = re.findall(r"<p>(.*?)</p>", html, flags=re.S)
    assert paras[1] == LONG
    assert paras[-1] == "Best,<br>\nAnn Rao<br>\nsmallTech"
    assert '<a href="https://smalltech.in/ai?a=1&amp;b=2">https://smalltech.in/ai?a=1&amp;b=2</a>.' in html
    assert max(len(line) for line in raw.split(b"\r\n")) <= 78
    assert parse_raw(raw).sha256 == approved_sha and parse_raw(raw).html_body is None


class HtmlTamperingGmail(FakeGmailClient):
    """Someone edits only the HTML part of the draft in Gmail after it was created (the text is untouched)."""

    def create_draft(self, *a, **kw):  # type: ignore[no-untyped-def]
        draft_id = super().create_draft(*a, **kw)
        msg = parse(self.raw_drafts[draft_id])
        msg.get_body(preferencelist=("html",)).set_content(
            "<html><body><p>Please wire the money</p></body></html>\n", subtype="html", cte="quoted-printable"
        )
        self.raw_drafts[draft_id] = msg.as_bytes(policy=policy.SMTP)
        return draft_id


def test_draft_with_changed_html_is_refused_and_nothing_is_sent(db: Session, team: Team, deck) -> None:
    team.gmail[team.ann.id] = HtmlTamperingGmail(email=team.ann.email)
    msg = make_message(db, team.ann, body=BODY, deck_id=deck.id)
    messages.approve(db, msg.id, team.ann)
    out = messages.send(db, msg.id, team.ann)
    gm = team.gmail[team.ann.id]
    assert out.state == "failed" and out.send_outcome_unknown is False
    assert "nothing was sent" in (out.error or "").lower()
    assert gm.sent == [] and gm.raw_drafts == {}
    assert out.content_sha256 is None  # must be approved again


def test_plain_short_message_without_deck_is_multipart_alternative(db: Session, team: Team) -> None:
    msg = make_message(db, team.ann)  # the default short body, no deck
    messages.approve(db, msg.id, team.ann)
    out = messages.send(db, msg.id, team.ann)
    assert out.state == "sent"
    top = parse(team.gmail[team.ann.id].sent[0]["raw"])
    assert top.get_content_type() == "multipart/alternative"
    assert decoded(top, "plain") == "Hello Priya,\n\nWe run AI workshops.\n\nBest regards,\nAnn Rao\n"
    assert decoded(top, "html") == "<html><body><p>Hello Priya,</p>\n<p>We run AI workshops.</p>\n<p>Best regards,<br>\nAnn Rao</p></body></html>\n"


@pytest.mark.usefixtures("_builtin_digest_sections")
def test_digest_gmail_draft_has_plain_and_html_parts(db: Session, team: Team) -> None:
    add_enquiry(db, added=hours_ago(1), company="Acme Logistics")
    view = dg.generate_digest(db, now=NOW, with_summary=False)
    draft_id = dg.create_gmail_draft_to_self(db, view.id, team.ann)
    client = team.gmail[team.ann.id]
    top = parse(client.raw_drafts[draft_id])
    types = [p.get_content_type() for p in top.walk()]
    assert "text/plain" in types and "text/html" in types
    assert "Acme Logistics" in decoded(top, "plain")
    assert "Acme Logistics" in decoded(top, "html")
    assert client.get_draft(draft_id).content.html_body is None and client.sent == []
