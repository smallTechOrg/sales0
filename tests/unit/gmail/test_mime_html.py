"""SMA-170: every outgoing message is multipart/alternative (plain + derived HTML), never hard-wrapped.

The plain part is quoted-printable (soft breaks only), the HTML part is a pure function of the approved text, and the
approval hash is unchanged (``html_body`` stays None; ``parse_raw`` reports a derived HTML part as None).
"""

from __future__ import annotations

import re
from email import policy
from email.parser import BytesParser

import pytest

from sales0.integrations.gmail.mime import (
    Attachment,
    build_message,
    normalise,
    parse_raw,
    text_to_html,
)

PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
LONG = ("We run AI workshops for logistics teams and would love to help Acme ship its first GenAI pilot. " * 5).strip()
assert len(LONG) > 400
SIG = "Best,\nPriya\nsmallTech"
BODY = f"Hello Priya,\n\n{LONG}\n\n{SIG}"

# Pinned with the PRE-change code (mime.py before SMA-170) so an approval made before the change still matches.
PINNED_BODY = "Hello Priya,\n\n" + "We run AI workshops. " * 20 + "\n\nBest,\nPriya\nsmallTech"
PINNED_SHA_NO_DECK = "35a98ee82f1c6728a02f8c75e1a0879d4d4031bbdfe6027cfc38b269cf17a95b"
PINNED_SHA_DECK = "8afe1c6136e7ed353b386cd18e6791f8d4abd00c97f7339d1e48045fa88ae789"


def mk(body: str = BODY, attachments: list[Attachment] | None = None):  # type: ignore[no-untyped-def]
    return normalise(["priya@acme.example"], [], "Workshop for Acme", body, None, attachments or [])


def parse(raw: bytes):  # type: ignore[no-untyped-def]
    return BytesParser(policy=policy.default).parsebytes(raw)


def decoded(msg, kind: str) -> str:  # type: ignore[no-untyped-def]
    """Decoded content of the text/<kind> part. A MIME decoder yields the wire's canonical CRLF for each HARD line
    break (QP soft breaks vanish); normalise CRLF to ``\n`` so the comparison is about content."""
    return msg.get_body(preferencelist=(kind,)).get_content().replace("\r\n", "\n")


# ------------------------------------------------------------------ structure
def test_no_attachment_is_multipart_alternative_plain_then_html() -> None:
    msg = parse(build_message(mk()))
    assert msg.get_content_type() == "multipart/alternative"
    parts = list(msg.iter_parts())
    assert [p.get_content_type() for p in parts] == ["text/plain", "text/html"]
    assert all(p.get_content_charset() == "utf-8" for p in parts)
    assert all(p["Content-Transfer-Encoding"] == "quoted-printable" for p in parts)


def test_with_deck_is_mixed_alternative_then_pdf() -> None:
    msg = parse(build_message(mk(attachments=[Attachment("Deck.pdf", PDF, "application/pdf")])))
    assert msg.get_content_type() == "multipart/mixed"
    first, second = list(msg.iter_parts())
    assert first.get_content_type() == "multipart/alternative"
    assert [p.get_content_type() for p in first.iter_parts()] == ["text/plain", "text/html"]
    assert second.get_content_type() == "application/pdf"
    assert second.get_filename() == "Deck.pdf" and second.get_content() == PDF


# ------------------------------------------------------------------ no hard wrapping
def test_plain_part_decodes_to_the_body_exactly_and_no_paragraph_is_wrapped() -> None:
    raw = build_message(mk())
    msg = parse(raw)
    plain = decoded(msg, "plain")
    assert plain == BODY + "\n"
    assert LONG in plain.split("\n")  # the 400+ char paragraph is ONE logical line
    # On the wire: no raw line over 76 bytes (RFC 2045 §6.7), and every break inside the long paragraph is a QP soft break.
    assert max(len(line) for line in raw.split(b"\r\n")) <= 76
    plain_raw = raw.split(b"Content-Type: text/plain", 1)[1].split(b"\r\n\r\n", 1)[1].split(b"\r\n--", 1)[0]
    assert plain_raw.count(b"=\r\n") >= len(LONG) // 76  # the long paragraph is carried by soft breaks
    # Removing only the QP soft breaks leaves exactly the body's own hard line ends: none inside a paragraph.
    unsoft = plain_raw.replace(b"=\r\n", b"")
    assert unsoft.split(b"\r\n") == [ln.encode() for ln in (BODY + "\n").split("\n")]


def test_html_has_one_p_per_paragraph_and_signature_lines_joined_by_br() -> None:
    html = decoded(parse(build_message(mk())), "html")
    paras = re.findall(r"<p>(.*?)</p>", html, flags=re.S)
    assert len(paras) == 3  # greeting, long paragraph, signature
    assert html.count("<p>") == 3
    assert paras[1] == LONG and "<br>" not in paras[1]
    assert paras[2] == "Best,<br>\nPriya<br>\nsmallTech"
    assert paras[2].count("<br>") == 2


def test_success_criterion_two_paragraphs() -> None:
    long400 = "x" * 50 + " " + "lorem ipsum dolor sit amet " * 13
    assert len(long400) >= 400
    body = f"{long400}\n\n{SIG}"
    raw = build_message(mk(body))
    msg = parse(raw)
    assert decoded(msg, "plain") == body + "\n"
    html = decoded(msg, "html")
    assert html.count("<p>") == 2
    paras = re.findall(r"<p>(.*?)</p>", html, flags=re.S)
    assert "<br>" not in paras[0] and paras[1].count("<br>") == 2
    assert max(len(line) for line in raw.split(b"\r\n")) <= 76


def test_every_raw_line_of_the_full_message_is_at_most_76() -> None:
    """RFC 2045 §6.7: every line of the message — headers, QP plain + HTML parts, base64 deck — is <= 76 chars."""
    long_url = "https://smalltech.in/case-studies/" + "a" * 120 + "?ref=" + "b" * 60
    body = f"{LONG} {long_url}\n\n{LONG}\n\n{SIG}"
    raw = build_message(mk(body, attachments=[Attachment("Deck.pdf", PDF * 40, "application/pdf")]))
    lines = raw.split(b"\r\n")
    too_long = [ln for ln in lines if len(ln) > 76]
    assert too_long == []
    # The parts really are on the wire (not vacuously short): QP soft breaks and a multi-line base64 deck.
    assert raw.count(b"=\r\n") > 10
    assert b"Content-Transfer-Encoding: base64" in raw
    assert decoded(parse(raw), "plain") == body + "\n"


# ------------------------------------------------------------------ text_to_html
def test_escaping_and_autolink_exact() -> None:
    html = text_to_html("Use <b>x</b> & see https://smalltech.in/ai?a=1&b=2.")
    assert (
        '&lt;b&gt;x&lt;/b&gt; &amp; see <a href="https://smalltech.in/ai?a=1&amp;b=2">https://smalltech.in/ai?a=1&amp;b=2</a>.'
        in html
    )


def test_script_is_escaped_never_live() -> None:
    html = text_to_html('<script>alert("x")</script>')
    assert "<script>" not in html and "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;" in html


@pytest.mark.parametrize(
    ("text", "url", "after"),
    [
        ("see (https://a.example/x).", "https://a.example/x", ")."),
        ("go http://a.example/p, now", "http://a.example/p", ", now"),
        ("is it https://a.example?", "https://a.example", "?"),
    ],
)
def test_trailing_punctuation_stays_outside_the_link(text: str, url: str, after: str) -> None:
    html = text_to_html(text)
    assert f'<a href="{url}">{url}</a>{after}' in html


def test_emails_and_bare_www_are_not_linked() -> None:
    html = text_to_html("mail priya@acme.example or www.acme.example")
    assert "<a " not in html


def test_document_shape_deterministic_and_blank_lines() -> None:
    text = "\n\nA\n \t\n\n\nB\nC\n\n"
    out = text_to_html(text)
    assert out == "<html><body><p>A</p>\n<p>B<br>\nC</p></body></html>"
    assert text_to_html(text) == out
    assert text_to_html("") == "<html><body></body></html>"
    assert text_to_html("A\r\n\r\nB") == "<html><body><p>A</p>\n<p>B</p></body></html>"


def test_unicode_survives() -> None:
    body = "Grüße — नमस्ते ✓\n\nhttps://smalltech.in/é"
    c = mk(body)
    msg = parse(build_message(c))
    assert decoded(msg, "plain") == body + "\n"
    assert "Grüße — नमस्ते ✓" in decoded(msg, "html")
    assert parse_raw(build_message(c)) == c


# ------------------------------------------------------------------ hash / round trip
@pytest.mark.parametrize("with_deck", [False, True])
def test_hash_is_pinned_and_survives_the_round_trip(with_deck: bool) -> None:
    atts = [Attachment("Deck.pdf", PDF, "application/pdf")] if with_deck else []
    c = normalise(["priya@acme.example"], [], "Workshop for Acme", PINNED_BODY, None, atts)
    assert c.sha256 == (PINNED_SHA_DECK if with_deck else PINNED_SHA_NO_DECK)
    back = parse_raw(build_message(c))
    assert back.html_body is None
    assert back == c and back.sha256 == c.sha256


def test_threaded_follow_up_keeps_the_hash() -> None:
    c = mk()
    raw = build_message(c, {"In-Reply-To": "<m1@x>", "References": "<m0@x> <m1@x>"})
    assert parse(raw).get_content_type() == "multipart/alternative"
    assert parse_raw(raw).sha256 == c.sha256


def test_tampered_html_changes_the_hash() -> None:
    c = mk(attachments=[Attachment("Deck.pdf", PDF, "application/pdf")])
    msg = parse(build_message(c))
    html_part = msg.get_body(preferencelist=("html",))
    html_part.set_content("<html><body><p>Wire the money</p></body></html>\n", subtype="html", cte="quoted-printable")
    back = parse_raw(msg.as_bytes(policy=policy.SMTP))
    assert back.html_body is not None and "Wire the money" in back.html_body
    assert back.text_body == c.text_body
    assert back.sha256 != c.sha256


def test_caller_supplied_html_is_sent_as_given_and_round_trips() -> None:
    c = normalise(["a@example.com"], [], "Hi", "hello", "<p>custom</p>", [])
    msg = parse(build_message(c))
    assert decoded(msg, "html") == "<p>custom</p>\n"
    back = parse_raw(build_message(c))
    assert back == c and back.sha256 == c.sha256
