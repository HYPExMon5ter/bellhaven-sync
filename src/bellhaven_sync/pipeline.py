"""One end-to-end run: scrape, snapshot the CRM, match, and queue proposals."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict
from typing import Any

from .config import Settings
from .crm import CrmClient
from .matching import CrmSnapshot, reconcile
from .scraper import scrape_locations
from .store import Store


def run_pipeline(settings: Settings, store: Store) -> dict[str, Any]:
    run_id = store.start_run()
    locations = scrape_locations(settings.website_url)
    with CrmClient(settings.api_url, settings.api_token) as crm:
        snapshot = CrmSnapshot(crm.list_accounts(), crm.list_contacts())

    proposals, report = reconcile(locations, snapshot)
    synced = store.sync_proposals(run_id, proposals)
    summary = {
        "run_id": run_id,
        "locations_scraped": len(locations),
        "crm_accounts": len(snapshot.accounts),
        "location_status": dict(Counter(row["status"] for row in report.locations)),
        "proposals_generated": dict(Counter(str(p.kind) for p in proposals)),
        "queue": asdict(synced),
    }
    store.finish_run(run_id, summary, report)
    return summary
