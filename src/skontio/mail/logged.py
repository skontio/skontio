"""Every outgoing mail leaves a line in the container log: what kind, to whom, and whether it was accepted.

Logs get copied around when something is wrong, so addresses are shortened and neither subject nor text
is written. Who exactly got what is kept in Skontio itself (Postausgang, Rundnachricht).
"""

from __future__ import annotations

import logging
import re

log = logging.getLogger("skontio.mail")

ADDRESS = re.compile(r"([^\s@<>\"',;:])[^\s@<>\"',;:]*@([^\s<>\"',;:]+)")


def masked(text: str) -> str:
    return ADDRESS.sub(r"\1***@\2", text)


def send(message, *, kind: str) -> None:
    """``message.send()`` with a log line; errors are passed on unchanged."""
    to = masked(", ".join(message.recipients())) or "-"
    try:
        message.send()
    except Exception as exc:
        log.warning("Mail nicht verschickt: art=%s an=%s fehler=%s", kind, to, masked(f"{type(exc).__name__}: {exc}"))
        raise
    log.info("Mail an den Mailserver übergeben: art=%s an=%s", kind, to)
