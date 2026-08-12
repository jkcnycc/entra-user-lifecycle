"""A small Microsoft Graph client - only the calls this tool actually makes.

Deliberately not the official SDK. The whole point of the project is that every
write is visible and auditable, and a thin client over requests keeps the HTTP
in plain sight where it can be logged and tested.
"""
from __future__ import annotations

import logging
import time
from typing import Dict, Iterator, List, Optional

import msal
import requests

log = logging.getLogger(__name__)

GRAPH = "https://graph.microsoft.com/v1.0"
AUTHORITY = "https://login.microsoftonline.com"
MAX_ATTEMPTS = 4


class GraphError(RuntimeError):
    """A Graph call failed in a way that retrying will not fix."""

    def __init__(self, status: int, message: str, request: str):
        super().__init__(f"{request} -> {status}: {message}")
        self.status = status
        self.message = message


class GraphClient:
    def __init__(self, tenant_id: str, client_id: str, client_secret: str,
                 session: Optional[requests.Session] = None):
        self._app = msal.ConfidentialClientApplication(
            client_id=client_id,
            authority=f"{AUTHORITY}/{tenant_id}",
            client_credential=client_secret,
        )
        self._session = session or requests.Session()
        self._token: Optional[str] = None

    # ---- authentication -------------------------------------------------

    def _bearer(self) -> str:
        """MSAL caches internally and refreshes when the token is near expiry,
        so asking every call is cheap and avoids a stale-token branch."""
        result = self._app.acquire_token_for_client(
            scopes=["https://graph.microsoft.com/.default"])
        if "access_token" not in result:
            raise GraphError(401, result.get("error_description", "no token"),
                             "acquire_token")
        self._token = result["access_token"]
        return self._token

    # ---- transport ------------------------------------------------------

    def _call(self, method: str, path: str, **kwargs) -> requests.Response:
        url = path if path.startswith("http") else f"{GRAPH}{path}"
        for attempt in range(1, MAX_ATTEMPTS + 1):
            headers = {"Authorization": f"Bearer {self._bearer()}",
                       "Content-Type": "application/json"}
            headers.update(kwargs.pop("headers", {}))
            try:
                response = self._session.request(method, url, headers=headers,
                                                 timeout=60, **kwargs)
            except requests.RequestException as exc:
                if attempt == MAX_ATTEMPTS:
                    raise GraphError(0, f"{type(exc).__name__}: {exc}",
                                     f"{method} {path}") from exc
                wait = 2 ** attempt
                log.warning("%s %s failed (%s), retrying in %ss",
                            method, path, type(exc).__name__, wait)
                time.sleep(wait)
                continue

            # Graph throttles with 429 and tells you how long to wait; 503 and
            # 504 are transient the same way. Anything else is ours to fix.
            if response.status_code in (429, 503, 504):
                if attempt == MAX_ATTEMPTS:
                    raise GraphError(response.status_code, response.text[:200],
                                     f"{method} {path}")
                wait = int(response.headers.get("Retry-After", 2 ** attempt))
                log.warning("throttled on %s %s, waiting %ss (attempt %d)",
                            method, path, wait, attempt)
                time.sleep(wait)
                continue

            return response
        raise GraphError(0, "exhausted retries", f"{method} {path}")

    def _json_or_raise(self, response: requests.Response, request: str) -> dict:
        if response.status_code >= 400:
            try:
                detail = response.json()["error"]["message"]
            except (ValueError, KeyError):
                detail = response.text[:200]
            raise GraphError(response.status_code, detail, request)
        if not response.content:
            return {}
        return response.json()

    # ---- reads ----------------------------------------------------------

    def paged(self, path: str, params: Optional[Dict] = None) -> Iterator[dict]:
        """Follow @odata.nextLink. A directory that fits on one page today
        will not next year, and a silent first-page-only read is exactly the
        kind of bug this project exists to avoid."""
        response = self._call("GET", path, params=params or {})
        payload = self._json_or_raise(response, f"GET {path}")
        while True:
            for item in payload.get("value", []):
                yield item
            nxt = payload.get("@odata.nextLink")
            if not nxt:
                return
            payload = self._json_or_raise(self._call("GET", nxt),
                                          "GET nextLink")

    def list_users(self, fields: List[str]) -> List[dict]:
        return list(self.paged("/users", {"$select": ",".join(fields),
                                          "$top": 999}))

    def list_groups(self) -> List[dict]:
        return list(self.paged("/groups", {"$select": "id,displayName",
                                           "$top": 999}))

    def group_member_ids(self, group_id: str) -> List[str]:
        return [m["id"] for m in
                self.paged(f"/groups/{group_id}/members", {"$select": "id",
                                                           "$top": 999})]

    # ---- writes ---------------------------------------------------------

    def create_user(self, body: dict) -> dict:
        return self._json_or_raise(self._call("POST", "/users", json=body),
                                   "POST /users")

    def update_user(self, user_id: str, body: dict) -> None:
        self._json_or_raise(
            self._call("PATCH", f"/users/{user_id}", json=body),
            f"PATCH /users/{user_id}")

    def create_group(self, body: dict) -> dict:
        return self._json_or_raise(self._call("POST", "/groups", json=body),
                                   "POST /groups")

    def add_member(self, group_id: str, user_id: str) -> None:
        body = {"@odata.id": f"{GRAPH}/directoryObjects/{user_id}"}
        self._json_or_raise(
            self._call("POST", f"/groups/{group_id}/members/$ref", json=body),
            f"POST /groups/{group_id}/members")

    def remove_member(self, group_id: str, user_id: str) -> None:
        self._json_or_raise(
            self._call("DELETE", f"/groups/{group_id}/members/{user_id}/$ref"),
            f"DELETE /groups/{group_id}/members/{user_id}")
