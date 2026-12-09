"""Executes an approved proposal against the CRM, and reverses one on request."""

from __future__ import annotations

from typing import Any

from .crm import CrmClient, CrmError
from .models import NEW_ACCOUNT_REF, REVERTED_NOTE_MARKER
from .store import Status, Store, StoredProposal


class StaleProposalError(RuntimeError):
    pass


def _resolve(fields: dict[str, Any], new_account_id: str | None) -> dict[str, Any]:
    resolved = {}
    for key, value in fields.items():
        if value == NEW_ACCOUNT_REF:
            if new_account_id is None:
                raise RuntimeError(f"{key} references the new account before it was created")
            value = new_account_id
        resolved[key] = value
    return resolved


def _check_not_stale(crm: CrmClient, account_id: str, expected: dict[str, Any]) -> None:
    current = crm.get_account(account_id)
    drifted = {k: (v, current.get(k)) for k, v in expected.items() if current.get(k) != v}
    if drifted:
        detail = "; ".join(f"{k}: expected {a!r}, now {b!r}" for k, (a, b) in drifted.items())
        raise StaleProposalError(
            f"Account {account_id} changed in the CRM since this proposal was made ({detail}). "
            "Re-run the pipeline to get a fresh proposal."
        )


def apply_proposal(store: Store, crm: CrmClient, proposal: StoredProposal) -> Status:
    """Run the proposal's operations in order. Progress is saved after each step, so
    a failed proposal can be retried without repeating writes that already landed."""
    if proposal.status not in (Status.PENDING, Status.FAILED):
        raise ValueError(f"Proposal {proposal.id} is {proposal.status}; only pending or failed can be applied")

    operations = proposal.payload["operations"]
    expected = proposal.payload.get("expected", {})
    results = list(proposal.results)
    new_account_id = next((r["account_id"] for r in results if r["op"] == "create"), None)

    try:
        if not results:
            for account_id, fields in expected.items():
                _check_not_stale(crm, account_id, fields)
        for index, op in enumerate(operations):
            if index < len(results):
                continue  # completed on an earlier attempt
            if op["op"] == "create":
                if proposal.recycled_account_id:
                    # Approved, reverted, approved again: reactivate the account made the first
                    # time rather than leaving a second copy behind (the API can't delete).
                    crm.update_account(proposal.recycled_account_id, op["fields"])
                    new_account_id = proposal.recycled_account_id
                else:
                    new_account_id = crm.create_account(op["fields"])["account_id"]
                results.append({"op": "create", "account_id": new_account_id})
            elif op["op"] == "update":
                crm.update_account(op["account_id"], _resolve(op["fields"], new_account_id))
                results.append({"op": "update", "account_id": op["account_id"]})
            else:
                raise ValueError(f"Unknown operation {op['op']!r}")
            store.save_results(proposal.id, results)
    except (CrmError, StaleProposalError, RuntimeError, ValueError) as exc:
        store.set_status(proposal.id, Status.FAILED, str(exc))
        return Status.FAILED

    store.set_status(proposal.id, Status.APPLIED)
    return Status.APPLIED


def revert_proposal(store: Store, crm: CrmClient, proposal: StoredProposal) -> bool:
    """Undo an approval: put every field this proposal wrote back to its previous value,
    and retire any account it created (the API has no delete). The proposal goes back to
    the queue, undecided. Refuses if someone changed those fields in the CRM since."""
    if not proposal.results:
        raise ValueError(f"Proposal {proposal.id} hasn't written anything to undo")

    operations = proposal.payload["operations"]
    previous = proposal.payload.get("expected", {})
    done = list(zip(operations, proposal.results))
    created_id = next((r["account_id"] for r in proposal.results if r["op"] == "create"), None)

    try:
        for op, _ in done:
            if op["op"] == "update":
                _check_not_stale(crm, op["account_id"], _resolve(op["fields"], created_id))
        for op, result in reversed(done):
            if op["op"] == "update":
                before = previous[op["account_id"]]
                crm.update_account(op["account_id"], {k: before[k] for k in op["fields"]})
            else:
                crm.update_account(
                    result["account_id"],
                    {
                        "status": "Inactive",
                        "note": f"{REVERTED_NOTE_MARKER}: created by proposal #{proposal.id}, then the approval "
                        "was undone by a reviewer. Reactivated automatically if the proposal is approved again.",
                    },
                )
    except (CrmError, StaleProposalError) as exc:
        message = str(exc)
        if isinstance(exc, StaleProposalError):
            message = message.replace("since this proposal was made", "since this proposal was applied")
            message = message.replace("Re-run the pipeline to get a fresh proposal.", "Undo it by hand in the CRM.")
        store.set_error(proposal.id, f"Undo failed: {message}")
        return False

    store.mark_reverted(proposal.id, created_id)
    return True
