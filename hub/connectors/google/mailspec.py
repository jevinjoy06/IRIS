"""Pure validation of outgoing mail. The approval card and the sender both call ``parse``, so the
recipients/subject/body the user reads are exactly the ones that go out."""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.policy import SMTP
from typing import Any

from hub.connectors.google import config as cfg
from hub.connectors.google import util
from hub.connectors.google.errors import ToolInputError


@dataclass(frozen=True)
class Mail:
    to: tuple[str, ...]
    cc: tuple[str, ...]
    subject: str
    body: str
    reply_to_message: str = ""        # Gmail message id (replies only)
    extra: dict = field(default_factory=dict, compare=False)

    @property
    def recipients(self) -> tuple[str, ...]:
        return self.to + self.cc


def parse(args: dict, *, for_send: bool = True, require_recipients: bool = True) -> Mail:
    if args.get("bcc"):
        raise ToolInputError("Bcc is not supported: every recipient must be visible on the approval card.")
    max_r = cfg.MAX_SEND_RECIPIENTS if for_send else 20
    to = util.email_list(args.get("to"), "to", max_items=max_r)
    cc = util.email_list(args.get("cc"), "cc", max_items=max_r)
    allr = [a.lower() for a in to + cc]
    if len(set(allr)) != len(allr):
        cc = [c for c in cc if c.lower() not in {t.lower() for t in to}]
    if require_recipients and not to:
        raise ToolInputError("'to' needs at least one recipient.")
    if for_send and len(to) + len(cc) > cfg.MAX_SEND_RECIPIENTS:
        raise ToolInputError(f"At most {cfg.MAX_SEND_RECIPIENTS} recipients per message.")
    subject = util.no_control(util.as_text(args, "subject", required=True, max_len=300, single_line=True), "subject")
    body = util.as_text(args, "body", required=True, max_len=10 * cfg.MAX_BODY_BYTES)
    if len(body.encode("utf-8")) > cfg.MAX_BODY_BYTES:
        raise ToolInputError(f"The message body is too large ({len(body.encode('utf-8')) // 1024} KB; the limit is "
                             f"{cfg.MAX_BODY_BYTES // 1024} KB). Shorten it.")
    util.no_control(body.replace("\r", "").replace("\n", " ").replace("\t", " "), "body")
    return Mail(tuple(to), tuple(cc), subject, body)


def build_raw(mail: Mail, *, in_reply_to: str = "", references: str = "") -> str:
    """Base64url RFC 822 message. Re-parsed by ``verify`` before anything is sent."""
    msg = EmailMessage(policy=SMTP)
    if mail.to:
        msg["To"] = ", ".join(mail.to)
    if mail.cc:
        msg["Cc"] = ", ".join(mail.cc)
    msg["Subject"] = mail.subject
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = (references + " " + in_reply_to).strip()
    msg.set_content(mail.body)
    return base64.urlsafe_b64encode(bytes(msg)).decode()


def verify(raw: str, mail: Mail) -> None:
    """Last gate before sending: the bytes about to leave must name exactly the approved recipients,
    no Bcc, and carry the approved subject."""
    import email
    import email.policy
    from email.utils import getaddresses
    data = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    parsed = email.message_from_bytes(data, policy=email.policy.default)
    seen = [a.lower() for _, a in getaddresses([str(parsed.get_all(h, [""])[0]) for h in ("To", "Cc", "Bcc") if parsed.get(h)])]
    if parsed.get("Bcc") or sorted(seen) != sorted(a.lower() for a in mail.recipients):
        raise ToolInputError("Internal check failed: the message recipients differ from the approved ones. Not sent.")
    if str(parsed.get("Subject", "")) != mail.subject:
        raise ToolInputError("Internal check failed: the subject differs from the approved one. Not sent.")


def card_text(headline: str, mail: Mail, *, extra_rows: list[tuple[str, str]] | None = None) -> str:
    rows = [("To", ", ".join(mail.to)), ("Cc", ", ".join(mail.cc)), ("Subject", mail.subject), *(extra_rows or [])]
    return util.card(headline, rows, body_label="Message", body=mail.body)
