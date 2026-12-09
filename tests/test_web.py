from __future__ import annotations

from fastapi.testclient import TestClient

from bellhaven_sync.config import Settings
from bellhaven_sync.matching import CrmSnapshot, reconcile
from bellhaven_sync.store import Status, Store
from bellhaven_sync.web import create_app

from .conftest import OTHER_PARENT, account, location, parents


def test_every_page_renders(tmp_path):
    db = tmp_path / "queue.db"
    accounts = [
        *parents(),
        account("A1", name="Old Name"),  # update
        account("A2", name="Copy", parent_id=OTHER_PARENT),  # duplicate
        account("A3", billing_street="1 Elm St", name="Gone"),  # not on website
        account("A4", billing_street="5 Oak St", billing_city="Dayton", parent_id=OTHER_PARENT,
                lifetime_revenue=10, outstanding_ar=5, name="Bellhaven of Dayton"),  # chow
    ]  # fmt: skip
    locations = [
        location(),
        location(slug="dayton", name="Bellhaven of Dayton", street="5 Oak St", city="Dayton", zip="45402"),
        location(slug="new", name="Bellhaven of Xenia", street="7 Pine St", city="Xenia", zip="45385"),
    ]
    proposals, report = reconcile(locations, CrmSnapshot(accounts, []))
    store = Store(db)
    run_id = store.start_run()
    queued = store.sync_proposals(run_id, proposals)
    store.finish_run(run_id, {"run_id": run_id, "locations_scraped": 3, "crm_accounts": len(accounts),
                              "queue": {"new": queued.new, "refreshed": 0, "skipped_decided": 0, "superseded": 0}},
                     report)  # fmt: skip
    ids = [p.id for p in store.list()]
    rejected = next(p for p in store.list() if p.confidence == "high")
    store.set_status(rejected.id, Status.REJECTED)
    store.close()

    settings = Settings(api_token="t", website_url="https://x.test", api_url="https://x.test/api/v1", db_path=db)
    client = TestClient(create_app(settings))
    for path in ["/checklist", "/proposals", "/proposals?status=applied", "/report", *[f"/proposals/{i}" for i in ids]]:
        response = client.get(path)
        assert response.status_code == 200, path
    assert "Billing rule audit" in client.get("/checklist").text

    # A rejected "approve" item is flagged everywhere and can be sent back to review.
    assert "recommended to approve" in client.get(f"/proposals/{rejected.id}").text
    assert "go against the recommendation" in client.get("/checklist").text
    assert client.post(f"/proposals/{rejected.id}/reopen").status_code == 200
    assert "Waiting for your decision" in client.get(f"/proposals/{rejected.id}").text
