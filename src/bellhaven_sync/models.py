from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any

Account = dict[str, Any]
Contact = dict[str, Any]

# Placeholder in an operation's fields that resolves to the id of the account
# created by an earlier "create" operation in the same proposal.
NEW_ACCOUNT_REF = {"$ref": "new_account"}

# Note on an account this tool created and a reviewer then reverted. Such accounts
# are parked (Inactive) for reuse and ignored by matching.
REVERTED_NOTE_MARKER = "[bellhaven-sync] REVERTED"


@dataclass(frozen=True)
class Location:
    """A community as published on the Bellhaven website."""

    slug: str
    url: str
    name: str
    street: str
    city: str
    state: str
    zip: str
    care_offerings: tuple[str, ...]
    administrator: str
    phone: str


class ProposalKind(StrEnum):
    UPDATE = "update"
    CHOW = "chow"
    DUPLICATE = "duplicate"
    CREATE = "create"
    NOT_ON_WEBSITE = "not_on_website"


class Confidence(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class CheckStatus(StrEnum):
    PASS = "pass"  # verified, supports approving
    WARN = "warn"  # a human should look at this before approving
    FAIL = "fail"  # contradicts the proposal; approving is probably wrong
    INFO = "info"  # context only, neither for nor against


class CheckGroup(StrEnum):
    IDENTITY = "identity"  # is this the right facility / account?
    RULES = "rules"  # does the change follow the assessment's rules?


@dataclass(frozen=True)
class Check:
    group: CheckGroup
    status: CheckStatus
    label: str
    detail: str = ""


def grade(checks: list[Check]) -> Confidence:
    """Confidence is derived from the checklist, never set by hand."""
    statuses = {c.status for c in checks}
    if CheckStatus.FAIL in statuses:
        return Confidence.LOW
    if CheckStatus.WARN in statuses:
        return Confidence.MEDIUM
    return Confidence.HIGH


class Verdict(StrEnum):
    APPROVE = "approve"  # every check passed
    REVIEW = "review"  # follows the rules, but a warning needs a human look
    REJECT = "reject"  # a check failed


VERDICT_FOR = {Confidence.HIGH: Verdict.APPROVE, Confidence.MEDIUM: Verdict.REVIEW, Confidence.LOW: Verdict.REJECT}


@dataclass(frozen=True)
class Change:
    """One field change, kept for display in the review app."""

    target: str  # account id, or "new account"
    target_name: str
    field: str
    before: Any
    after: Any


@dataclass
class Proposal:
    kind: ProposalKind
    subject: str  # stable identity of what the proposal is about, e.g. "account:001..."
    title: str
    summary: str  # plain-English explanation of what approving does and why
    review_hint: str  # what a reviewer should look at before approving
    checks: list[Check]
    operations: list[dict[str, Any]]
    changes: list[Change]
    # Snapshot of every CRM account involved, for side-by-side display.
    accounts: list[dict[str, Any]] = field(default_factory=list)
    # Field values the proposal was computed against, per account id. Re-checked
    # before writing so an approval never clobbers a change made in the CRM since.
    expected: dict[str, dict[str, Any]] = field(default_factory=dict)
    location: Location | None = None
    # Set when the proposal involves an ownership (parent) change: the billing-rule audit.
    billing_rule: dict[str, Any] | None = None

    @property
    def confidence(self) -> Confidence:
        return grade(self.checks)

    @property
    def fingerprint(self) -> str:
        """Identity of the decision being asked for: same subject + same writes."""
        canonical = json.dumps(
            {"kind": str(self.kind), "subject": self.subject, "operations": self.operations},
            sort_keys=True,
        )
        return hashlib.sha256(canonical.encode()).hexdigest()[:20]

    def to_payload(self) -> dict[str, Any]:
        return {
            "summary": self.summary,
            "review_hint": self.review_hint,
            "checks": [asdict(c) for c in self.checks],
            "operations": self.operations,
            "changes": [asdict(c) for c in self.changes],
            "accounts": self.accounts,
            "expected": self.expected,
            "location": asdict(self.location) if self.location else None,
            "billing_rule": self.billing_rule,
        }


class LocationStatus(StrEnum):
    CONFIDENT_MATCH = "confident_match"
    NEEDS_FIX = "needs_fix"
    NEW = "new"


@dataclass
class MatchReport:
    """What the matcher concluded, for the run report (independent of proposals)."""

    locations: list[dict[str, Any]] = field(default_factory=list)
    unlisted_accounts: list[dict[str, Any]] = field(default_factory=list)
