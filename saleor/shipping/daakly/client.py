"""HTTP client for Daakly API v1 (India Post booking, quotes, labels, tracking)."""

import logging
import time
from typing import Any

import requests

from .config import DaaklyConfig, get_daakly_config
from .exceptions import DaaklyAPIError

logger = logging.getLogger(__name__)

RETRYABLE_ERROR_CODES = {
    "rate_limited",
    "carrier_error",
    "carrier_unavailable",
    "idempotency_in_progress",
}
NON_RETRYABLE_5XX_CODES = {"service_paused"}


def _format_validation_fields(details: Any) -> str:
    if not isinstance(details, dict):
        return ""
    fields = details.get("fields")
    if not isinstance(fields, dict) or not fields:
        return ""
    return "; ".join(f"{k}: {v}" for k, v in fields.items())


class DaaklyClient:
    """Client for https://api.daakly.com/api/v1 using X-API-Key authentication."""

    def __init__(self, config: DaaklyConfig | None = None):
        self.config = config or get_daakly_config()

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        require_auth: bool = True,
        max_retries: int = 3,
    ) -> Any:
        if require_auth:
            self.config.validate_credentials()

        url = f"{self.config.base_url}{path}"
        headers: dict[str, str] = {"Accept": "application/json"}
        if self.config.api_key:
            headers["X-API-Key"] = self.config.api_key
        if json_body is not None:
            headers["Content-Type"] = "application/json"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key

        backoff_seconds = 1.0
        for attempt in range(max_retries + 1):
            try:
                resp = requests.request(
                    method=method,
                    url=url,
                    json=json_body,
                    params=params,
                    headers=headers,
                    timeout=self.config.timeout_seconds,
                )
            except requests.RequestException as exc:
                if attempt < max_retries:
                    time.sleep(backoff_seconds)
                    backoff_seconds = min(backoff_seconds * 2, 8.0)
                    continue
                logger.exception("Daakly network error on %s %s", method, path)
                raise DaaklyAPIError(
                    f"Failed to connect to Daakly API: {exc}",
                    code="daakly_network_error",
                ) from exc

            request_id = resp.headers.get("X-Request-ID")
            try:
                data = resp.json()
            except ValueError:
                data = resp.text

            if resp.status_code < 400:
                return data

            err_obj = data.get("error") if isinstance(data, dict) else None
            if isinstance(err_obj, dict):
                err_code = str(err_obj.get("code") or "daakly_api_error")
                err_msg = str(
                    err_obj.get("message")
                    or f"Daakly API error (HTTP {resp.status_code})."
                )
                err_details = err_obj.get("details")
                request_id = err_obj.get("request_id") or request_id
                field_detail = _format_validation_fields(err_details)
                if field_detail and err_code == "validation_error":
                    err_msg = f"{err_msg} ({field_detail})"
            else:
                err_code = "daakly_api_error"
                err_msg = (
                    data.strip()[:300]
                    if isinstance(data, str) and data.strip()
                    else f"Daakly API error (HTTP {resp.status_code})."
                )
                err_details = data

            should_retry = False
            wait_for = backoff_seconds
            if err_code in RETRYABLE_ERROR_CODES:
                should_retry = True
                if err_code == "rate_limited":
                    retry_after = resp.headers.get("Retry-After")
                    if retry_after and retry_after.isdigit():
                        wait_for = min(float(int(retry_after)), 15.0)
            elif resp.status_code >= 500 and err_code not in NON_RETRYABLE_5XX_CODES:
                should_retry = True

            if should_retry and attempt < max_retries:
                time.sleep(wait_for)
                backoff_seconds = min(backoff_seconds * 2, 8.0)
                continue

            logger.warning(
                "Daakly API error %s (%s) on %s %s [request_id=%s]",
                err_code,
                resp.status_code,
                method,
                path,
                request_id,
            )
            raise DaaklyAPIError(
                err_msg,
                code=err_code,
                status_code=resp.status_code,
                request_id=request_id,
                details=err_details,
            )

        raise DaaklyAPIError("Daakly API retry exhausted.", code="daakly_network_error")

    def get_quotes(self, payload: dict[str, Any]) -> dict[str, Any]:
        # Works with or without X-API-Key; with key returns account pricing + quote_id
        data = self._request(
            "POST",
            "/quotes",
            json_body=payload,
            require_auth=bool(self.config.api_key),
        )
        return data if isinstance(data, dict) else {}

    def create_shipment(
        self, payload: dict[str, Any], *, idempotency_key: str
    ) -> dict[str, Any]:
        data = self._request(
            "POST",
            "/shipments",
            json_body=payload,
            idempotency_key=idempotency_key,
        )
        if not isinstance(data, dict) or not data.get("id"):
            raise DaaklyAPIError(
                "Daakly did not return a shipment ID.",
                code="daakly_invalid_response",
                details=data,
            )
        return data

    def get_shipment(self, shipment_id: str) -> dict[str, Any]:
        data = self._request("GET", f"/shipments/{shipment_id}")
        return data if isinstance(data, dict) else {}

    def get_label_file_link(
        self, shipment_id: str, *, regenerate: bool = False
    ) -> dict[str, Any]:
        params = {"regenerate": "true"} if regenerate else None
        data = self._request("GET", f"/shipments/{shipment_id}/label", params=params)
        if not isinstance(data, dict) or not data.get("url"):
            raise DaaklyAPIError(
                "Daakly did not return a label download URL.",
                code="daakly_invalid_response",
                details=data,
            )
        return data

    def download_label_pdf(
        self, shipment_id: str, *, regenerate: bool = False
    ) -> tuple[bytes, str]:
        link = self.get_label_file_link(shipment_id, regenerate=regenerate)
        url = str(link["url"])
        filename = str(link.get("filename") or f"daakly-label-{shipment_id}.pdf")
        try:
            resp = requests.get(url, timeout=self.config.timeout_seconds)
        except requests.RequestException as exc:
            raise DaaklyAPIError(
                f"Failed to download Daakly label PDF: {exc}",
                code="daakly_network_error",
            ) from exc

        if resp.status_code >= 400 or not resp.content:
            raise DaaklyAPIError(
                f"Failed to download Daakly label PDF (HTTP {resp.status_code}).",
                code="daakly_label_error",
                status_code=resp.status_code,
            )
        return resp.content, filename

    def cancel_shipment(
        self, shipment_id: str, *, reason: str | None = None
    ) -> dict[str, Any]:
        body = {"reason": reason[:200]} if reason and reason.strip() else None
        data = self._request(
            "POST", f"/shipments/{shipment_id}/cancel", json_body=body
        )
        return data if isinstance(data, dict) else {}

    def get_addresses(self, *, kind: str = "pickup") -> list[dict[str, Any]]:
        data = self._request("GET", "/addresses", params={"kind": kind})
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            return [item for item in data["items"] if isinstance(item, dict)]
        return []

    def get_post_offices(
        self, pincode: str, *, bookable_only: bool = True
    ) -> list[dict[str, Any]]:
        clean_pin = "".join(ch for ch in str(pincode) if ch.isdigit())
        data = self._request(
            "GET",
            "/post-offices",
            params={
                "pincode": clean_pin,
                "bookable_only": "true" if bookable_only else "false",
            },
            require_auth=False,
        )
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            return [item for item in data["items"] if isinstance(item, dict)]
        return []

    def get_wallet(self) -> dict[str, Any]:
        data = self._request("GET", "/wallet")
        return data if isinstance(data, dict) else {}

    def get_booking_status(self) -> dict[str, Any]:
        data = self._request("GET", "/config/booking-status", require_auth=False)
        return data if isinstance(data, dict) else {}
