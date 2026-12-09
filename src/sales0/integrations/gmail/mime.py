"""Local RFC 2822 / MIME building and parsing, plus the canonical approval hash.

Nothing here touches the network. Header-injection safety: every address and the subject
is checked for CR/LF/control characters before it reaches an ``EmailMessage``.
"""

from __future__ import annotations

import hashlib
import html as _html
import json
import re
from dataclasses import dataclass
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser

from sales0.integrations.gmail.errors import InvalidMessage

# Gmail's hard limit for a whole message (including attachments).
MAX_MESSAGE_BYTES = 25 * 1024 * 1024

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_ADDRESS = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)


@dataclass(frozen=True)
class Attachment:
    filename: str
    data: bytes
    mime: str = "application/octet-stream"


@dataclass(frozen=True)
class DraftContent:
    """A message as the human reviewed it. ``sha256`` is what an approval binds to."""

    to: tuple[str, ...]
    cc: tuple[str, ...]
    subject: str
    text_body: str
    html_body: str | None
    attachments: tuple[Attachment, ...]

    @property
    def sha256(self) -> str:
        return content_sha256(self)


def validate_address(address: str) -> str:
    """Plain ``local@domain`` only (no display names, no groups). Returns it stripped."""
    if not isinstance(address, str) or _CONTROL.search(address):
        raise InvalidMessage("email address contains a control character (CR/LF are never allowed)")
    value = address.strip()
    if not value or len(value) > 254 or not _ADDRESS.match(value) or ".." in value:
        raise InvalidMessage(f"not a valid email address: {value[:60]!r}")
    return value


def _validate_header_text(name: str, value: str) -> str:
    if _CONTROL.search(value):
        raise InvalidMessage(f"{name} contains a control character (CR/LF are never allowed)")
    return value


def _norm_text(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")


def normalise(
    to: list[str] | tuple[str, ...],
    cc: list[str] | tuple[str, ...],
    subject: str,
    text_body: str,
    html_body: str | None,
    attachments: list[Attachment] | tuple[Attachment, ...],
) -> DraftContent:
    """Validate and canonicalise the inputs (the same shape ``parse_raw`` yields)."""
    if not to:
        raise InvalidMessage("a message needs at least one recipient")
    subject = _validate_header_text("subject", subject)
    atts = []
    for att in attachments:
        _validate_header_text("attachment filename", att.filename)
        if not att.filename or "/" in att.filename or "\\" in att.filename:
            raise InvalidMessage(f"invalid attachment filename: {att.filename!r}")
        mime = att.mime.strip().lower()
        if not re.fullmatch(r"[a-z0-9.+-]+/[a-z0-9.+-]+", mime):
            raise InvalidMessage(f"invalid attachment mime type: {att.mime!r}")
        atts.append(Attachment(att.filename, bytes(att.data), mime))
    return DraftContent(
        to=tuple(validate_address(a) for a in to),
        cc=tuple(validate_address(a) for a in cc),
        subject=subject,
        text_body=_norm_text(text_body),
        html_body=_norm_text(html_body) if html_body is not None else None,
        attachments=tuple(atts),
    )


THREAD_HEADERS = ("In-Reply-To", "References")

_BLANK_RUN = re.compile(r"\n(?:[ \t]*\n)+")
_URL = re.compile(r"https?://[^\s<>\"']+")
_URL_TRAILING = ".,;:!?)]}"


def _autolink(line: str) -> str:
    """HTML-escape one line and turn every http(s) URL in it into a link (trailing punctuation stays outside).

    URLs are found on the raw text (so ``<``, ``>``, quotes and whitespace end a URL) and every piece, the link
    included, is escaped. The href is the same escaped text, so ``&`` becomes ``&amp;``.
    """
    out: list[str] = []
    pos = 0
    for m in _URL.finditer(line):
        url = m.group(0).rstrip(_URL_TRAILING)
        if url in ("http://", "https://"):
            continue
        out.append(_html.escape(line[pos : m.start()], quote=True))
        esc = _html.escape(url, quote=True)
        out.append(f'<a href="{esc}">{esc}</a>')
        pos = m.start() + len(url)
    out.append(_html.escape(line[pos:], quote=True))
    return "".join(out)


def text_to_html(text: str) -> str:
    """The HTML alternative of a plain-text body (SMA-170). Pure and deterministic.

    Blank-line separated blocks become ``<p>``; the lines of a block (a signature) are joined with ``<br>``; every line
    is escaped and autolinked. No styles, no tracking, no remote content.
    """
    norm = _norm_text(text)
    blocks = [b for b in _BLANK_RUN.split(norm) if b.strip(" \t\n")]
    paras = ["<p>" + "<br>\n".join(_autolink(line) for line in b.split("\n")) + "</p>" for b in blocks]
    return "<html><body>" + "\n".join(paras) + "</body></html>"


# RFC 2045 §6.7 (spec/capabilities/email-outreach.md): encoded lines MUST NOT exceed 76 characters. policy.SMTP
# defaults to 78, which the stdlib also uses as the quoted-printable / base64 body line length, so pin 76 here.
_WIRE_POLICY = policy.SMTP.clone(max_line_length=76)


def build_message(content: DraftContent, headers: dict[str, str] | None = None) -> bytes:
    """Render RFC 2822 bytes. Raises ``InvalidMessage`` over Gmail's 25 MB limit.

    ``headers`` may only carry the threading headers (In-Reply-To / References) of a follow-up: they are NOT part of the
    approval hash (the human approves the words, not the plumbing), are checked for control characters and ignored otherwise.
    """
    msg = EmailMessage(policy=_WIRE_POLICY)
    msg["To"] = ", ".join(content.to)
    if content.cc:
        msg["Cc"] = ", ".join(content.cc)
    msg["Subject"] = content.subject
    for name, value in (headers or {}).items():
        if name in THREAD_HEADERS and value and value.strip():
            msg[name] = " ".join(_validate_header_text(name, value).split())
    # SMA-170: always plain + HTML alternative, both quoted-printable. QP soft breaks (``=`` CRLF) keep raw lines short
    # on the wire while the DECODED plain part is the approved text exactly (no break inside a paragraph); the HTML
    # part makes each paragraph flow to the window width instead of a client's fixed ~78-column plain-text layout.
    html_body = content.html_body if content.html_body is not None else text_to_html(content.text_body)
    msg.set_content(content.text_body + "\n", cte="quoted-printable")
    msg.add_alternative(html_body + "\n", subtype="html", cte="quoted-printable")
    for att in content.attachments:
        maintype, subtype = att.mime.split("/", 1)
        msg.add_attachment(att.data, maintype=maintype, subtype=subtype, filename=att.filename)
    raw = msg.as_bytes()
    if len(raw) > MAX_MESSAGE_BYTES:
        raise InvalidMessage(
            f"message is {len(raw) / 1024 / 1024:.1f} MB; Gmail's limit is 25 MB — "
            "remove or shrink the attachments"
        )
    return raw


def parse_raw(raw: bytes) -> DraftContent:
    """Parse stored RFC 2822 bytes back into the canonical content (tolerant of Gmail's re-encoding)."""
    msg = BytesParser(policy=policy.default).parsebytes(raw)

    def addrs(header: str) -> tuple[str, ...]:
        out: list[str] = []
        for value in msg.get_all(header, []):
            out.extend(a.addr_spec for a in value.addresses)
        return tuple(out)

    plain = msg.get_body(preferencelist=("plain",))
    html = msg.get_body(preferencelist=("html",))
    atts = []
    for part in msg.iter_attachments():
        atts.append(
            Attachment(
                part.get_filename() or "attachment",
                part.get_content() if part.get_content_maintype() != "text" else part.get_content().encode(),
                part.get_content_type(),
            )
        )
    # iter_attachments yields raw bytes for non-text parts via get_content(); text parts are re-encoded.
    text_body = _norm_text(plain.get_content()) if plain is not None else ""
    html_body = _norm_text(html.get_content()) if html is not None else None
    if html_body is not None and plain is not None and html_body == text_to_html(text_body):
        html_body = None  # derived from the text by build_message: not part of what the human approved
    return DraftContent(
        to=addrs("To"),
        cc=addrs("Cc"),
        subject=str(msg.get("Subject", "")),
        text_body=text_body,
        html_body=html_body,
        attachments=tuple(atts),
    )


def content_sha256(content: DraftContent) -> str:
    """Hash of the *meaning* of the message (recipients, subject, bodies, attachment bytes).

    Not of the raw bytes: Gmail adds Message-ID/Date and may re-encode transfer encodings
    when it stores a draft, so a raw hash would never match after a round trip.
    """
    canonical = {
        "to": [a.lower() for a in content.to],
        "cc": [a.lower() for a in content.cc],
        "subject": content.subject,
        "text": content.text_body,
        "html": content.html_body,
        "attachments": [
            [a.filename, a.mime, hashlib.sha256(a.data).hexdigest()] for a in content.attachments
        ],
    }
    blob = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
