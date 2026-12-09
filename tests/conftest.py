from __future__ import annotations

from typing import Any

from bellhaven_sync.config import BELLHAVEN_PARENT_NAME
from bellhaven_sync.models import Location

BELLHAVEN = "001BELLHAVEN"
OTHER_PARENT = "001OTHERPARENT"


def account(account_id: str, **overrides: Any) -> dict[str, Any]:
    base = {
        "account_id": account_id,
        "name": "Bellhaven of Springfield",
        "parent_id": BELLHAVEN,
        "parent_name": BELLHAVEN_PARENT_NAME,
        "billing_street": "100 Main Street",
        "billing_city": "Springfield",
        "billing_state": "OH",
        "billing_zip": "45501",
        "care_type": "Assisted Living",
        "status": "Active",
        "phone": "(555) 000-0000",
        "lifetime_revenue": 0,
        "outstanding_ar": 0,
        "chow_current_account": "",
        "duplicate_of_account": "",
        "note": "",
    }
    return {**base, **overrides}


def parents() -> list[dict[str, Any]]:
    return [
        account(BELLHAVEN, name=BELLHAVEN_PARENT_NAME, parent_id="", billing_street="", billing_city="",
                billing_state="", billing_zip="", care_type=""),
        account(OTHER_PARENT, name="Other Group (Parent Account)", parent_id="", billing_street="",
                billing_city="", billing_state="", billing_zip="", care_type=""),
    ]  # fmt: skip


def location(**overrides: Any) -> Location:
    base = dict(
        slug="bellhaven-of-springfield",
        url="https://example.test/communities/bellhaven-of-springfield",
        name="Bellhaven of Springfield",
        street="100 Main St",
        city="Springfield",
        state="OH",
        zip="45501",
        care_offerings=("Assisted Living",),
        administrator="Pat Lee",
        phone="(555) 000-0000",
    )
    return Location(**{**base, **overrides})


def contact(account_id: str, name: str, title: str = "Administrator") -> dict[str, Any]:
    return {"contact_id": f"c-{account_id}-{name}", "account_id": account_id, "name": name, "title": title, "is_active": True}
