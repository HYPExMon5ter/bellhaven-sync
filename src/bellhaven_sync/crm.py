"""Thin client for the Bellhaven CRM sandbox API."""

from __future__ import annotations

from typing import Any

import httpx

from .models import Account, Contact

PAGE_SIZE = 100


class CrmError(RuntimeError):
    pass


class CrmClient:
    def __init__(self, api_url: str, token: str, *, timeout: float = 30.0) -> None:
        self._http = httpx.Client(
            base_url=api_url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> CrmClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self._http.request(method, path, **kwargs)
        if response.is_error:
            raise CrmError(f"{method} {path} -> {response.status_code}: {response.text}")
        return response.json()

    def _list_all(self, path: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page = 1
        while True:
            body = self._request("GET", path, params={"page": page, "page_size": PAGE_SIZE})
            items.extend(body["data"])
            if len(items) >= body["total"] or not body["data"]:
                return items
            page += 1

    def list_accounts(self) -> list[Account]:
        return self._list_all("/accounts")

    def list_contacts(self) -> list[Contact]:
        return self._list_all("/contacts")

    def get_account(self, account_id: str) -> Account:
        return self._request("GET", f"/accounts/{account_id}")

    def create_account(self, fields: dict[str, Any]) -> Account:
        return self._request("POST", "/accounts", json=fields)

    def update_account(self, account_id: str, fields: dict[str, Any]) -> Account:
        return self._request("PATCH", f"/accounts/{account_id}", json=fields)
