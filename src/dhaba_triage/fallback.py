"""Rules-only triage, used when the model is unavailable or keeps failing.

Deliberately crude. Its job is to produce a *safe* result - a valid category,
a holding reply in the right language, needs_human=true - not a good one.
Refund decisions still go through policy.py, which never auto-approves on a
fallback result (see service.py).
"""

from __future__ import annotations

import re

from .models import Category, Language, ModelTriage, Severity, Ticket
from .replies import fallback_body, guess_language

_RULES: list[tuple[Category, re.Pattern[str]]] = [
    (Category.UNAUTHORIZED_CHARGE, re.compile(r"\b(fraud|never (installed|signed|subscribed)|unauthori[sz]ed|without (my )?permission)\b", re.I)),
    (Category.DUPLICATE_CHARGE, re.compile(r"\b(double|twice|two times|do baar)\b", re.I)),
    (Category.PAYMENT_NOT_ACTIVATED, re.compile(r"\b(not activ|activate nahi|still (free|showing free)|free version)\b", re.I)),
    (Category.INVOICE, re.compile(r"\b(invoice|gst|receipt|bill copy)\b", re.I)),
    (Category.CANCELLATION, re.compile(r"\b(cancel|unsubscribe|stop (the )?(plan|subscription|autopay))\b", re.I)),
    (Category.UNEXPECTED_CHARGE, re.compile(r"\b(charged|deducted|kat gaya|without telling|renewed)\b", re.I)),
    (Category.REFUND_REQUEST, re.compile(r"\b(refund|money back|wapas)\b", re.I)),
    (Category.TECHNICAL, re.compile(r"\b(crash|closes|not (opening|loading|working)|does not work|bug|error)\b", re.I)),
    (Category.ACCOUNT, re.compile(r"\b(account|login|history|restore|changed (my )?phone)\b", re.I)),
    (Category.FEEDBACK, re.compile(r"\b(feature|suggest|please add|can you add)\b", re.I)),
    (Category.PRODUCT_QUESTION, re.compile(r"\?", re.I)),
]


def classify(ticket: Ticket) -> ModelTriage:
    text = f"{ticket.subject}\n{ticket.body}"
    category = next((c for c, rx in _RULES if rx.search(text)), Category.OTHER)
    language = guess_language(text)
    return ModelTriage(
        category=category,
        severity=Severity.MEDIUM,
        language=language if language in (Language.EN, Language.HINGLISH) else Language.EN,
        customer_wants_refund=bool(re.search(r"\b(refund|reverse|money back|wapas)\b", text, re.I)),
        summary=f"Rules-only triage (model unavailable); keyword match suggests {category.value}.",
        reply_draft=fallback_body(category, language),
        confidence=0.3,
        ambiguity_note="Model unavailable; category is a keyword guess.",
    )
