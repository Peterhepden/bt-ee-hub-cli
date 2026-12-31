"""Making text from the network safe to show.

Device names, log lines and rule descriptions are chosen by whatever is on the
network. They must not move the cursor, change colours, add a line of their own
to a notification, or read differently from what they are.
"""

from __future__ import annotations

import re

# C0/C1 controls (terminal escapes, newlines), zero-width characters, line and
# paragraph separators, the marks that reverse the reading direction, and the
# code points that are no characters at all (U+FFFE, U+FFFF, half a surrogate
# pair): XML can't hold those, and a Windows toast is XML.
_UNSAFE = re.compile(
    "[\x00-\x1f\x7f-\x9f\u061c\u200b-\u200f\u2028-\u202e\u2060-\u2069"
    "\ufeff\ufff9-\ufffb\ufffe\uffff\ud800-\udfff]"
)


def clean(value: object) -> str:
    """One line of plain text: anything unsafe becomes a space."""
    return _UNSAFE.sub(" ", str(value))
