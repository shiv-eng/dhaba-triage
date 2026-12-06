"""Language detection fallback and the system-owned parts of the reply.

The sentence that tells a customer what happens to their money is never written
by the model. It is chosen here from the policy decision, so the reply cannot
promise a refund that the gate did not approve.
"""

from __future__ import annotations

import re

from .models import Category, Language, Refund, RefundDecision

_DEVANAGARI = re.compile(r"[\u0900-\u097F]")
_HINGLISH_WORDS = {
    "bhai", "maine", "kiya", "kar", "karo", "gaya", "gayi", "nahi", "nahin", "hai", "hain",
    "abhi", "paisa", "paise", "jaldi", "mera", "meri", "mujhe", "kya", "kyun", "raha", "rahi", "hoon",
    "sakta", "sakti", "bhej", "wapas", "kab", "aur", "lekin", "bhi",
}


def guess_language(text: str) -> Language:
    if _DEVANAGARI.search(text):
        return Language.HI
    words = re.findall(r"[a-z]+", text.lower())
    if sum(w in _HINGLISH_WORDS for w in words) >= 2:
        return Language.HINGLISH
    return Language.EN


_REFUND_LINES: dict[RefundDecision, dict[Language, str]] = {
    RefundDecision.APPROVED: {
        Language.EN: "We have approved a refund of Rs {amount}. It reaches your original payment method in 5-7 working days.",
        Language.HINGLISH: "Aapka Rs {amount} ka refund approve ho gaya hai. 5-7 working days mein original payment method mein aa jayega.",
    },
    RefundDecision.HUMAN_REVIEW: {
        Language.EN: "A member of our billing team is reviewing the charge and will write back to you within 24 hours.",
        Language.HINGLISH: "Hamari billing team is charge ko check kar rahi hai aur 24 ghante mein aapko reply karegi.",
    },
}

_DENIAL_EXPLANATIONS: dict[str, dict[Language, str]] = {
    "R-DUP-NOT-CAPTURED": {
        Language.EN: "We checked: only one of those payments went through. The other attempt failed and was not charged; if your bank shows a hold for it, the bank releases it automatically.",
        Language.HINGLISH: "Humne check kiya: sirf ek payment successful hua hai. Doosra attempt fail hua tha aur charge nahi hua; agar bank mein hold dikh raha hai to bank khud release kar dega.",
    },
}
_DEFAULT_DENIAL = {
    Language.EN: "Based on your account's billing history this charge is not eligible for a refund, but we are happy to help with anything else.",
    Language.HINGLISH: "Aapke account ki billing history ke hisaab se yeh charge refund ke liye eligible nahi hai, lekin kisi aur cheez mein madad chahiye to batayein.",
}


def _pick(table: dict[Language, str], language: Language) -> str:
    return table.get(language) or table[Language.EN]


def refund_sentence(refund: Refund, language: Language) -> str | None:
    if refund.decision is RefundDecision.NONE:
        return None
    if refund.decision is RefundDecision.DENIED:
        return _pick(_DENIAL_EXPLANATIONS.get(refund.policy_rule, _DEFAULT_DENIAL), language)
    return _pick(_REFUND_LINES[refund.decision], language).format(amount=refund.amount_inr)


_FALLBACK_BODIES: dict[Category, dict[Language, str]] = {
    Category.TECHNICAL: {
        Language.EN: "Sorry about the trouble with the app. We've passed the details to our engineering team.",
        Language.HINGLISH: "App mein problem ke liye sorry. Humne details engineering team ko bhej di hain.",
    },
}
_GENERIC_FALLBACK = {
    Language.EN: "Thanks for writing to Dhaba support. We've received your message and a member of our team will get back to you shortly.",
    Language.HINGLISH: "Dhaba support ko likhne ke liye shukriya. Humein aapka message mil gaya hai, hamari team jaldi aapse contact karegi.",
}


def fallback_body(category: Category, language: Language) -> str:
    return _pick(_FALLBACK_BODIES.get(category, _GENERIC_FALLBACK), language)


def compose(body: str, refund: Refund, language: Language) -> str:
    line = refund_sentence(refund, language)
    return f"{body.strip()}\n\n{line}" if line else body.strip()
