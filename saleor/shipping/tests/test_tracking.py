"""Tests for unified customer order and shipment tracking (Ekart, Daakly, manual)."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.cache import cache

from saleor.order import FulfillmentStatus
from saleor.shipping.daakly.exceptions import DaaklyAPIError
from saleor.shipping.ekart.exceptions import EkartAPIError
from saleor.shipping.tracking import (
    TrackingStage,
    mask_person_name,
    normalize_daakly_stage,
    normalize_ekart_stage,
    normalize_order_number,
    resolve_fulfillment_tracking,
    verify_order_contact,
)


def test_normalize_order_number():
    assert normalize_order_number("1042") == 1042
    assert normalize_order_number("#1042") == 1042
    assert normalize_order_number("ORD-1042") == 1042
    assert normalize_order_number("ord 1042") == 1042
    assert normalize_order_number("abc") is None
    assert normalize_order_number("") is None
    assert normalize_order_number("0") is None


def test_verify_order_contact():
    order = SimpleNamespace(
        user_email="Student@Example.com",
        user=SimpleNamespace(email="account@example.com"),
        shipping_address=SimpleNamespace(phone="+91 98765 43210"),
        billing_address=SimpleNamespace(phone="09123456789"),
    )
    assert verify_order_contact(order, "student@example.com") is True
    assert verify_order_contact(order, "ACCOUNT@EXAMPLE.COM") is True
    assert verify_order_contact(order, "other@example.com") is False
    assert verify_order_contact(order, "9876543210") is True
    assert verify_order_contact(order, "+91-98765-43210") is True
    assert verify_order_contact(order, "9123456789") is True
    assert verify_order_contact(order, "9999999999") is False
    assert verify_order_contact(order, "123") is False


def test_mask_person_name():
    assert mask_person_name("Aarav", "Sharma") == "A**** S****"
    assert mask_person_name("Om", "K") == "O* K"
    assert mask_person_name("", "") is None


def test_stage_normalization():
    assert normalize_ekart_stage("Order Created") == TrackingStage.BOOKED
    assert normalize_ekart_stage("In Transit to Kota Hub") == TrackingStage.IN_TRANSIT
    assert normalize_ekart_stage("Out For Delivery") == TrackingStage.OUT_FOR_DELIVERY
    assert normalize_ekart_stage("Delivered", delivered=True) == TrackingStage.DELIVERED
    assert normalize_ekart_stage("Undelivered - Customer Unavailable") == TrackingStage.DELIVERY_ATTEMPTED
    assert normalize_ekart_stage("RTO Initiated") == TrackingStage.RETURN_TO_ORIGIN
    assert normalize_ekart_stage("Cancelled", fulfillment_status=FulfillmentStatus.CANCELED) == TrackingStage.CANCELLED

    assert normalize_daakly_stage("booked") == TrackingStage.BOOKED
    assert normalize_daakly_stage("in_transit") == TrackingStage.IN_TRANSIT
    assert normalize_daakly_stage("out_for_delivery") == TrackingStage.OUT_FOR_DELIVERY
    assert normalize_daakly_stage("delivered", delivered_at="2026-12-10T10:00:00Z") == TrackingStage.DELIVERED
    assert normalize_daakly_stage("delivery_attempted") == TrackingStage.DELIVERY_ATTEMPTED
    assert normalize_daakly_stage("rto_in_transit") == TrackingStage.RETURN_TO_ORIGIN
    assert normalize_daakly_stage("cancelled") == TrackingStage.CANCELLED


def test_resolve_ekart_tracking_live_and_cached():
    cache.clear()
    fulfillment = SimpleNamespace(
        id=1,
        fulfillment_order=1,
        status=FulfillmentStatus.FULFILLED,
        tracking_number="EKPC123456",
        created_at=datetime(2026, 12, 10, 8, 0, tzinfo=UTC),
        private_metadata={
            "ekart_tracking_id": "EKPC123456",
            "ekart_service": "EXPRESS",
            "ekart_payment_mode": "COD",
            "ekart_cod_amount": "499.00",
            "ekart_status": "CREATED",
        },
        metadata={},
    )

    mock_ekart_payload = {
        "EKPC123456": {
            "delivered": False,
            "expected_delivery_date": "2026-12-13",
            "history": [
                {
                    "status": "Order Created",
                    "public_description": "Shipment details received",
                    "city": "Kota",
                    "hub_name": "Kota Hub",
                    "event_date_iso8601": "2026-12-10T09:00:00+05:30",
                },
                {
                    "status": "Out For Delivery",
                    "public_description": "Rider assigned",
                    "city": "Kota",
                    "hub_name": "Rangbari Hub",
                    "event_date_iso8601": "2026-12-12T08:30:00+05:30",
                },
            ],
        }
    }

    fake_cfg = SimpleNamespace(client_id="c1", username="u1", password="p1")
    with (
        patch("saleor.shipping.tracking.get_ekart_config", return_value=fake_cfg),
        patch("saleor.shipping.tracking.EkartClient") as mock_client_cls,
    ):
        mock_client = MagicMock()
        mock_client.track_shipment.return_value = mock_ekart_payload
        mock_client_cls.return_value = mock_client

        result = resolve_fulfillment_tracking(
            fulfillment, fulfillment_global_id="RnVsZmlsbG1lbnQ6MQ=="
        )
        assert result.carrier_code == "ekart"
        assert result.carrier_name == "Ekart Logistics"
        assert result.service_name == "Express"
        assert result.stage == TrackingStage.OUT_FOR_DELIVERY
        assert result.payment_mode == "COD"
        assert result.cod_amount == "499.00"
        assert result.expected_delivery_date == "2026-12-13"
        assert result.is_live is True
        assert len(result.events) == 2
        assert result.events[0].status == "Out For Delivery"

        # Second call hits cache without calling EkartClient again
        result_cached = resolve_fulfillment_tracking(
            fulfillment, fulfillment_global_id="RnVsZmlsbG1lbnQ6MQ=="
        )
        assert result_cached.stage == TrackingStage.OUT_FOR_DELIVERY
        assert mock_client.track_shipment.call_count == 1


def test_resolve_daakly_tracking_and_fallback_on_error():
    cache.clear()
    fulfillment = SimpleNamespace(
        id=2,
        fulfillment_order=1,
        status=FulfillmentStatus.FULFILLED,
        tracking_number="EE123456789IN",
        created_at=datetime(2026, 12, 9, 10, 0, tzinfo=UTC),
        private_metadata={
            "daakly_shipment_id": "ship-uuid-1",
            "daakly_consignment": "EE123456789IN",
            "daakly_service": "speed_post",
            "daakly_status": "in_transit",
        },
        metadata={},
    )

    fake_cfg = SimpleNamespace(is_configured=True)
    mock_ship = {
        "id": "ship-uuid-1",
        "consignment": "EE123456789IN",
        "status": "delivery_attempted",
        "expected_by": "2026-12-12",
        "events": [
            {
                "at": "2026-12-10T11:00:00Z",
                "status": "in_transit",
                "location": "Jaipur NSH",
                "note": "Bagged and dispatched",
            },
            {
                "at": "2026-12-12T13:15:00Z",
                "status": "delivery_attempted",
                "location": "Kota RMS",
                "note": "Delivery attempted",
                "non_delivery_reason": "Door locked",
            },
        ],
    }

    with (
        patch("saleor.shipping.tracking.get_daakly_config", return_value=fake_cfg),
        patch("saleor.shipping.tracking.DaaklyClient") as mock_client_cls,
    ):
        mock_client = MagicMock()
        mock_client.get_shipment.return_value = mock_ship
        mock_client_cls.return_value = mock_client

        result = resolve_fulfillment_tracking(
            fulfillment, fulfillment_global_id="RnVsZmlsbG1lbnQ6Mg=="
        )
        assert result.carrier_code == "daakly"
        assert result.carrier_name == "India Post"
        assert result.service_name == "Speed Post"
        assert result.tracking_number == "EE123456789IN"
        assert result.stage == TrackingStage.DELIVERY_ATTEMPTED
        assert result.events[0].non_delivery_reason == "Door locked"

    # Now test graceful fallback when API errors and cache is empty
    cache.clear()
    with (
        patch("saleor.shipping.tracking.get_daakly_config", return_value=fake_cfg),
        patch("saleor.shipping.tracking.DaaklyClient") as mock_client_cls,
    ):
        mock_client = MagicMock()
        mock_client.get_shipment.side_effect = DaaklyAPIError("Timeout")
        mock_client_cls.return_value = mock_client

        fallback = resolve_fulfillment_tracking(
            fulfillment, fulfillment_global_id="RnVsZmlsbG1lbnQ6Mg=="
        )
        assert fallback.carrier_code == "daakly"
        assert fallback.tracking_number == "EE123456789IN"
        assert fallback.stage == TrackingStage.IN_TRANSIT
        assert fallback.is_live is False
        assert fallback.sync_error == "Timeout"


def test_resolve_ekart_fallback_on_error():
    cache.clear()
    fulfillment = SimpleNamespace(
        id=3,
        fulfillment_order=1,
        status=FulfillmentStatus.FULFILLED,
        tracking_number="EKPC999",
        created_at=datetime(2026, 12, 10, 8, 0, tzinfo=UTC),
        private_metadata={"ekart_tracking_id": "EKPC999", "ekart_status": "CREATED"},
        metadata={},
    )
    fake_cfg = SimpleNamespace(client_id="c1", username="u1", password="p1")
    with (
        patch("saleor.shipping.tracking.get_ekart_config", return_value=fake_cfg),
        patch("saleor.shipping.tracking.EkartClient") as mock_client_cls,
    ):
        mock_client = MagicMock()
        mock_client.track_shipment.side_effect = EkartAPIError("Upstream down")
        mock_client_cls.return_value = mock_client

        fallback = resolve_fulfillment_tracking(
            fulfillment, fulfillment_global_id="RnVsZmlsbG1lbnQ6Mw=="
        )
        assert fallback.stage == TrackingStage.BOOKED
        assert fallback.is_live is False
        assert fallback.sync_error == "Upstream down"


def test_graphql_schema_contains_customer_order_tracking():
    from saleor.graphql.api import schema

    query_fields = schema.get_query_type().fields
    assert "customerOrderTracking" in query_fields
