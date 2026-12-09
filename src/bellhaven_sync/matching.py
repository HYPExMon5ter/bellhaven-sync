"""Matches website locations to CRM accounts and turns differences into proposals.

Pure functions only: takes scraped locations plus a CRM snapshot, returns
proposals and a report. Nothing here talks to the network or the database.

Matching rules, strongest first:
  1. Address: same street number, near-identical normalized street name, same
     state, and same city or zip. Names are unreliable (renames, rebrands), so
     the address is the primary key.
  2. Name fallback (only when no address match): near-identical name in the
     same city/state, and the CRM administrator contact doesn't contradict the
     website. Catches bad addresses such as a PO Box.

Several accounts at one address are one facility recorded more than once:
one survivor is chosen and the rest are proposed as duplicates of it.

Every proposal carries a checklist (models.Check). Confidence is derived from
it: any failed check -> low, any warning -> medium, otherwise high.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from rapidfuzz import fuzz

from .config import BELLHAVEN_PARENT_NAME
from .models import (
    NEW_ACCOUNT_REF,
    REVERTED_NOTE_MARKER,
    Account,
    Change,
    Check,
    CheckGroup,
    CheckStatus,
    Contact,
    Location,
    LocationStatus,
    MatchReport,
    Proposal,
    ProposalKind,
)
from .normalize import (
    care_types_for,
    digits,
    normalize_city,
    normalize_name,
    normalize_person,
    normalize_street,
    parse_street,
    zip5,
)

STREET_NAME_MIN_SCORE = 85
NAME_MIN_SCORE = 90
NOTE_PREFIX = "[bellhaven-sync]"
STATUS_ACTIVE = "Active"
STATUS_INACTIVE = "Inactive"
STATUS_NEEDS_REVIEW = "Needs Review"
BELLHAVEN = "Bellhaven Senior Living"

ID, RULE = CheckGroup.IDENTITY, CheckGroup.RULES
PASS, WARN, FAIL, INFO = CheckStatus.PASS, CheckStatus.WARN, CheckStatus.FAIL, CheckStatus.INFO


@dataclass
class CrmSnapshot:
    accounts: list[Account]
    contacts: list[Contact]
    by_id: dict[str, Account] = field(init=False)
    bellhaven_parent_id: str = field(init=False)
    _admins: dict[str, dict[str, str]] = field(init=False)  # account id -> normalized -> display name

    def __post_init__(self) -> None:
        self.by_id = {a["account_id"]: a for a in self.accounts}
        parents = [a for a in self.accounts if a["name"] == BELLHAVEN_PARENT_NAME]
        if len(parents) != 1:
            raise ValueError(f"Expected exactly one {BELLHAVEN_PARENT_NAME!r} account, found {len(parents)}")
        self.bellhaven_parent_id = parents[0]["account_id"]
        self._admins = {}
        for c in self.contacts:
            if c.get("is_active") and "administrator" in (c.get("title") or "").lower():
                self._admins.setdefault(c["account_id"], {})[normalize_person(c["name"])] = c["name"]

    @property
    def parent_ids(self) -> set[str]:
        return {a["parent_id"] for a in self.accounts if a["parent_id"]}

    def is_parent(self, account: Account) -> bool:
        return account["account_id"] in self.parent_ids or "(Parent Account)" in account["name"]

    def facilities(self) -> list[Account]:
        """Facility accounts still in play: excludes parents and accounts already
        resolved as a duplicate or superseded by a CHOW successor."""
        return [
            a
            for a in self.accounts
            if not self.is_parent(a)
            and not a["duplicate_of_account"]
            and not a["chow_current_account"]
            and not a["note"].startswith(REVERTED_NOTE_MARKER)
        ]

    def administrators(self, account: Account) -> list[str]:
        return sorted(self._admins.get(account["account_id"], {}).values())

    def admin_matches(self, account: Account, administrator: str) -> bool | None:
        """True/False if the CRM has an active administrator contact; None if unknown."""
        admins = self._admins.get(account["account_id"])
        if not admins or not administrator:
            return None
        return normalize_person(administrator) in admins

    def parent_name(self, parent_id: str) -> str:
        if not parent_id:
            return "(no parent company)"
        parent = self.by_id.get(parent_id)
        return parent["name"].replace(" (Parent Account)", "") if parent else f"(unknown parent {parent_id})"


# ---------------------------------------------------------------------------
# Matching


def address_matches(location: Location, account: Account) -> bool:
    site, crm = parse_street(location.street), parse_street(account["billing_street"])
    if not site.number or site.number != crm.number:
        return False
    if location.state != account["billing_state"]:
        return False
    if fuzz.ratio(site.name, crm.name) < STREET_NAME_MIN_SCORE:
        return False
    same_city = normalize_city(location.city) == normalize_city(account["billing_city"])
    return same_city or zip5(location.zip) == zip5(account["billing_zip"])


def name_score(location: Location, account: Account) -> float:
    """Whole-name similarity. Word order is ignored, but every word counts, so
    "Springfield Gardens" is not a match for "Bellhaven Gardens of Springfield"."""
    return fuzz.token_sort_ratio(normalize_name(location.name), normalize_name(account["name"]))


def loose_name_score(location: Location, account: Account) -> float:
    """Generous similarity (one name contained in the other scores 100). Only used to
    surface look-alikes as evidence, never to match."""
    return fuzz.token_set_ratio(normalize_name(location.name), normalize_name(account["name"]))


def name_fallback_matches(location: Location, account: Account, crm: CrmSnapshot) -> bool:
    return (
        location.state == account["billing_state"]
        and normalize_city(location.city) == normalize_city(account["billing_city"])
        and name_score(location, account) >= NAME_MIN_SCORE
        and crm.admin_matches(account, location.administrator) is not False
    )


_GENERIC_NAME_WORDS = {
    "bellhaven", "of", "at", "and", "senior", "living", "care", "center", "centre", "home",
    "nursing", "rehabilitation", "rehab", "health", "healthcare", "campus", "village",
}  # fmt: skip


def is_near_miss(location: Location, account: Account) -> bool:
    """Not a match, but similar enough that a reviewer should see why it was ruled out."""
    if loose_name_score(location, account) >= NAME_MIN_SCORE:
        return True
    if normalize_city(location.city) != normalize_city(account["billing_city"]):
        return False
    distinctive = set(normalize_name(location.name).split()) - _GENERIC_NAME_WORDS - set(
        normalize_city(location.city).split()
    )
    return bool(distinctive & set(normalize_name(account["name"]).split()))


_SURVIVOR_REASONS = (
    "it is already under Bellhaven",
    "it has billing history",
    "its administrator matches the website",
    "its phone number matches the website",
    "its name matches the website",
)


def _survivor_rank(location: Location, account: Account, crm: CrmSnapshot) -> tuple:
    # Every criterion is a yes/no fact. A few points of fuzzy similarity between
    # unrelated names is not a reason to prefer one copy, so it doesn't count here.
    return (
        account["parent_id"] == crm.bellhaven_parent_id,
        account["lifetime_revenue"] > 0,
        crm.admin_matches(account, location.administrator) is True,
        digits(account["phone"]) == digits(location.phone),
        name_score(location, account) >= NAME_MIN_SCORE,
    )


def choose_survivor(location: Location, cluster: list[Account], crm: CrmSnapshot) -> tuple[Account, Check]:
    """Pick which copy of a duplicated facility to keep, and explain the choice."""
    ranked = sorted(
        sorted(cluster, key=lambda a: a["account_id"]),
        key=lambda a: _survivor_rank(location, a, crm),
        reverse=True,
    )
    survivor, runner_up = ranked[0], ranked[1]
    best, second = _survivor_rank(location, survivor, crm), _survivor_rank(location, runner_up, crm)
    if best == second:
        check = Check(
            ID,
            WARN,
            "The copies looked equally good, so one was picked by tiebreak",
            f"None of them is clearly better (same parent situation, billing, administrator, phone, name "
            f"similarity). Keeping {survivor['name']} [{survivor['account_id']}] because it has the lowest account "
            "id. Any of them would work; just make sure the same one is kept everywhere.",
        )
    else:
        reason = next(r for r, a, b in zip(_SURVIVOR_REASONS, best, second) if a != b)
        check = Check(
            ID,
            PASS,
            f"Kept {survivor['name']} because {reason}",
            "Copies are compared on, in order: already under Bellhaven, billing history, administrator match, "
            "phone match, name similarity.",
        )
    return survivor, check


# ---------------------------------------------------------------------------
# Plain-English helpers


def money(amount: float) -> str:
    return f"${amount:,.0f}"


def full_address(street: str, city: str, state: str, zip_code: str) -> str:
    return f"{street}, {city}, {state} {zip_code}".strip(", ")


def account_address(account: Account) -> str:
    return full_address(
        account["billing_street"], account["billing_city"], account["billing_state"], account["billing_zip"]
    )


def location_address(location: Location) -> str:
    return full_address(location.street, location.city, location.state, location.zip)


def _snapshot(account: Account, crm: CrmSnapshot, role: str) -> dict[str, Any]:
    return {
        "role": role,
        "account_id": account["account_id"],
        "name": account["name"],
        "parent": crm.parent_name(account["parent_id"]),
        "address": account_address(account),
        "care_type": account["care_type"] or "(blank)",
        "status": account["status"],
        "phone": account["phone"],
        "administrators": ", ".join(crm.administrators(account)) or "(none on file)",
        "lifetime_revenue": account["lifetime_revenue"],
        "outstanding_ar": account["outstanding_ar"],
    }


def _append_note(existing: str, addition: str) -> str:
    line = f"{NOTE_PREFIX} {addition}"
    return f"{existing.rstrip()}\n{line}" if existing.strip() else line


def _display(fieldname: str, value: Any, crm: CrmSnapshot) -> Any:
    if value == NEW_ACCOUNT_REF:
        return "the new account (id assigned on approval)"
    if fieldname == "parent_id":
        return f"{crm.parent_name(value)} [{value}]" if value else "(no parent company)"
    if fieldname in ("duplicate_of_account", "chow_current_account") and value:
        return f"{crm.by_id.get(value, {}).get('name', '?')} [{value}]"
    return value


def _update_op(account: Account, fields: dict[str, Any]) -> dict[str, Any]:
    return {"op": "update", "account_id": account["account_id"], "fields": fields}


def _changes_for(account: Account, fields: dict[str, Any], crm: CrmSnapshot) -> list[Change]:
    return [
        Change(
            target=account["account_id"],
            target_name=account["name"],
            field=k,
            before=_display(k, account.get(k), crm),
            after=_display(k, v, crm),
        )
        for k, v in fields.items()
        if k != "note"
    ]


def _new_account_changes(fields: dict[str, Any], crm: CrmSnapshot) -> list[Change]:
    return [Change("new account", fields["name"], k, None, _display(k, v, crm)) for k, v in fields.items() if k != "note"]


def _expected(account: Account, fields: dict[str, Any]) -> dict[str, Any]:
    return {k: account.get(k) for k in fields}


# ---------------------------------------------------------------------------
# Checklists


def _identity_checks(location: Location, account: Account, crm: CrmSnapshot, how: str) -> list[Check]:
    checks: list[Check] = []
    site_vs_crm = f"Website: {location_address(location)}. CRM: {account_address(account)}."

    if how == "address":
        wrong = [
            label
            for label, differs in (
                ("city", normalize_city(location.city) != normalize_city(account["billing_city"])),
                ("zip code", zip5(location.zip) != zip5(account["billing_zip"])),
            )
            if differs
        ]
        label = "Same street address as the website"
        if wrong:
            label += f" (the CRM's {' and '.join(wrong)} is wrong and will be corrected)"
        checks.append(Check(ID, PASS, label, site_vs_crm + " Spelling differences like St/Street are ignored."))
    else:
        admin_ok = crm.admin_matches(account, location.administrator) is True
        checks.append(
            Check(
                ID,
                PASS if admin_ok else WARN,
                "Matched by name, because the CRM address isn't a usable street address",
                f"{site_vs_crm} Same name in the same city"
                + (f", and the administrator ({location.administrator}) matches." if admin_ok else
                   ", but there is no administrator on file to confirm it."),
            )
        )

    score = name_score(location, account)
    if account["name"] == location.name:
        checks.append(Check(ID, PASS, "Name matches the website exactly"))
    elif score >= NAME_MIN_SCORE:
        checks.append(
            Check(ID, PASS, "Name matches apart from wording", f"CRM: “{account['name']}”. Website: “{location.name}”.")
        )
    else:
        checks.append(
            Check(
                ID,
                INFO,
                "The CRM uses a different (older) name",
                f"CRM: “{account['name']}”. Website: “{location.name}”. Normal after an acquisition or rebrand. "
                "The address is what identifies the facility.",
            )
        )

    admin = crm.admin_matches(account, location.administrator)
    if admin is True:
        checks.append(Check(ID, PASS, f"Administrator matches ({location.administrator})"))
    elif admin is False:
        checks.append(
            Check(
                ID,
                WARN,
                "Administrator in the CRM is different from the website",
                f"CRM: {', '.join(crm.administrators(account))}. Website: {location.administrator}. Staff changes "
                "are common, but double-check it's the same facility.",
            )
        )
    else:
        checks.append(Check(ID, INFO, "No administrator on file in the CRM to compare"))

    care_types = care_types_for(location.care_offerings)
    if account["care_type"] in care_types:
        checks.append(Check(ID, PASS, f"Care type matches ({account['care_type']})"))
    else:
        checks.append(
            Check(
                ID,
                INFO,
                "Care type differs and will be updated",
                f"CRM: {account['care_type'] or '(blank)'}. Website: {', '.join(location.care_offerings)}.",
            )
        )

    if digits(account["phone"]) == digits(location.phone):
        checks.append(Check(ID, PASS, "Phone number matches"))
    return checks


def _billing_rule_check(account: Account, preserve: bool) -> Check:
    rev, ar = account["lifetime_revenue"], account["outstanding_ar"]
    numbers = f"Billing history (lifetime_revenue): {money(rev)}. Unpaid balance (outstanding_ar): {money(ar)}."
    if preserve:
        return Check(
            RULE,
            PASS,
            "Billing rule followed: both amounts are above $0, so the old account must not be moved",
            f"{numbers} When BOTH are above $0 the billing team needs the old account preserved: it keeps its "
            "current parent, a new account is created under the new owner, and the old one is linked to it "
            "with chow_current_account.",
        )
    reason = "there is no billing history" if rev <= 0 else "there is no unpaid balance"
    return Check(
        RULE,
        PASS,
        "Billing rule followed: OK to move this account directly",
        f"{numbers} The rule only blocks a move when BOTH are above $0. Here {reason}, so the existing account "
        "is moved to the new parent.",
    )


def _billing_record(account: Account, crm: CrmSnapshot, to_parent: str, action: str, preserve: bool) -> dict:
    return {
        "account_id": account["account_id"],
        "account_name": account["name"],
        "from_parent": crm.parent_name(account["parent_id"]),
        "to_parent": to_parent,
        "lifetime_revenue": account["lifetime_revenue"],
        "outstanding_ar": account["outstanding_ar"],
        "rule_requires": "Keep old account, create/link new one (CHOW)" if preserve else "Move the existing account",
        "action": action,
    }


def must_preserve(account: Account) -> bool:
    """The billing SOP: an account with revenue history AND open AR keeps its parent."""
    return account["lifetime_revenue"] > 0 and account["outstanding_ar"] > 0


# ---------------------------------------------------------------------------
# Proposal builders


def _target_fields(location: Location, account: Account | None, crm: CrmSnapshot) -> dict[str, Any]:
    """CRM values the website says this facility should have."""
    care_types = care_types_for(location.care_offerings)
    current_care = account["care_type"] if account else ""
    care_type = current_care if current_care in care_types else (care_types[0] if care_types else current_care)
    return {
        "name": location.name,
        "billing_street": location.street,
        "billing_city": location.city,
        "billing_state": location.state,
        "billing_zip": location.zip,
        "care_type": care_type,
        "parent_id": crm.bellhaven_parent_id,
        "status": STATUS_ACTIVE,
    }


def _field_differs(fieldname: str, current: Any, target: Any) -> bool:
    if fieldname == "billing_street":
        return normalize_street(current) != normalize_street(target)
    if fieldname == "billing_city":
        return normalize_city(current) != normalize_city(target)
    if fieldname == "billing_zip":
        return zip5(current) != zip5(target)
    return (current or "") != (target or "")


def _describe_updates(account: Account, diffs: dict[str, Any], crm: CrmSnapshot) -> list[str]:
    sentences = []
    if "name" in diffs:
        sentences.append(f"Rename it from “{account['name']}” to “{diffs['name']}”, the name on Bellhaven's website.")
    address_fields = [k for k in ("billing_street", "billing_city", "billing_state", "billing_zip") if k in diffs]
    if address_fields:
        parts = ", ".join(f"{k.replace('billing_', '')} {account[k] or '(blank)'} → {diffs[k]}" for k in address_fields)
        sentences.append(f"Correct the address to match the website ({parts}).")
    if "care_type" in diffs:
        sentences.append(f"Change the care type from {account['care_type'] or '(blank)'} to {diffs['care_type']}.")
    if "parent_id" in diffs:
        if account["parent_id"]:
            sentences.append(f"Move it from {crm.parent_name(account['parent_id'])} to {BELLHAVEN}.")
        else:
            sentences.append(f"Put it under {BELLHAVEN} (right now it has no parent company).")
    if "status" in diffs:
        sentences.append(f"Change its status from {account['status']} to Active, since the website lists it.")
    return sentences


def _sync_proposal(
    location: Location,
    account: Account,
    crm: CrmSnapshot,
    how: str,
    other_copies: list[Account],
) -> Proposal | None:
    target = _target_fields(location, account, crm)
    diffs = {k: v for k, v in target.items() if _field_differs(k, account.get(k), v)}
    if not diffs:
        return None

    checks = _identity_checks(location, account, crm, how)
    if other_copies:
        checks.append(
            Check(
                ID,
                INFO,
                f"{len(other_copies)} other CRM account(s) are copies of this facility",
                "Each one has its own “Duplicate” proposal: "
                + "; ".join(f"{a['name']} [{a['account_id']}]" for a in other_copies)
                + ".",
            )
        )
    accounts = [_snapshot(account, crm, "Matched CRM account")]
    preamble = f"This is Bellhaven's {location.name} ({location.city}, {location.state})."

    if "parent_id" in diffs and must_preserve(account):
        return _chow_proposal(location, account, crm, target, checks, accounts, preamble)

    billing_rule = None
    if "parent_id" in diffs:
        checks.append(_billing_rule_check(account, preserve=False))
        billing_rule = _billing_record(account, crm, BELLHAVEN, "Move the existing account", preserve=False)
    else:
        checks.append(Check(RULE, PASS, f"No ownership change: it is already under {BELLHAVEN}, so the billing rule doesn't apply"))

    sentences = _describe_updates(account, diffs, crm)
    note_text = " ".join(sentences)
    fields = {**diffs, "note": _append_note(account["note"], f"Synced to {location.url}. {note_text}")}
    checks.append(Check(RULE, PASS, "Adds a note to the account explaining the change"))
    changed = ", ".join(
        {"name": "rename", "billing_street": "street", "billing_city": "city", "billing_state": "state",
         "billing_zip": "zip", "care_type": "care type", "parent_id": "move to Bellhaven", "status": "status"}[k]
        for k in diffs
    )  # fmt: skip
    return Proposal(
        kind=ProposalKind.UPDATE,
        subject=f"account:{account['account_id']}",
        title=f"{location.name}: {changed}",
        summary=f"{preamble} {' '.join(sentences)}",
        review_hint="Check that the website and CRM columns describe the same place, and that the new values are right.",
        checks=checks,
        operations=[_update_op(account, fields)],
        changes=_changes_for(account, fields, crm),
        accounts=accounts,
        expected={account["account_id"]: _expected(account, fields)},
        location=location,
        billing_rule=billing_rule,
    )


def _chow_proposal(
    location: Location,
    account: Account,
    crm: CrmSnapshot,
    target: dict[str, Any],
    checks: list[Check],
    accounts: list[dict[str, Any]],
    preamble: str,
) -> Proposal:
    from_parent = crm.parent_name(account["parent_id"])
    new_fields = {
        **target,
        "phone": location.phone,
        "note": _append_note(
            "",
            f"Created as change-of-ownership successor to {account['account_id']} "
            f"({account['name']}, previously under {from_parent}). Source: {location.url}",
        ),
    }
    link = {"chow_current_account": NEW_ACCOUNT_REF}
    operations = [{"op": "create", "fields": new_fields}, _update_op(account, link)]

    # Verify the structure from the operations themselves, so the checklist can't drift from what is written.
    old_untouched = all(set(op["fields"]) == {"chow_current_account"} for op in operations if op.get("account_id") == account["account_id"])
    checks = [
        *checks,
        _billing_rule_check(account, preserve=True),
        Check(
            RULE,
            PASS if old_untouched else FAIL,
            "The old account is left exactly as it is (only the link is added)",
            "Its name, parent, address and status stay the same. The only change is chow_current_account.",
        ),
        Check(RULE, PASS, f"A new account is created under {BELLHAVEN} with the website's details"),
        Check(RULE, PASS, "chow_current_account on the old account points to the new account"),
    ]
    return Proposal(
        kind=ProposalKind.CHOW,
        subject=f"account:{account['account_id']}",
        title=f"{location.name}: change of ownership (keep old account, create new one)",
        summary=(
            f"{preamble} Its CRM account is still under {from_parent}. That account has billing history "
            f"({money(account['lifetime_revenue'])}) AND an unpaid balance ({money(account['outstanding_ar'])}), "
            "so the billing rule says don't move it. Instead: leave the old account exactly as it is, create a new "
            f"“{location.name}” account under {BELLHAVEN}, and link the old account to the new one."
        ),
        review_hint="Confirm both billing amounts are above $0 and that the old account changes nothing but the link.",
        checks=checks,
        operations=operations,
        changes=[*_new_account_changes(new_fields, crm), *_changes_for(account, link, crm)],
        accounts=accounts,
        expected={account["account_id"]: _expected(account, {**link, "parent_id": None})},
        location=location,
        billing_rule=_billing_record(
            account, crm, BELLHAVEN, "Keep old account, create new one under Bellhaven, link old → new", preserve=True
        ),
    )


def _duplicate_proposal(
    location: Location, loser: Account, survivor: Account, survivor_check: Check, crm: CrmSnapshot
) -> Proposal:
    fields = {
        "duplicate_of_account": survivor["account_id"],
        "status": STATUS_INACTIVE,
        "note": _append_note(
            loser["note"],
            f"Duplicate of {survivor['account_id']} ({survivor['name']}): same facility at "
            f"{location_address(location)} per {location.url}.",
        ),
    }
    checks = [
        Check(
            ID,
            PASS,
            "Same facility as the account being kept",
            f"This copy: {account_address(loser)}. Kept account: {account_address(survivor)}. "
            f"Website: {location_address(location)}.",
        ),
        survivor_check,
        Check(
            RULE,
            PASS,
            "Follows the CRM's duplicate convention",
            "Sets duplicate_of_account to the kept account's id and status to Inactive. Nothing is deleted or "
            "merged (the API can't), and the copy's parent isn't changed, so the billing rule doesn't apply.",
        ),
    ]
    if loser["outstanding_ar"] > 0:
        checks.append(
            Check(
                RULE,
                WARN,
                f"This copy has an unpaid balance of {money(loser['outstanding_ar'])}",
                "Marking it Inactive doesn't delete it or its billing data, but tell the billing team.",
            )
        )
    elif loser["lifetime_revenue"] > 0:
        checks.append(
            Check(
                RULE,
                INFO,
                f"This copy has billing history ({money(loser['lifetime_revenue'])}) and no unpaid balance",
                "It stays in the CRM as an inactive record, so the history is kept.",
            )
        )
    else:
        checks.append(Check(RULE, PASS, "This copy has no billing history or unpaid balance"))

    return Proposal(
        kind=ProposalKind.DUPLICATE,
        subject=f"account:{loser['account_id']}",
        title=f"{location.name}: retire duplicate “{loser['name']}”",
        summary=(
            f"The CRM has more than one account for {location.name} at {location_address(location)}. "
            f"Keep “{survivor['name']}” [{survivor['account_id']}] and mark “{loser['name']}” "
            f"[{loser['account_id']}] as its duplicate (status Inactive)."
        ),
        review_hint="Check both accounts are at the same address and that the kept one is the right one to keep.",
        checks=checks,
        operations=[_update_op(loser, fields)],
        changes=_changes_for(loser, fields, crm),
        accounts=[_snapshot(loser, crm, "Duplicate (will be retired)"), _snapshot(survivor, crm, "Kept account")],
        expected={loser["account_id"]: _expected(loser, fields)},
        location=location,
    )


def _near_miss_check(location: Location, account: Account, crm: CrmSnapshot) -> Check:
    label = f"Not the same facility as “{account['name']}” ({account['billing_city']}, {account['billing_state']})"
    if (account["billing_state"], normalize_city(account["billing_city"])) != (
        location.state,
        normalize_city(location.city),
    ):
        return Check(ID, PASS, label, f"Similar name, but it is in a different city ({account_address(account)}).")
    if crm.admin_matches(account, location.administrator) is False:
        return Check(
            ID,
            PASS,
            label,
            f"Similar name in the same city, but a different address ({account['billing_street']}) and a different "
            f"administrator ({', '.join(crm.administrators(account))} vs {location.administrator} on the website).",
        )
    return Check(
        ID,
        WARN,
        f"Possibly the same facility as “{account['name']}”",
        f"Similar name in the same city at a different address ({account_address(account)}), and nothing else "
        "confirms or rules it out. Check it isn't this facility listed at an old address.",
    )


def _create_proposal(
    location: Location, crm: CrmSnapshot, near_misses: list[Account], facility_count: int
) -> Proposal:
    fields = {
        **_target_fields(location, None, crm),
        "phone": location.phone,
        "note": _append_note("", f"Created from Bellhaven website listing {location.url}."),
    }
    checks = [
        Check(
            ID,
            PASS,
            "No CRM account at this address or with this name in this city",
            f"Searched all {facility_count} facility accounts for {location_address(location)}.",
        ),
        *[_near_miss_check(location, a, crm) for a in near_misses],
        Check(RULE, PASS, f"New account goes under {BELLHAVEN} with the website's name, address, care type and phone"),
    ]
    return Proposal(
        kind=ProposalKind.CREATE,
        subject=f"location:{location.slug}",
        title=f"{location.name}: add missing account",
        summary=(
            f"Bellhaven's website lists {location.name} in {location.city}, {location.state}, but the CRM has no "
            f"account for it. Create one under {BELLHAVEN} with the website's details."
        ),
        review_hint="Check that none of the similar-looking accounts listed below is actually this facility.",
        checks=checks,
        operations=[{"op": "create", "fields": fields}],
        changes=_new_account_changes(fields, crm),
        accounts=[_snapshot(a, crm, "Similar account (not a match)") for a in near_misses],
        location=location,
    )


def _unlisted_proposal(
    account: Account, crm: CrmSnapshot, facilities: list[Account], location_count: int
) -> Proposal | None:
    """A facility under the Bellhaven parent that the website no longer lists."""
    same_site = [
        other
        for other in facilities
        if other["account_id"] != account["account_id"]
        and other["parent_id"] != crm.bellhaven_parent_id
        and normalize_street(other["billing_street"]) == normalize_street(account["billing_street"])
        and zip5(other["billing_zip"]) == zip5(account["billing_zip"])
    ]
    not_listed = Check(
        ID,
        PASS,
        "Not listed anywhere on Bellhaven's website",
        f"Compared against all {location_count} communities on the website (directory pages and homepage). "
        "None has this address or name.",
    )
    intro = f"The CRM lists {account['name']} ({account['billing_city']}, {account['billing_state']}) under {BELLHAVEN}, but Bellhaven's website no longer shows it."

    if len(same_site) == 1:
        buyer = same_site[0]
        buyer_parent = crm.parent_name(buyer["parent_id"])
        sold = Check(
            ID,
            PASS,
            f"Another company ({buyer_parent}) has an account at the same address",
            f"{buyer['name']} [{buyer['account_id']}] is at {account_address(buyer)}. The facility looks like "
            f"it was sold to {buyer_parent}.",
        )
        snapshots = [_snapshot(account, crm, "Bellhaven account"), _snapshot(buyer, crm, f"{buyer_parent} account (same address)")]
        if must_preserve(account):
            link = {"chow_current_account": buyer["account_id"]}
            return Proposal(
                kind=ProposalKind.CHOW,
                subject=f"account:{account['account_id']}",
                title=f"{account['name']}: sold to {buyer_parent} (keep old account, link to buyer's)",
                summary=(
                    f"{intro} {buyer['name']} ({buyer_parent}) has an account at the same address, so it looks "
                    f"like it was sold. The Bellhaven account has billing history ({money(account['lifetime_revenue'])}) "
                    f"AND an unpaid balance ({money(account['outstanding_ar'])}), so the billing rule says keep it "
                    "exactly as it is and link it to the new owner's account."
                ),
                review_hint="Confirm the two accounts are the same place and both billing amounts are above $0.",
                checks=[
                    not_listed,
                    sold,
                    _billing_rule_check(account, preserve=True),
                    Check(RULE, PASS, "The old account is left exactly as it is (only the link is added)"),
                    Check(
                        RULE,
                        WARN,
                        "Links to the buyer's existing account instead of creating a new one",
                        "The rule says to create a new account under the correct parent, but "
                        f"{buyer['name']} already is that account. Creating another would only make a duplicate.",
                    ),
                ],
                operations=[_update_op(account, link)],
                changes=_changes_for(account, link, crm),
                accounts=snapshots,
                expected={account["account_id"]: _expected(account, {**link, "parent_id": None})},
                billing_rule=_billing_record(
                    account, crm, buyer_parent, "Keep old account, link to buyer's existing account", preserve=True
                ),
            )
        move = {
            "parent_id": buyer["parent_id"],
            "note": _append_note(account["note"], f"No longer a Bellhaven community; moved to {buyer_parent}."),
        }
        retire = {
            "duplicate_of_account": account["account_id"],
            "status": STATUS_INACTIVE,
            "note": _append_note(buyer["note"], f"Duplicate of {account['account_id']} ({account['name']})."),
        }
        return Proposal(
            kind=ProposalKind.NOT_ON_WEBSITE,
            subject=f"account:{account['account_id']}",
            title=f"{account['name']}: sold to {buyer_parent} (move it there)",
            summary=(
                f"{intro} {buyer['name']} ({buyer_parent}) has an account at the same address, so it looks like it "
                f"was sold. There's no unpaid balance, so move the original account to {buyer_parent} and mark the "
                "newer copy as its duplicate."
            ),
            review_hint="Confirm the two accounts are the same place.",
            checks=[
                not_listed,
                sold,
                _billing_rule_check(account, preserve=False),
                Check(RULE, PASS, "The newer copy is retired with the CRM's duplicate convention"),
            ],
            operations=[_update_op(account, move), _update_op(buyer, retire)],
            changes=[*_changes_for(account, move, crm), *_changes_for(buyer, retire, crm)],
            accounts=snapshots,
            expected={
                account["account_id"]: _expected(account, move),
                buyer["account_id"]: _expected(buyer, retire),
            },
            billing_rule=_billing_record(account, crm, buyer_parent, "Move the existing account", preserve=False),
        )

    if account["status"] == STATUS_NEEDS_REVIEW:
        return None
    fields = {
        "status": STATUS_NEEDS_REVIEW,
        "note": _append_note(
            account["note"],
            "Not listed on the Bellhaven website; ownership unknown. Verify whether it closed or was sold.",
        ),
    }
    return Proposal(
        kind=ProposalKind.NOT_ON_WEBSITE,
        subject=f"account:{account['account_id']}",
        title=f"{account['name']}: not on website (flag for review)",
        summary=(
            f"{intro} Nothing tells us whether it closed or was sold, so instead of guessing, set its status to "
            "Needs Review and add a note. Its parent stays the same, so the billing rule doesn't apply."
        ),
        review_hint="Approve unless you know where this facility went. If you do, reject and fix it by hand.",
        checks=[
            not_listed,
            Check(ID, INFO, "No other CRM account at this address, so there's no new owner to link to"),
            Check(
                RULE,
                WARN,
                "Owner unknown: flagged rather than changed",
                "Uses the CRM's “Needs Review” status (one of the three allowed values) instead of marking it "
                "Inactive or moving it, because we can't confirm it closed or was sold.",
            ),
        ],
        operations=[_update_op(account, fields)],
        changes=_changes_for(account, fields, crm),
        accounts=[_snapshot(account, crm, "Bellhaven account")],
        expected={account["account_id"]: _expected(account, fields)},
    )


# ---------------------------------------------------------------------------
# Entry point


def reconcile(locations: list[Location], crm: CrmSnapshot) -> tuple[list[Proposal], MatchReport]:
    facilities = crm.facilities()
    proposals: list[Proposal] = []
    report = MatchReport()
    claimed: set[str] = set()

    for location in sorted(locations, key=lambda l: l.slug):
        cluster = [a for a in facilities if address_matches(location, a)]
        how = "address"
        if not cluster:
            cluster = [a for a in facilities if name_fallback_matches(location, a, crm)]
            how = "name"

        if not cluster:
            near = [a for a in facilities if is_near_miss(location, a)]
            proposals.append(_create_proposal(location, crm, near, len(facilities)))
            report.locations.append(_report_row(location, LocationStatus.NEW, None, [], proposals[-1:]))
            continue

        claimed.update(a["account_id"] for a in cluster)
        if len(cluster) == 1:
            survivor, survivor_check, others = cluster[0], None, []
        else:
            survivor, survivor_check = choose_survivor(location, cluster, crm)
            others = [a for a in cluster if a is not survivor]

        location_proposals = [
            p
            for p in [
                _sync_proposal(location, survivor, crm, how, others),
                *[_duplicate_proposal(location, a, survivor, survivor_check, crm) for a in others],
            ]
            if p
        ]
        proposals.extend(location_proposals)
        status = LocationStatus.NEEDS_FIX if location_proposals else LocationStatus.CONFIDENT_MATCH
        report.locations.append(_report_row(location, status, survivor, others, location_proposals))

    for account in sorted(facilities, key=lambda a: a["account_id"]):
        if account["parent_id"] == crm.bellhaven_parent_id and account["account_id"] not in claimed:
            proposal = _unlisted_proposal(account, crm, facilities, len(locations))
            if proposal:
                proposals.append(proposal)
            report.unlisted_accounts.append(
                {
                    "account_id": account["account_id"],
                    "name": account["name"],
                    "address": account_address(account),
                    "proposal": proposal.title if proposal else "Already flagged as Needs Review",
                }
            )

    return proposals, report


def _report_row(
    location: Location,
    status: LocationStatus,
    survivor: Account | None,
    duplicates: list[Account],
    proposals: list[Proposal],
) -> dict[str, Any]:
    return {
        "location": location.name,
        "url": location.url,
        "city": f"{location.city}, {location.state}",
        "status": str(status),
        "account_id": survivor["account_id"] if survivor else None,
        "account_name": survivor["name"] if survivor else None,
        "duplicates": [d["account_id"] for d in duplicates],
        "proposals": [p.title for p in proposals],
    }
