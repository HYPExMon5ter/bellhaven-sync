from __future__ import annotations

from bellhaven_sync.matching import CrmSnapshot, reconcile
from bellhaven_sync.models import NEW_ACCOUNT_REF, ProposalKind

from .conftest import BELLHAVEN, OTHER_PARENT, account, contact, location, parents


def run(locations, accounts, contacts=()):
    return reconcile(locations, CrmSnapshot([*parents(), *accounts], list(contacts)))


def kinds(proposals):
    return sorted(str(p.kind) for p in proposals)


def test_exact_match_with_abbreviation_differences_needs_no_change():
    proposals, report = run([location(street="100 Main St")], [account("A1", billing_street="100 Main Street")])
    assert proposals == []
    assert report.locations[0]["status"] == "confident_match"


def test_outdated_name_is_renamed_and_wrong_zip_fixed():
    proposals, _ = run([location()], [account("A1", name="Sunny Acres Home", billing_zip="45599")])
    [p] = proposals
    assert p.kind is ProposalKind.UPDATE
    fields = p.operations[0]["fields"]
    assert fields["name"] == "Bellhaven of Springfield"
    assert fields["billing_zip"] == "45501"
    assert "[bellhaven-sync]" in fields["note"]


def test_care_type_mapped_from_website_offering():
    proposals, _ = run(
        [location(care_offerings=("Short-Term Rehabilitation & Nursing",))], [account("A1", care_type="Assisted Living")]
    )
    assert proposals[0].operations[0]["fields"]["care_type"] == "Skilled Nursing"


def test_name_fallback_fixes_po_box_address():
    proposals, _ = run([location()], [account("A1", billing_street="PO Box 517")])
    [p] = proposals
    assert p.operations[0]["fields"]["billing_street"] == "100 Main St"


def test_same_name_elsewhere_or_conflicting_administrator_is_not_a_match():
    accounts = [
        account("A1", billing_street="9 Far Rd", billing_city="Denver", billing_state="CO", parent_id=OTHER_PARENT),
        account("A2", name="Springfield Senior Living", billing_street="240 Market St", parent_id=OTHER_PARENT),
    ]
    proposals, report = run([location()], accounts, [contact("A2", "Dale Croft")])
    [p] = proposals
    assert p.kind is ProposalKind.CREATE
    assert report.locations[0]["status"] == "new"
    assert p.operations[0]["fields"]["parent_id"] == BELLHAVEN


def test_reparent_directly_when_no_open_ar():
    proposals, _ = run([location()], [account("A1", parent_id=OTHER_PARENT, lifetime_revenue=5000, outstanding_ar=0)])
    [p] = proposals
    assert p.kind is ProposalKind.UPDATE
    assert p.operations[0]["fields"]["parent_id"] == BELLHAVEN


def test_chow_when_revenue_and_open_ar():
    old = account("A1", parent_id=OTHER_PARENT, lifetime_revenue=5000, outstanding_ar=100, name="Old Name")
    proposals, _ = run([location()], [old])
    [p] = proposals
    assert p.kind is ProposalKind.CHOW
    create, link = p.operations
    assert create["op"] == "create" and create["fields"]["parent_id"] == BELLHAVEN
    assert create["fields"]["name"] == "Bellhaven of Springfield"
    # The old account is otherwise left exactly as it is.
    assert link == {"op": "update", "account_id": "A1", "fields": {"chow_current_account": NEW_ACCOUNT_REF}}


def test_after_chow_is_applied_nothing_is_reproposed():
    old = account("A1", parent_id=OTHER_PARENT, lifetime_revenue=5000, outstanding_ar=100, chow_current_account="A2")
    new = account("A2")
    assert run([location()], [old, new])[0] == []


def test_duplicates_at_same_address_keep_bellhaven_copy():
    accounts = [
        account("A1", name="Harborview Springfield", parent_id=OTHER_PARENT),
        account("A2", name="Bellhaven of Springfield"),
        account("A3", name="Springfield Care", parent_id=""),
    ]
    proposals, report = run([location()], accounts)
    assert kinds(proposals) == ["duplicate", "duplicate"]
    for p in proposals:
        assert p.operations[0]["fields"]["duplicate_of_account"] == "A2"
        assert p.operations[0]["fields"]["status"] == "Inactive"
    assert report.locations[0]["account_id"] == "A2"


def test_resolved_duplicates_are_ignored_on_rerun():
    accounts = [account("A1", duplicate_of_account="A2", status="Inactive"), account("A2")]
    assert run([location()], accounts)[0] == []


def test_unlisted_bellhaven_account_is_flagged_for_review():
    proposals, report = run([], [account("A1")])
    [p] = proposals
    assert p.kind is ProposalKind.NOT_ON_WEBSITE
    assert p.operations[0]["fields"]["status"] == "Needs Review"
    assert report.unlisted_accounts[0]["account_id"] == "A1"
    # Once flagged it is not proposed again.
    assert run([], [account("A1", status="Needs Review")])[0] == []


def test_unlisted_account_sold_with_open_ar_links_chow_to_buyer_account():
    sold = account("A1", lifetime_revenue=100, outstanding_ar=50)
    buyer = account("B1", name="Millstone Springfield", parent_id=OTHER_PARENT)
    proposals, _ = run([], [sold, buyer])
    [p] = proposals
    assert p.kind is ProposalKind.CHOW
    assert p.operations == [{"op": "update", "account_id": "A1", "fields": {"chow_current_account": "B1"}}]


def statuses(proposal, group=None):
    return [str(c.status) for c in proposal.checks if group is None or c.group == group]


def test_clear_rename_is_high_confidence_with_no_warnings():
    [p] = run([location()], [account("A1", name="Old Name")])[0]
    assert p.confidence == "high"
    assert "warn" not in statuses(p) and "fail" not in statuses(p)
    assert "Rename it" in p.summary


def test_billing_rule_check_explains_the_chow_decision():
    [p] = run([location()], [account("A1", parent_id=OTHER_PARENT, lifetime_revenue=5000, outstanding_ar=100)])[0]
    labels = [c.label for c in p.checks if c.group == "rules"]
    assert any("Billing rule followed: both amounts are above $0" in label for label in labels)
    assert p.billing_rule["rule_requires"].startswith("Keep old account")
    assert p.confidence == "high"


def test_billing_rule_applies_to_accounts_without_a_parent_too():
    [p] = run([location()], [account("A1", parent_id="", lifetime_revenue=5000, outstanding_ar=100)])[0]
    assert p.kind is ProposalKind.CHOW


def test_reparent_records_billing_rule_outcome():
    [p] = run([location()], [account("A1", parent_id=OTHER_PARENT, lifetime_revenue=5000, outstanding_ar=0)])[0]
    assert p.billing_rule["rule_requires"] == "Move the existing account"
    assert "no unpaid balance" in next(c.detail for c in p.checks if "Billing rule" in c.label)


def test_administrator_mismatch_lowers_confidence_to_medium():
    [p] = run([location()], [account("A1", name="Old Name")], [contact("A1", "Someone Else")])[0]
    assert p.confidence == "medium"


def test_tied_duplicate_survivor_is_flagged():
    accounts = [
        account("A1", name="Springfield Care", parent_id=OTHER_PARENT),
        account("A2", name="Springfield Care", parent_id=OTHER_PARENT),
    ]
    proposals, _ = run([location()], accounts)
    dup = next(p for p in proposals if p.kind is ProposalKind.DUPLICATE)
    assert dup.confidence == "medium"
    assert any("tiebreak" in c.label for c in dup.checks)


def test_unconfirmed_same_city_lookalike_makes_create_medium():
    near = account("A1", name="Springfield Gardens", billing_street="9 Oak Rd", parent_id=OTHER_PARENT)
    [p] = run([location(name="Bellhaven Gardens of Springfield")], [near])[0]
    assert p.kind is ProposalKind.CREATE
    assert p.confidence == "medium"


def test_fingerprint_is_stable_across_runs():
    accounts = [account("A1", name="Old Name")]
    first, _ = run([location()], accounts)
    second, _ = run([location()], accounts)
    assert [p.fingerprint for p in first] == [p.fingerprint for p in second]
