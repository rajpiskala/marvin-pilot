"""Narrow Amazing Marvin full-access client with centralized adaptive pacing."""

from __future__ import annotations

import email.utils
import json
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

import httpx

from marvin_pilot import __version__
from marvin_pilot.errors import (
    AmbiguousMutationError,
    AmbiguousServerResponseError,
    CredentialError,
    RemoteError,
)

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_SAFE_ERROR_CHARS = 500
MAX_TRANSIENT_ATTEMPTS = 4
MAX_RATE_LIMIT_ATTEMPTS = 6


@dataclass(frozen=True)
class ConnectionCheck:
    """Sanitized account and HTTP metadata returned by the read-only doctor probe."""

    account_email: str
    account_user_id: str
    method: str
    request_url: str
    status_code: int
    reason_phrase: str


class RequestPacer:
    """Enforce a minimum start interval using a monotonic clock."""

    def __init__(
        self,
        minimum_interval_ms: int,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.minimum_interval_seconds = minimum_interval_ms / 1_000
        self.clock = clock
        self.sleep = sleep
        self.last_request_started: float | None = None

    def wait(self) -> None:
        """Wait until the next request may start and record its start time."""

        now = self.clock()
        if self.last_request_started is not None:
            remaining = self.minimum_interval_seconds - (now - self.last_request_started)
            if remaining > 0:
                self.sleep(remaining)
        self.last_request_started = self.clock()

    def delay(self, seconds: float) -> None:
        """Honor a server-directed or adaptive delay."""

        if seconds > 0:
            self.sleep(seconds)


class MarvinClient:
    """Expose only the documented document get/update/create endpoints needed by v1."""

    def __init__(
        self,
        full_access_token: str,
        *,
        api_base_url: str = "https://serv.amazingmarvin.com/api",
        timeout_seconds: float = 20,
        minimum_request_interval_ms: int = 750,
        transport: httpx.BaseTransport | None = None,
        pacer: RequestPacer | None = None,
        jitter: Callable[[], float] = random.random,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
    ) -> None:
        parsed = urlparse(api_base_url)
        if parsed.scheme != "https" or not parsed.netloc or parsed.query or parsed.fragment:
            raise ValueError("api_base_url must be an HTTPS origin/path without query or fragment")
        self._token = full_access_token
        self._unattended_binding = None
        self._account_proof: tuple[float, ConnectionCheck] | None = None
        self._missing: tuple[str, float] | None = None
        self._jitter = jitter
        self._max_response_bytes = max_response_bytes
        self._pacer = pacer or RequestPacer(minimum_request_interval_ms)
        self._client = httpx.Client(
            base_url=api_base_url.rstrip("/") + "/",
            headers={
                "X-Full-Access-Token": full_access_token,
                "User-Agent": f"marvin-pilot/{__version__}",
                "Accept": "application/json",
            },
            timeout=timeout_seconds,
            transport=transport,
            follow_redirects=False,
        )

    @property
    def api_base_host(self) -> str:
        """Return a receipt-safe origin without credentials."""

        url = self._client.base_url
        return f"{url.scheme}://{url.host}" + (f":{url.port}" if url.port else "")

    @property
    def api_base_url(self) -> str:
        """Return the credential-free configured API base URL."""

        return str(self._client.base_url).rstrip("/")

    def bind_unattended_apply(self) -> None:
        """Scope fast checks to this CLI invocation's single-use, noninteractive client."""
        self._unattended_binding = (self._client, self.api_base_url)

    def _check_binding(self) -> None:
        if self._unattended_binding and (
            self._unattended_binding != (self._client, self.api_base_url)
            or self._client.headers.get("X-Full-Access-Token") != self._token
        ):
            raise CredentialError("unattended client binding changed")

    def consume_recent_absence(self, identifier: str) -> bool:
        """Only an immediately adjacent absence result can serve as the create recheck."""
        self._check_binding()
        proof, self._missing = self._missing, None
        return proof is not None and proof[0] == identifier and time.monotonic() - proof[1] < 1

    def close(self) -> None:
        self._client.close()

    def delay_before_reconciled_retry(self, attempt: int) -> None:
        """Back off before an executor retries a mutation proven not to have happened."""

        self._pacer.delay(min(30.0, (2**attempt) + self._jitter()))

    def __enter__(self) -> MarvinClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _safe_response_text(self, response: httpx.Response) -> str:
        content = response.content[:MAX_SAFE_ERROR_CHARS]
        rendered = content.decode("utf-8", errors="replace").replace(self._token, "[REDACTED]")
        return rendered.replace("\r", " ").replace("\n", " ")

    def _retry_after_seconds(self, response: httpx.Response, attempt: int) -> float:
        header = response.headers.get("Retry-After")
        if header:
            try:
                return max(0.0, float(header))
            except ValueError:
                try:
                    retry_at = email.utils.parsedate_to_datetime(header)
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=UTC)
                    return max(0.0, (retry_at - datetime.now(UTC)).total_seconds())
                except (TypeError, ValueError, OverflowError):
                    pass
        return min(30.0, (2**attempt) + self._jitter())

    @staticmethod
    def _is_logical_rate_limit(response: httpx.Response) -> bool:
        """Recognize Marvin's HTTP-200 representation of an unexecuted rate limit."""

        if not response.is_success or not response.content:
            return False
        try:
            value = response.json()
        except json.JSONDecodeError:
            return False
        return isinstance(value, dict) and value.get("error") == "too_many_requests"

    def _request(
        self,
        method: str,
        endpoint: str,
        *,
        params: dict[str, str] | None = None,
        payload: dict[str, Any] | None = None,
        mutation: bool = False,
        allowed_statuses: frozenset[int] = frozenset(),
    ) -> httpx.Response:
        self._missing = None
        transient_attempts = 0
        rate_limit_attempts = 0
        while True:
            self._pacer.wait()
            self._check_binding()
            try:
                response = self._client.request(method, endpoint, params=params, json=payload)
            except httpx.TimeoutException as exc:
                if mutation:
                    raise AmbiguousMutationError(
                        f"{method} {endpoint} timed out; remote outcome must be reconciled"
                    ) from exc
                transient_attempts += 1
                if transient_attempts < MAX_TRANSIENT_ATTEMPTS:
                    self._pacer.delay(min(30.0, (2 ** (transient_attempts - 1)) + self._jitter()))
                    continue
                raise RemoteError(f"{method} {endpoint} timed out") from exc
            except httpx.HTTPError as exc:
                raise RemoteError(f"{method} {endpoint} failed: {type(exc).__name__}") from exc

            if len(response.content) > self._max_response_bytes:
                raise RemoteError(
                    f"{method} {endpoint} returned more than {self._max_response_bytes} bytes",
                    http_status_code=response.status_code,
                )
            if response.status_code in {401, 403}:
                raise CredentialError(
                    "Amazing Marvin rejected the full-access credential "
                    f"(HTTP {response.status_code})",
                    http_status_code=response.status_code,
                )
            if response.status_code in allowed_statuses:
                return response
            if response.status_code == 429 or self._is_logical_rate_limit(response):
                rate_limit_attempts += 1
                if rate_limit_attempts < MAX_RATE_LIMIT_ATTEMPTS:
                    self._pacer.delay(self._retry_after_seconds(response, rate_limit_attempts - 1))
                    continue
                detail = (
                    f"HTTP {response.status_code}"
                    if response.status_code == 429
                    else "HTTP 200 logical rate-limit response"
                )
                raise RemoteError(
                    f"{method} {endpoint} remained rate limited after "
                    f"{MAX_RATE_LIMIT_ATTEMPTS} attempts ({detail})",
                    http_status_code=response.status_code,
                )
            if not mutation and response.status_code == 503:
                transient_attempts += 1
                if transient_attempts < MAX_TRANSIENT_ATTEMPTS:
                    self._pacer.delay(self._retry_after_seconds(response, transient_attempts - 1))
                    continue
            if mutation and response.status_code >= 500:
                raise AmbiguousServerResponseError(
                    f"{method} {endpoint} returned HTTP {response.status_code}; "
                    "remote outcome must be reconciled",
                    http_status_code=response.status_code,
                )
            if response.status_code >= 400:
                detail = self._safe_response_text(response)
                suffix = f": {detail}" if detail else ""
                raise RemoteError(
                    f"{method} {endpoint} returned HTTP {response.status_code}{suffix}",
                    http_status_code=response.status_code,
                )
            return response

    def _json_value(self, response: httpx.Response, *, required_object: bool) -> Any:
        if response.status_code == 204 or not response.content:
            if required_object:
                raise RemoteError("Amazing Marvin returned an empty document response")
            return None
        try:
            value = response.json()
        except json.JSONDecodeError as exc:
            raise RemoteError("Amazing Marvin returned malformed JSON") from exc
        if required_object and not isinstance(value, dict):
            raise RemoteError("Amazing Marvin returned a non-object document response")
        return value

    def get_doc(self, item_id: str) -> dict[str, Any] | None:
        """Fetch one document; normalize Marvin/CouchDB missing responses to ``None``."""

        response = self._request(
            "GET", "doc", params={"id": item_id}, allowed_statuses=frozenset({404})
        )
        document = (
            {"error": "not_found", "reason": "missing"}
            if response.status_code == 404
            else self._json_value(response, required_object=True)
        )
        if document.get("error") == "not_found" and document.get("reason") in {
            "missing",
            "deleted",
        }:
            if self._unattended_binding:
                self._missing = (item_id, time.monotonic())
            return None
        if "error" in document:
            error = str(document.get("error", "unknown"))[:100]
            reason = str(document.get("reason", "unknown"))[:200]
            raise RemoteError(f"GET doc returned an error document: {error}: {reason}")
        return document

    def check_connection(self) -> ConnectionCheck:
        """Verify full-access authentication and return canonical account identity."""

        self._check_binding()
        if self._unattended_binding and self._account_proof:
            when, account = self._account_proof
            if time.monotonic() - when < 60:
                return account
        self._account_proof = None
        response = self._request("GET", "me")
        if not response.is_success:
            raise RemoteError(
                f"GET me returned unexpected HTTP {response.status_code}",
                http_status_code=response.status_code,
            )
        try:
            value = response.json()
        except json.JSONDecodeError as exc:
            raise RemoteError(
                "Amazing Marvin returned malformed JSON for the account profile",
                http_status_code=response.status_code,
            ) from exc
        if not isinstance(value, dict):
            raise RemoteError(
                "Amazing Marvin returned a non-object account profile",
                http_status_code=response.status_code,
            )
        if "error" in value:
            error = str(value.get("error", "unknown"))[:100]
            reason = str(value.get("reason", "unknown"))[:200]
            raise RemoteError(
                f"GET me returned an error response: {error}: {reason}",
                http_status_code=response.status_code,
            )

        email = value.get("email")
        user_id = value.get("userId")
        if (
            not isinstance(email, str)
            or not email.strip()
            or len(email) > 320
            or any(ord(character) < 32 for character in email)
        ):
            raise RemoteError(
                "Amazing Marvin returned an invalid account email",
                http_status_code=response.status_code,
            )
        if isinstance(user_id, bool) or not isinstance(user_id, (str, int)):
            raise RemoteError(
                "Amazing Marvin returned an invalid account user ID",
                http_status_code=response.status_code,
            )
        rendered_user_id = str(user_id)
        if not rendered_user_id or len(rendered_user_id) > 100 or not rendered_user_id.isdigit():
            raise RemoteError(
                "Amazing Marvin returned an invalid account user ID",
                http_status_code=response.status_code,
            )

        account = ConnectionCheck(
            account_email=email,
            account_user_id=rendered_user_id,
            method=response.request.method,
            request_url=str(response.request.url),
            status_code=response.status_code,
            reason_phrase=response.reason_phrase,
        )
        self._account_proof = (time.monotonic(), account)
        return account

    def get_labels(self) -> list[dict[str, Any]]:
        """Fetch label metadata using the full token's compatible read endpoint."""

        response = self._request("GET", "labels")
        value = self._json_value(response, required_object=False)
        if not isinstance(value, list) or not all(
            isinstance(item, dict) and isinstance(item.get("_id"), str) for item in value
        ):
            raise RemoteError("Amazing Marvin returned malformed label metadata")
        return value

    def get_categories(self) -> list[dict[str, Any]]:
        """Read all categories/projects in one request, without a task inventory."""

        response = self._request("GET", "categories")
        value = self._json_value(response, required_object=False)
        if not isinstance(value, list) or not all(
            isinstance(item, dict)
            and isinstance(item.get("_id"), str)
            and bool(item["_id"])
            and isinstance(item.get("title"), str)
            and item.get("type") in ("category", "project")
            for item in value
        ):
            raise RemoteError("Amazing Marvin returned malformed category/project metadata")
        return value

    def get_children(self, parent_id: str) -> list[dict[str, Any]]:
        """Fetch direct open children of one category/project."""

        response = self._request("GET", "children", params={"parentId": parent_id})
        value = self._json_value(response, required_object=False)
        if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
            raise RemoteError("Amazing Marvin returned malformed child metadata")
        return value

    def get_today_items(self, day: str) -> list[dict[str, Any]]:
        """Fetch Marvin's authoritative Today selection, including rollover rules."""

        response = self._request("GET", "todayItems", params={"date": day})
        value = self._json_value(response, required_object=False)
        if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
            raise RemoteError("Amazing Marvin returned malformed Today items")
        return value

    def update_doc(self, item_id: str, setters: list[dict[str, Any]]) -> Any:
        """Update multiple fields on exactly one document."""

        response = self._request(
            "POST",
            "doc/update",
            payload={"itemId": item_id, "setters": setters},
            mutation=True,
        )
        return self._json_value(response, required_object=False)

    def create_doc(self, document: dict[str, Any]) -> Any:
        """Create exactly one reviewed task, project, or recurrence-template document."""

        response = self._request("POST", "doc/create", payload=document, mutation=True)
        return self._json_value(response, required_object=False)

    def delete_doc(self, item_id: str) -> Any:
        """Delete one document through Marvin's API-level deletion endpoint."""

        response = self._request(
            "POST",
            "doc/delete",
            payload={"itemId": item_id},
            mutation=True,
        )
        return self._json_value(response, required_object=False)
