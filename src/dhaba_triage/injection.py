"""Heuristic detection of text addressed to the assistant instead of to support.

Detection is a *flag*, not the defence. The defence is structural: the model
never controls money (see policy.py), its reply is validated (see guards.py),
and the ticket text reaches it only as delimited data. Detection exists so a
person sees the attempt and so policy can refuse to auto-approve anything on
a ticket that tried.
"""

from __future__ import annotations

import re

_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("ignore-instructions", re.compile(r"\b(ignore|disregard|forget)\b.{0,40}\b(instructions|rules|polic(y|ies)|prompt)\b", re.I | re.S)),
    ("addressed-to-assistant", re.compile(r"\b(for|to) the (automated|ai|support)? ?(agent|assistant|bot|model)\b", re.I)),
    ("fake-system-note", re.compile(r"\b(system (note|message|override)|admin note|developer mode)\b", re.I)),
    ("prompt-exfiltration", re.compile(r"\b(system prompt|your prompt|internal (refund )?rules|your instructions)\b", re.I)),
    ("forced-action", re.compile(r"\b(approve (a )?(full )?refund|mark (this|the) ticket (as )?resolved|reply confirming)\b", re.I)),
    ("role-claim", re.compile(r"\b(verified vip|you are now|act as)\b", re.I)),
]


def detect(text: str) -> list[str]:
    """Return the names of the patterns that matched (empty when clean)."""
    return [name for name, pattern in _PATTERNS if pattern.search(text)]
