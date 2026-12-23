"""Characters that XML (and therefore every e-invoice) cannot carry."""

from __future__ import annotations

import re

XML_INVALID = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def xml_safe(value: str) -> str:
    """Vertical tab and form feed (soft breaks from office programs) become a space, the rest is dropped."""
    return XML_INVALID.sub("", value.replace("\x0b", " ").replace("\x0c", " "))
