from __future__ import annotations

import copy

import pytest

from bellhaven_sync.apply import apply_proposal, revert_proposal
from bellhaven_sync.crm import CrmError
from bellhaven_sync.matching import CrmSnapshot, reconcile
from bellhaven_sync.store import Status, Store

from .conftest import OTHER_PARENT, account, location, parents


class FakeCrm:
    def __init__(self, accounts, fail_on_update=False):
        self.accounts = {a["account_id"]: copy.deepcopy(a) for a in accounts}
        self.fail_on_update = fail_on_update
        self.creates = 0

    def get_account(self, account_id):
        return copy.deepcopy(self.accounts[account_id])

    def create_account(self, fields):
        self.creates += 1
        new = account(f"NEW{self.creates}", **fields)
        self.accounts[new["account_id"]] = new
        return copy.deepcopy(new)

    def update_account(self, account_id, fields):
        if self.fail_on_update:
            raise CrmError("boom")
        self.accounts[account_id].update(fields)
        return copy.deepcopy(self.accounts[account_id])

    def snapshot(self):
        return CrmSnapshot(list(self.accounts.values()), [])


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


def queue(store, crm, locations):
    proposals, _ = reconcile(locations, crm.snapshot())
    return store.sync_proposals(store.start_run(), proposals)


def test_decided_proposals_are_not_requeued(store):
    crm = FakeCrm([*parents(), account("A1", name="Old Name"), account("A2", billing_street="1 Elm St", name="Gone")])
    queue(store, crm, [location()])
    by_kind = {p.kind: p for p in store.list(Status.PENDING)}
    rename, flag = by_kind["update"], by_kind["not_on_website"]
    store.set_status(rename.id, Status.REJECTED)

    result = queue(store, crm, [location()])
    assert result.skipped_decided == 1 and result.new == 0 and result.refreshed == 1
    assert [p.id for p in store.list(Status.PENDING)] == [flag.id]


def test_pending_proposal_is_superseded_when_no_longer_needed(store):
    crm = FakeCrm([*parents(), account("A1", name="Old Name")])
    queue(store, crm, [location()])
    crm.accounts["A1"]["name"] = "Bellhaven of Springfield"  # someone fixed it directly in the CRM
    result = queue(store, crm, [location()])
    assert result.superseded == 1
    assert store.list(Status.PENDING) == []


def test_chow_apply_creates_then_links_and_rerun_is_clean(store):
    crm = FakeCrm([*parents(), account("A1", parent_id=OTHER_PARENT, lifetime_revenue=10, outstanding_ar=5)])
    queue(store, crm, [location()])
    [p] = store.list(Status.PENDING)

    assert apply_proposal(store, crm, p) is Status.APPLIED
    assert crm.accounts["A1"]["chow_current_account"] == "NEW1"
    assert crm.accounts["A1"]["parent_id"] == OTHER_PARENT  # old account preserved
    assert crm.accounts["NEW1"]["parent_id"] != OTHER_PARENT

    result = queue(store, crm, [location()])
    assert result.new == 0 and store.list(Status.PENDING) == []


def test_failed_apply_resumes_without_repeating_create(store):
    crm = FakeCrm(
        [*parents(), account("A1", parent_id=OTHER_PARENT, lifetime_revenue=10, outstanding_ar=5)],
        fail_on_update=True,
    )
    queue(store, crm, [location()])
    [p] = store.list(Status.PENDING)
    assert apply_proposal(store, crm, p) is Status.FAILED
    assert crm.creates == 1

    crm.fail_on_update = False
    assert apply_proposal(store, crm, store.get(p.id)) is Status.APPLIED
    assert crm.creates == 1
    assert crm.accounts["A1"]["chow_current_account"] == "NEW1"


def test_reopen_sends_rejected_proposal_back_to_review(store):
    crm = FakeCrm([*parents(), account("A1", name="Old Name")])
    queue(store, crm, [location()])
    [p] = store.list(Status.PENDING)
    store.set_status(p.id, Status.REJECTED)
    store.reopen(p.id)
    assert store.get(p.id).status is Status.PENDING
    assert store.get(p.id).decided_at is None


def test_revert_restores_previous_values(store):
    crm = FakeCrm([*parents(), account("A1", name="Old Name", note="keep me")])
    before = copy.deepcopy(crm.accounts["A1"])
    queue(store, crm, [location()])
    [p] = store.list(Status.PENDING)
    apply_proposal(store, crm, p)
    assert crm.accounts["A1"]["name"] == "Bellhaven of Springfield"

    assert revert_proposal(store, crm, store.get(p.id))
    assert crm.accounts["A1"] == before
    assert store.get(p.id).status is Status.PENDING


def test_revert_chow_parks_new_account_and_reapproval_reuses_it(store):
    crm = FakeCrm([*parents(), account("A1", parent_id=OTHER_PARENT, lifetime_revenue=10, outstanding_ar=5)])
    queue(store, crm, [location()])
    [p] = store.list(Status.PENDING)
    apply_proposal(store, crm, p)

    assert revert_proposal(store, crm, store.get(p.id))
    assert crm.accounts["A1"]["chow_current_account"] == ""
    assert crm.accounts["NEW1"]["status"] == "Inactive"
    # The parked account is invisible to matching, so the same proposal comes back unchanged.
    result = queue(store, crm, [location()])
    assert result.new == 0 and result.refreshed == 1

    assert apply_proposal(store, crm, store.get(p.id)) is Status.APPLIED
    assert crm.creates == 1  # reused, not created again
    assert crm.accounts["NEW1"]["status"] == "Active"
    assert crm.accounts["A1"]["chow_current_account"] == "NEW1"


def test_revert_refuses_when_crm_was_edited_since(store):
    crm = FakeCrm([*parents(), account("A1", name="Old Name")])
    queue(store, crm, [location()])
    [p] = store.list(Status.PENDING)
    apply_proposal(store, crm, p)
    crm.accounts["A1"]["name"] = "Edited By Someone Else"

    assert not revert_proposal(store, crm, store.get(p.id))
    assert crm.accounts["A1"]["name"] == "Edited By Someone Else"
    stored = store.get(p.id)
    assert stored.status is Status.APPLIED and stored.error.startswith("Undo failed")


def test_stale_proposal_is_not_written(store):
    crm = FakeCrm([*parents(), account("A1", name="Old Name")])
    queue(store, crm, [location()])
    [p] = store.list(Status.PENDING)
    crm.accounts["A1"]["name"] = "Edited By Someone Else"
    assert apply_proposal(store, crm, p) is Status.FAILED
    assert crm.accounts["A1"]["name"] == "Edited By Someone Else"
    assert "changed in the CRM" in store.get(p.id).error
