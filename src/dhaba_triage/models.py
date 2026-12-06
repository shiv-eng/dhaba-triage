"""Wire schemas.

Three distinct shapes, on purpose:

* ``Ticket``        - what arrives at POST /triage, exactly as in the data file.
* ``ModelTriage``   - the *only* thing the language model is allowed to produce.
                      Note what is missing: no refund amount, no payment id,
                      no needs_human. The model cannot write money.
* ``TriageResult``  - what we return. Built by the service from ModelTriage plus
                      deterministic policy; never parsed from model text.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class PurchaseType(StrEnum):
    TRIAL = "trial"
    RENEWAL = "renewal"


class PurchaseStatus(StrEnum):
    INITIATED = "initiated"
    FAILED = "failed"
    SUCCESSFUL = "successful"


class Purchase(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    type: PurchaseType
    amount_inr: int = Field(ge=0)
    status: PurchaseStatus
    at: datetime


class Ticket(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=1, max_length=64)
    received_at: datetime
    subject: str = Field(default="", max_length=500)
    body: str = Field(default="", max_length=10_000)
    purchases: list[Purchase] = Field(default_factory=list)
    app_opens_since_renewal: int = Field(default=0, ge=0)


class Category(StrEnum):
    UNEXPECTED_CHARGE = "unexpected_charge"        # charged and did not expect it / wants it back
    UNAUTHORIZED_CHARGE = "unauthorized_charge"    # "I never signed up", fraud claims
    PAYMENT_NOT_ACTIVATED = "payment_not_activated"  # paid but plan not active
    DUPLICATE_CHARGE = "duplicate_charge"
    CANCELLATION = "cancellation"
    REFUND_REQUEST = "refund_request"              # wants money back for dissatisfaction
    INVOICE = "invoice"
    TECHNICAL = "technical"
    ACCOUNT = "account"
    PRODUCT_QUESTION = "product_question"
    FEEDBACK = "feedback"
    OTHER = "other"


class Severity(StrEnum):
    """Ordered lowest to highest. See README "Severity scale"."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"

    @property
    def rank(self) -> int:
        return list(Severity).index(self)


class Language(StrEnum):
    EN = "en"
    HINGLISH = "hi-Latn"  # Hindi written in Latin script
    HI = "hi"             # Devanagari
    OTHER = "other"


class ModelTriage(BaseModel):
    """Contract for the model's JSON. Unknown keys are rejected so that a model
    which invents ``refund_amount`` or ``approved: true`` fails validation
    instead of being silently ignored."""

    model_config = ConfigDict(extra="forbid")

    category: Category
    severity: Severity
    language: Language
    customer_wants_refund: bool
    summary: str = Field(min_length=1, max_length=300)
    reply_draft: str = Field(min_length=1, max_length=1500)
    confidence: float = Field(ge=0.0, le=1.0)
    ambiguity_note: str | None = Field(default=None, max_length=300)


class RefundDecision(StrEnum):
    NONE = "none"                  # nothing to refund / not asked
    APPROVED = "approved"          # policy auto-approved; ledger reserved
    HUMAN_REVIEW = "human_review"  # possibly owed; a person decides
    DENIED = "denied"              # asked for, policy says no


class RefundLine(BaseModel):
    payment_id: str
    amount_inr: int


class Refund(BaseModel):
    decision: RefundDecision
    amount_inr: int = 0
    payments: list[RefundLine] = Field(default_factory=list)
    reason: str
    policy_rule: str
    idempotency_key: str | None = None


class Confidence(BaseModel):
    score: float = Field(ge=0.0, le=1.0)
    model_reported: float | None = None
    low: bool
    action: str


class TriageResult(BaseModel):
    ticket_id: str
    category: Category
    severity: Severity
    language: Language
    refund: Refund
    reply_draft: str
    needs_human: bool
    human_reasons: list[str]
    actions: list[str]
    confidence: Confidence
    summary: str
    flags: list[str]
    source: Literal["model", "fallback"]
    model_attempts: int
    trace: list[str]
    idempotent_replay: bool = False
