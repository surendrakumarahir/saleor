"""Webhook endpoint for Daakly shipment and tracking updates."""

import hashlib
import hmac
import json
import logging
import time

from django.core.cache import cache
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt

from ...order import events as order_events
from ...order.models import Fulfillment
from ..tracking import invalidate_daakly_tracking_cache, normalize_daakly_stage
from .client import DaaklyClient
from .config import get_daakly_config
from .exceptions import DaaklyError

logger = logging.getLogger(__name__)

WEBHOOK_DEDUP_TTL_SECONDS = 86400


def verify_daakly_signature(
    secret: str, header: str, raw_body: bytes, tolerance: int = 300
) -> bool:
    """Verify `Daakly-Signature: t=<unix>,v1=<hex>` using raw request bytes."""
    if not secret or not header:
        return False
    parts = [p.strip().split("=", 1) for p in header.split(",") if "=" in p]
    stamps = [v.strip() for k, v in parts if k.strip() == "t"]
    signatures = [v.strip() for k, v in parts if k.strip() == "v1"]
    if not stamps or not signatures or not stamps[0].isdigit():
        return False
    timestamp = int(stamps[0])
    if abs(time.time() - timestamp) > tolerance:
        return False
    expected = hmac.new(
        secret.encode("utf-8"),
        f"{timestamp}.".encode("utf-8") + raw_body,
        hashlib.sha256,
    ).hexdigest()
    return any(hmac.compare_digest(expected, sig) for sig in signatures)


@csrf_exempt
def daakly_webhook_view(request):
    """POST /api/daakly/webhook/ receiver for Daakly shipment events."""
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed"}, status=405)

    config = get_daakly_config()
    raw_body = request.body

    if not config.webhook_secret:
        logger.warning("Daakly webhook received but DAAKLY_WEBHOOK_SECRET is not set")
        return JsonResponse({"error": "Webhook secret not configured"}, status=500)

    sig_header = request.headers.get("Daakly-Signature", "")
    if not verify_daakly_signature(config.webhook_secret, sig_header, raw_body):
        return JsonResponse({"error": "Invalid signature"}, status=401)

    try:
        payload = json.loads(raw_body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({"error": "Invalid JSON payload"}, status=400)

    event_id = str(payload.get("id") or request.headers.get("Daakly-Event-Id") or "").strip()
    event_type = str(payload.get("type") or request.headers.get("Daakly-Event-Type") or "").strip()

    if event_id:
        dedup_key = f"daakly:webhook:event:{event_id}"
        if cache.get(dedup_key):
            return JsonResponse({"status": "duplicate", "event_id": event_id}, status=200)
        cache.set(dedup_key, "1", timeout=WEBHOOK_DEDUP_TTL_SECONDS)

    if event_type == "webhook.test":
        return JsonResponse({"status": "ok", "event_type": event_type}, status=200)

    obj = ((payload.get("data") or {}).get("object")) or {}
    shipment_id = str(obj.get("id") or "").strip()
    consignment = str(obj.get("consignment") or "").strip()

    if not shipment_id:
        return JsonResponse({"status": "ignored"}, status=200)

    fulfillment = (
        Fulfillment.objects.select_related("order")
        .filter(private_metadata__daakly_shipment_id=shipment_id)
        .first()
    )
    if not fulfillment and consignment:
        fulfillment = (
            Fulfillment.objects.select_related("order")
            .filter(tracking_number=consignment)
            .first()
        )

    if not fulfillment:
        return JsonResponse({"status": "unmatched", "shipment_id": shipment_id}, status=200)

    latest_shipment = obj
    if config.is_configured:
        try:
            latest_shipment = DaaklyClient(config).get_shipment(shipment_id)
        except DaaklyError as exc:
            logger.warning("Daakly webhook failed to refresh shipment %s: %s", shipment_id, exc.message)

    new_status = str(latest_shipment.get("status") or obj.get("status") or "")
    updates = {"daakly_status": new_status}
    if latest_shipment.get("tariff_correction_paise") is not None:
        updates["daakly_tariff_correction_paise"] = str(
            latest_shipment["tariff_correction_paise"]
        )
    if latest_shipment.get("refunded_at"):
        updates["daakly_refunded_at"] = str(latest_shipment["refunded_at"])

    fulfillment.store_value_in_private_metadata(updates)
    normalized_stage = normalize_daakly_stage(
        new_status,
        delivered_at=latest_shipment.get("delivered_at"),
        fulfillment_status=fulfillment.status,
    )
    fulfillment.store_value_in_metadata({"tracking_stage": normalized_stage})
    fulfillment.save(update_fields=["private_metadata", "metadata"])
    invalidate_daakly_tracking_cache(shipment_id)

    order_events.external_notification_event(
        order=fulfillment.order,
        user=None,
        app=None,
        message=f"Daakly update ({event_type}): AWB {consignment or shipment_id} is now '{new_status}'",
        parameters={
            "provider": "daakly",
            "event_id": event_id,
            "event_type": event_type,
            "shipment_id": shipment_id,
            "consignment": consignment,
            "status": new_status,
        },
    )

    return JsonResponse({"status": "processed", "shipment_id": shipment_id}, status=200)
