"""Unified customer-facing shipment tracking normalization for Ekart, Daakly, and manual fulfillments."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from django.core.cache import cache

from ..order import FulfillmentStatus
from .daakly import DaaklyClient, DaaklyError, get_daakly_config
from .daakly.payload import PUBLIC_TRACKING_URL_TEMPLATE as DAAKLY_TRACKING_URL_TEMPLATE
from .ekart import EkartClient, EkartError, get_ekart_config
from .ekart.payload import PUBLIC_TRACKING_URL_TEMPLATE as EKART_TRACKING_URL_TEMPLATE

logger = logging.getLogger(__name__)

ACTIVE_CACHE_TTL_SECONDS = 300  # 5 minutes for in-flight parcels
FINAL_CACHE_TTL_SECONDS = 86400  # 24 hours for delivered / cancelled parcels
FORCE_REFRESH_COOLDOWN_SECONDS = 30
LOOKUP_RATE_LIMIT_MAX_ATTEMPTS = 12
LOOKUP_RATE_LIMIT_WINDOW_SECONDS = 300


class TrackingStage:
    PROCESSING = "PROCESSING"
    BOOKED = "BOOKED"
    IN_TRANSIT = "IN_TRANSIT"
    OUT_FOR_DELIVERY = "OUT_FOR_DELIVERY"
    DELIVERED = "DELIVERED"
    DELIVERY_ATTEMPTED = "DELIVERY_ATTEMPTED"
    RETURN_TO_ORIGIN = "RETURN_TO_ORIGIN"
    CANCELLED = "CANCELLED"


STAGE_LABELS: dict[str, str] = {
    TrackingStage.PROCESSING: "Preparing for dispatch",
    TrackingStage.BOOKED: "Label created / Ready for pickup",
    TrackingStage.IN_TRANSIT: "In transit",
    TrackingStage.OUT_FOR_DELIVERY: "Out for delivery",
    TrackingStage.DELIVERED: "Delivered",
    TrackingStage.DELIVERY_ATTEMPTED: "Delivery attempted",
    TrackingStage.RETURN_TO_ORIGIN: "Returning to seller",
    TrackingStage.CANCELLED: "Cancelled",
}

FINAL_STAGES = {
    TrackingStage.DELIVERED,
    TrackingStage.CANCELLED,
    TrackingStage.RETURN_TO_ORIGIN,
}


@dataclass(frozen=True)
class NormalizedTrackingEvent:
    timestamp: str | None
    status: str | None
    description: str | None
    location: str | None
    remarks: str | None = None
    non_delivery_reason: str | None = None


@dataclass
class NormalizedShipmentTracking:
    fulfillment_id: str
    fulfillment_order: int
    fulfillment_status: str
    created_at: datetime
    carrier_code: str
    carrier_name: str
    service_name: str | None
    tracking_number: str | None
    tracking_url: str | None
    stage: str
    stage_label: str
    raw_status: str | None
    delivered: bool
    expected_delivery_date: str | None
    delivered_at: str | None
    payment_mode: str | None
    cod_amount: str | None
    last_updated_at: str | None
    is_live: bool
    sync_error: str | None = None
    events: list[NormalizedTrackingEvent] = field(default_factory=list)


def normalize_order_number(raw: str | None) -> int | None:
    """Parse user-entered order number like '1042', '#1042', or 'ORD-1042'."""
    if not raw:
        return None
    cleaned = re.sub(r"^\s*(?:ord[-_\s]*|#)\s*", "", str(raw).strip(), flags=re.IGNORECASE)
    cleaned = cleaned.strip()
    if not cleaned.isdigit():
        return None
    num = int(cleaned)
    return num if num > 0 else None


def normalize_phone_last10(raw: str | None) -> str:
    """Extract normalized last 10 digits for Indian phone comparison."""
    digits = re.sub(r"\D", "", str(raw or ""))
    if len(digits) >= 10:
        return digits[-10:]
    return ""


def verify_order_contact(order: Any, contact: str | None) -> bool:
    """Verify customer email or 10-digit phone number against an order."""
    if not contact or not contact.strip():
        return False

    needle = contact.strip()
    if "@" in needle:
        target_email = needle.lower()
        order_email = (getattr(order, "user_email", None) or "").strip().lower()
        user_obj = getattr(order, "user", None)
        account_email = (getattr(user_obj, "email", None) or "").strip().lower()
        return bool(target_email and target_email in {order_email, account_email})

    needle_phone = normalize_phone_last10(needle)
    if len(needle_phone) != 10:
        return False

    candidates: set[str] = set()
    for addr_attr in ("shipping_address", "billing_address"):
        addr = getattr(order, addr_attr, None)
        if addr:
            p = normalize_phone_last10(getattr(addr, "phone", None))
            if p:
                candidates.add(p)

    return needle_phone in candidates


def check_and_increment_lookup_rate_limit(scope_key: str) -> bool:
    """Return True if lookup attempt is allowed, False if rate-limited."""
    cache_key = f"tracking:lookup_fail:{scope_key}"
    count = cache.get(cache_key) or 0
    if int(count) >= LOOKUP_RATE_LIMIT_MAX_ATTEMPTS:
        return False
    return True


def record_lookup_failure(scope_key: str) -> None:
    cache_key = f"tracking:lookup_fail:{scope_key}"
    count = int(cache.get(cache_key) or 0) + 1
    cache.set(cache_key, count, timeout=LOOKUP_RATE_LIMIT_WINDOW_SECONDS)


def clear_lookup_failures(scope_key: str) -> None:
    cache.delete(f"tracking:lookup_fail:{scope_key}")


def mask_person_name(first_name: str | None, last_name: str | None) -> str | None:
    parts = []
    for part in (first_name or "", last_name or ""):
        clean = part.strip()
        if not clean:
            continue
        if len(clean) <= 1:
            parts.append(clean)
        elif len(clean) == 2:
            parts.append(clean[0] + "*")
        else:
            parts.append(clean[0] + "*" * min(len(clean) - 1, 4))
    return " ".join(parts) if parts else None


def format_daakly_service_label(service: str | None) -> str | None:
    svc = (service or "").strip().lower()
    if svc == "speed_post":
        return "Speed Post"
    if svc == "business_parcel":
        return "Business Parcel"
    return service or None


def format_ekart_service_label(service: str | None) -> str | None:
    svc = (service or "").strip().upper()
    if svc == "EXPRESS":
        return "Express"
    if svc == "SURFACE":
        return "Surface"
    return service or None


def normalize_ekart_stage(
    raw_status: str | None,
    *,
    delivered: bool = False,
    fulfillment_status: str | None = None,
) -> str:
    if fulfillment_status == FulfillmentStatus.CANCELED:
        return TrackingStage.CANCELLED
    if delivered:
        return TrackingStage.DELIVERED

    s = (raw_status or "").strip().lower()
    if not s:
        if fulfillment_status in {FulfillmentStatus.RETURNED, FulfillmentStatus.REFUNDED_AND_RETURNED}:
            return TrackingStage.RETURN_TO_ORIGIN
        return TrackingStage.BOOKED

    if "cancel" in s:
        return TrackingStage.CANCELLED
    if "delivered" in s and "undelivered" not in s and "not delivered" not in s:
        return TrackingStage.DELIVERED
    if any(k in s for k in ("out for delivery", "ofd", "out_for_delivery")):
        return TrackingStage.OUT_FOR_DELIVERY
    if any(k in s for k in ("undelivered", "delivery attempted", "attempt failed", "ndr", "failed")):
        return TrackingStage.DELIVERY_ATTEMPTED
    if any(k in s for k in ("rto", "return to origin", "returned", "return")):
        return TrackingStage.RETURN_TO_ORIGIN
    if any(
        k in s
        for k in (
            "in transit",
            "in_transit",
            "dispatch",
            "received",
            "bag",
            "hub",
            "picked",
            "shipped",
            "arrived",
            "reached",
            "connected",
        )
    ):
        return TrackingStage.IN_TRANSIT
    if any(k in s for k in ("created", "manifest", "softdata", "pickup scheduled", "booked")):
        return TrackingStage.BOOKED
    return TrackingStage.IN_TRANSIT


def normalize_daakly_stage(
    raw_status: str | None,
    *,
    delivered_at: str | None = None,
    fulfillment_status: str | None = None,
) -> str:
    if fulfillment_status == FulfillmentStatus.CANCELED:
        return TrackingStage.CANCELLED
    if delivered_at:
        return TrackingStage.DELIVERED

    s = (raw_status or "").strip().lower()
    if not s:
        if fulfillment_status in {FulfillmentStatus.RETURNED, FulfillmentStatus.REFUNDED_AND_RETURNED}:
            return TrackingStage.RETURN_TO_ORIGIN
        return TrackingStage.BOOKED

    if s in {"cancelled", "canceled"} or "cancel" in s:
        return TrackingStage.CANCELLED
    if s == "delivered" or ("delivered" in s and "undelivered" not in s and "not_delivered" not in s):
        return TrackingStage.DELIVERED
    if any(k in s for k in ("out_for_delivery", "out for delivery", "ofd")):
        return TrackingStage.OUT_FOR_DELIVERY
    if any(k in s for k in ("delivery_attempted", "undelivered", "not_delivered", "attempted", "missent", "ndr")):
        return TrackingStage.DELIVERY_ATTEMPTED
    if any(k in s for k in ("rto", "return", "returned")):
        return TrackingStage.RETURN_TO_ORIGIN
    if any(k in s for k in ("in_transit", "in transit", "picked_up", "dispatched", "transit", "bagged")):
        return TrackingStage.IN_TRANSIT
    if any(k in s for k in ("booked", "label", "created", "pending")):
        return TrackingStage.BOOKED
    return TrackingStage.IN_TRANSIT


def invalidate_daakly_tracking_cache(shipment_id: str | None) -> None:
    if shipment_id:
        cache.delete(f"tracking:daakly:{shipment_id}")


def invalidate_ekart_tracking_cache(tracking_id: str | None) -> None:
    if tracking_id:
        cache.delete(f"tracking:ekart:{tracking_id}")


def _sort_events_newest_first(events: list[NormalizedTrackingEvent]) -> list[NormalizedTrackingEvent]:
    def _sort_key(ev: NormalizedTrackingEvent) -> tuple[int, str]:
        ts = (ev.timestamp or "").strip()
        if not ts:
            return (0, "")
        return (1, ts)

    if any(ev.timestamp for ev in events):
        return sorted(events, key=_sort_key, reverse=True)
    return list(reversed(events))


def _fetch_ekart_tracking_cached(tracking_id: str, *, force_refresh: bool) -> tuple[dict[str, Any] | None, str | None, bool, str | None]:
    cache_key = f"tracking:ekart:{tracking_id}"
    cooldown_key = f"tracking:ekart:cooldown:{tracking_id}"

    if not force_refresh or cache.get(cooldown_key):
        cached = cache.get(cache_key)
        if isinstance(cached, dict):
            return cached.get("payload"), cached.get("fetched_at"), False, None

    config = get_ekart_config()
    if not (config.client_id and config.username and config.password):
        return None, None, False, "Live carrier tracking is not configured."

    try:
        raw = EkartClient(config).track_shipment(tracking_id)
        fetched_at = datetime.now(UTC).isoformat()
        cache.set(cache_key, {"payload": raw, "fetched_at": fetched_at}, timeout=ACTIVE_CACHE_TTL_SECONDS)
        if force_refresh:
            cache.set(cooldown_key, "1", timeout=FORCE_REFRESH_COOLDOWN_SECONDS)
        return raw, fetched_at, True, None
    except EkartError as exc:
        logger.warning("Customer Ekart tracking lookup failed for %s: %s", tracking_id, exc.message)
        cached = cache.get(cache_key)
        if isinstance(cached, dict):
            return cached.get("payload"), cached.get("fetched_at"), False, exc.message
        return None, None, False, exc.message


def _fetch_daakly_tracking_cached(shipment_id: str, *, force_refresh: bool) -> tuple[dict[str, Any] | None, str | None, bool, str | None]:
    cache_key = f"tracking:daakly:{shipment_id}"
    cooldown_key = f"tracking:daakly:cooldown:{shipment_id}"

    if not force_refresh or cache.get(cooldown_key):
        cached = cache.get(cache_key)
        if isinstance(cached, dict):
            return cached.get("payload"), cached.get("fetched_at"), False, None

    config = get_daakly_config()
    if not config.is_configured:
        return None, None, False, "Live carrier tracking is not configured."

    try:
        raw = DaaklyClient(config).get_shipment(shipment_id)
        fetched_at = datetime.now(UTC).isoformat()
        ttl = FINAL_CACHE_TTL_SECONDS if raw.get("delivered_at") else ACTIVE_CACHE_TTL_SECONDS
        cache.set(cache_key, {"payload": raw, "fetched_at": fetched_at}, timeout=ttl)
        if force_refresh:
            cache.set(cooldown_key, "1", timeout=FORCE_REFRESH_COOLDOWN_SECONDS)
        return raw, fetched_at, True, None
    except DaaklyError as exc:
        logger.warning("Customer Daakly tracking lookup failed for %s: %s", shipment_id, exc.message)
        cached = cache.get(cache_key)
        if isinstance(cached, dict):
            return cached.get("payload"), cached.get("fetched_at"), False, exc.message
        return None, None, False, exc.message


def resolve_fulfillment_tracking(
    fulfillment: Any,
    *,
    fulfillment_global_id: str,
    force_refresh: bool = False,
) -> NormalizedShipmentTracking:
    """Resolve live or fallback normalized tracking for a Saleor Fulfillment."""
    pm: dict[str, Any] = getattr(fulfillment, "private_metadata", None) or {}
    pub: dict[str, Any] = getattr(fulfillment, "metadata", None) or {}
    tracking_number = (getattr(fulfillment, "tracking_number", "") or "").strip()
    fulfillment_status = str(getattr(fulfillment, "status", ""))
    fulfillment_order = int(getattr(fulfillment, "fulfillment_order", 1) or 1)
    created_at = getattr(fulfillment, "created_at", None) or datetime.now(UTC)

    ekart_tracking_id = (pm.get("ekart_tracking_id") or "").strip()
    daakly_shipment_id = (pm.get("daakly_shipment_id") or "").strip()
    daakly_consignment = (pm.get("daakly_consignment") or "").strip()

    # 1. Ekart shipment
    if ekart_tracking_id:
        awb = ekart_tracking_id or tracking_number
        tracking_url = (
            pm.get("ekart_tracking_url")
            or pub.get("tracking_url")
            or EKART_TRACKING_URL_TEMPLATE.format(tracking_id=awb)
        )
        service_name = format_ekart_service_label(pm.get("ekart_service") or pub.get("service_name"))
        payment_mode = (pm.get("ekart_payment_mode") or "").strip() or None
        cod_amount = (pm.get("ekart_cod_amount") or "").strip() or None
        fallback_status = (pm.get("ekart_status") or "").strip() or None

        raw, fetched_at, is_live, sync_error = _fetch_ekart_tracking_cached(
            awb, force_refresh=force_refresh
        )

        events: list[NormalizedTrackingEvent] = []
        delivered_val = False
        expected_date: str | None = None
        current_status = fallback_status

        if isinstance(raw, dict):
            entry = raw.get(awb) or next(iter(raw.values()), {})
            if not isinstance(entry, dict):
                entry = {}

            history_list = entry.get("history") or []
            if not history_list and isinstance(entry.get("shipments"), list) and entry["shipments"]:
                first_ship = entry["shipments"][0]
                history_list = first_ship.get("history") or []
                delivered_val = str(first_ship.get("delivered", "")).lower() == "true"
                expected_date = first_ship.get("expected_delivery_date")
                current_status = entry.get("status") or current_status
            else:
                delivered_val = bool(entry.get("delivered", False))
                expected_date = entry.get("expected_delivery_date")
                current_status = (
                    history_list[-1].get("status")
                    if history_list and isinstance(history_list[-1], dict)
                    else (entry.get("status") or current_status)
                )

            for item in history_list:
                if not isinstance(item, dict):
                    continue
                city = (item.get("city") or "").strip()
                hub = (item.get("hub_name") or "").strip()
                loc_parts = [p for p in (hub, city) if p]
                events.append(
                    NormalizedTrackingEvent(
                        timestamp=item.get("event_date_iso8601") or item.get("event_date"),
                        status=item.get("status"),
                        description=item.get("public_description") or item.get("description"),
                        location=", ".join(loc_parts) if loc_parts else None,
                    )
                )

            events = _sort_events_newest_first(events)

        stage = normalize_ekart_stage(
            current_status,
            delivered=delivered_val,
            fulfillment_status=fulfillment_status,
        )
        if stage in FINAL_STAGES and isinstance(raw, dict):
            cache.set(
                f"tracking:ekart:{awb}",
                {"payload": raw, "fetched_at": fetched_at},
                timeout=FINAL_CACHE_TTL_SECONDS,
            )

        return NormalizedShipmentTracking(
            fulfillment_id=fulfillment_global_id,
            fulfillment_order=fulfillment_order,
            fulfillment_status=fulfillment_status,
            created_at=created_at,
            carrier_code="ekart",
            carrier_name="Ekart Logistics",
            service_name=service_name,
            tracking_number=awb,
            tracking_url=tracking_url,
            stage=stage,
            stage_label=STAGE_LABELS[stage],
            raw_status=current_status,
            delivered=stage == TrackingStage.DELIVERED,
            expected_delivery_date=expected_date,
            delivered_at=None,
            payment_mode=payment_mode,
            cod_amount=cod_amount if payment_mode and payment_mode.upper() == "COD" else None,
            last_updated_at=fetched_at,
            is_live=is_live or (raw is not None and sync_error is None),
            sync_error=sync_error,
            events=events,
        )

    # 2. Daakly (India Post) shipment
    if daakly_shipment_id or daakly_consignment:
        consignment = daakly_consignment or tracking_number or daakly_shipment_id
        tracking_url = (
            pm.get("daakly_tracking_url")
            or pub.get("tracking_url")
            or DAAKLY_TRACKING_URL_TEMPLATE.format(consignment=consignment)
        )
        service_name = format_daakly_service_label(pm.get("daakly_service") or pub.get("service_name"))
        fallback_status = (pm.get("daakly_status") or "").strip() or None

        ship: dict[str, Any] | None = None
        fetched_at: str | None = None
        is_live = False
        sync_error: str | None = None

        if daakly_shipment_id:
            ship, fetched_at, is_live, sync_error = _fetch_daakly_tracking_cached(
                daakly_shipment_id, force_refresh=force_refresh
            )

        events = []
        expected_by: str | None = None
        delivered_at: str | None = None
        current_status = fallback_status

        if isinstance(ship, dict):
            consignment = str(ship.get("consignment") or consignment)
            current_status = ship.get("status") or current_status
            expected_by = ship.get("expected_by")
            delivered_at = ship.get("delivered_at")
            for ev in ship.get("events") or []:
                if not isinstance(ev, dict):
                    continue
                events.append(
                    NormalizedTrackingEvent(
                        timestamp=ev.get("at"),
                        status=ev.get("status"),
                        description=ev.get("note") or ev.get("remarks"),
                        location=ev.get("location"),
                        remarks=ev.get("remarks"),
                        non_delivery_reason=ev.get("non_delivery_reason"),
                    )
                )
            events = _sort_events_newest_first(events)

        stage = normalize_daakly_stage(
            current_status,
            delivered_at=delivered_at,
            fulfillment_status=fulfillment_status,
        )

        return NormalizedShipmentTracking(
            fulfillment_id=fulfillment_global_id,
            fulfillment_order=fulfillment_order,
            fulfillment_status=fulfillment_status,
            created_at=created_at,
            carrier_code="daakly",
            carrier_name="India Post",
            service_name=service_name,
            tracking_number=consignment,
            tracking_url=tracking_url,
            stage=stage,
            stage_label=STAGE_LABELS[stage],
            raw_status=current_status,
            delivered=stage == TrackingStage.DELIVERED,
            expected_delivery_date=expected_by,
            delivered_at=delivered_at,
            payment_mode="Prepaid",
            cod_amount=None,
            last_updated_at=fetched_at,
            is_live=is_live or (ship is not None and sync_error is None),
            sync_error=sync_error,
            events=events,
        )

    # 3. Manual / Local Delivery fallback
    is_url = bool(re.match(r"^[-\w]+://", tracking_number)) if tracking_number else False
    stage = TrackingStage.BOOKED if tracking_number else TrackingStage.PROCESSING
    if fulfillment_status == FulfillmentStatus.CANCELED:
        stage = TrackingStage.CANCELLED
    elif fulfillment_status in {FulfillmentStatus.RETURNED, FulfillmentStatus.REFUNDED_AND_RETURNED}:
        stage = TrackingStage.RETURN_TO_ORIGIN

    return NormalizedShipmentTracking(
        fulfillment_id=fulfillment_global_id,
        fulfillment_order=fulfillment_order,
        fulfillment_status=fulfillment_status,
        created_at=created_at,
        carrier_code="manual" if tracking_number else "none",
        carrier_name=pub.get("carrier_name") or ("Courier / Local Delivery" if tracking_number else "EasyToPick Dispatch"),
        service_name=pub.get("service_name"),
        tracking_number=None if is_url else (tracking_number or None),
        tracking_url=tracking_number if is_url else (pub.get("tracking_url") or None),
        stage=stage,
        stage_label=STAGE_LABELS[stage],
        raw_status=fulfillment_status,
        delivered=False,
        expected_delivery_date=None,
        delivered_at=None,
        payment_mode=None,
        cod_amount=None,
        last_updated_at=None,
        is_live=False,
        sync_error=None,
        events=[],
    )
