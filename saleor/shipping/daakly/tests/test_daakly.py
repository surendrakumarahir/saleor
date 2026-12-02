import hashlib
import hmac
import time
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.exceptions import ValidationError

from saleor.shipping.daakly.client import DaaklyClient
from saleor.shipping.daakly.config import DaaklyConfig, get_daakly_config
from saleor.shipping.daakly.exceptions import DaaklyAPIError, DaaklyConfigError
from saleor.shipping.daakly.payload import (
    build_create_shipment_payload,
    rupees_to_paise,
    sanitize_phone_str,
    sanitize_pincode_str,
    split_address_lines,
)
from saleor.shipping.daakly.webhook_views import verify_daakly_signature


def _sample_config(**overrides) -> DaaklyConfig:
    defaults = dict(
        base_url="https://api.daakly.com/api/v1",
        api_key="dk_test_1234567890",
        webhook_secret="whsec_test_secret",
        sender_name="EasyToPick",
        sender_line1="24A krishan nagar rangbari",
        sender_line2="",
        sender_city="Kota",
        sender_state="Rajasthan",
        sender_pincode="324005",
        sender_phone="9876543210",
        sender_email="easytopickin@gmail.com",
        sender_address_id="",
        default_contents="Books",
        default_weight_grams=500,
        default_length_cm=24,
        default_breadth_cm=18,
        default_height_cm=5,
        timeout_seconds=10,
    )
    defaults.update(overrides)
    return DaaklyConfig(**defaults)


class _DummyQuerySet(list):
    def all(self):
        return self


def _sample_order(*, total_gross="499.50"):
    addr = SimpleNamespace(
        first_name="Aarav",
        last_name="Sharma",
        company_name="",
        street_address_1="Flat 402, Tower B, Prestige Lakeside Habitat, Varthur Main Road, Whitefield",
        street_address_2="Opposite Forum Value Mall, Near Hope Farm Junction",
        city_area="Whitefield",
        city="Bengaluru",
        country_area="Karnataka",
        postal_code="560066",
        phone="+91 9123456780",
    )
    line = SimpleNamespace(
        product_name="Atomic Habits",
        quantity=1,
        quantity_unfulfilled=1,
    )
    return SimpleNamespace(
        number=2045,
        user_email="aarav@example.com",
        created_at=datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc),
        shipping_address=addr,
        billing_address=addr,
        total_gross_amount=Decimal(total_gross),
        lines=_DummyQuerySet([line]),
    )


def test_split_address_lines_respects_80_char_limit():
    line1, line2, line3 = split_address_lines(
        [
            "Flat 402, Tower B, Prestige Lakeside Habitat, Varthur Main Road, Whitefield",
            "Opposite Forum Value Mall, Near Hope Farm Junction, East Bengaluru",
        ]
    )
    assert 1 <= len(line1) <= 80
    assert line2 is not None and len(line2) <= 80
    assert line3 is None or len(line3) <= 80


def test_rupees_to_paise_and_sanitizers():
    assert rupees_to_paise(Decimal("75.40")) == 7540
    assert rupees_to_paise("499.50") == 49950
    assert sanitize_phone_str("+91 9876543210") == "9876543210"
    assert sanitize_pincode_str("324 005") == "324005"

    with pytest.raises(ValidationError):
        sanitize_phone_str("1234")
    with pytest.raises(ValidationError):
        sanitize_pincode_str("3240")


def test_build_daakly_shipment_payload():
    cfg = _sample_config()
    order = _sample_order()
    payload = build_create_shipment_payload(
        order=order,
        config=cfg,
        service="speed_post",
        weight_g=500,
        length_cm=24,
        breadth_cm=18,
        height_cm=5,
        quote_id="q_123",
        office_pincode="324005",
    )
    assert payload["service"] == "speed_post"
    assert payload["quote_id"] == "q_123"
    assert payload["weight_g"] == 500
    assert payload["declared_value_paise"] == 49950
    assert payload["sender"]["pincode"] == "324005"
    assert payload["sender"]["phone"] == "9876543210"
    assert payload["receiver"]["pincode"] == "560066"
    assert payload["receiver"]["phone"] == "9123456780"
    assert payload["client_reference"] == "ORD-2045"
    assert "cod_value_paise" not in payload


def test_build_payload_limits():
    cfg = _sample_config()
    order = _sample_order()
    with pytest.raises(ValidationError):
        build_create_shipment_payload(
            order=order,
            config=cfg,
            service="speed_post",
            weight_g=40000,
            length_cm=20,
            breadth_cm=15,
            height_cm=5,
        )
    with pytest.raises(ValidationError):
        build_create_shipment_payload(
            order=order,
            config=cfg,
            service="business_parcel",
            weight_g=500,
            length_cm=200,
            breadth_cm=15,
            height_cm=5,
        )


def test_config_validation_and_mode(monkeypatch):
    monkeypatch.setenv("DAAKLY_API_KEY", "dk_test_abc")
    cfg = get_daakly_config()
    assert cfg.is_configured is True
    assert cfg.is_test_mode is True

    monkeypatch.delenv("DAAKLY_API_KEY", raising=False)
    cfg2 = get_daakly_config()
    with pytest.raises(DaaklyConfigError):
        cfg2.validate_credentials()


def test_client_sends_headers_and_does_not_retry_service_paused():
    cfg = _sample_config()
    client = DaaklyClient(cfg)

    created_resp = MagicMock(status_code=201, headers={"X-Request-ID": "req_1"})
    created_resp.json.return_value = {
        "id": "ship_uuid_1",
        "consignment": "ZZ123456789IN",
        "status": "booked",
        "postage_paise": 7540,
    }

    paused_resp = MagicMock(status_code=503, headers={"X-Request-ID": "req_2"})
    paused_resp.json.return_value = {
        "error": {
            "code": "service_paused",
            "message": "Speed Post booking is paused.",
            "details": {"scope": "service", "service": "speed_post"},
            "request_id": "req_2",
        }
    }

    with patch(
        "saleor.shipping.daakly.client.requests.request",
        side_effect=[created_resp, paused_resp],
    ) as mock_req:
        res = client.create_shipment({"service": "speed_post"}, idempotency_key="idem-1")
        assert res["consignment"] == "ZZ123456789IN"
        assert mock_req.call_args_list[0].kwargs["headers"]["X-API-Key"] == "dk_test_1234567890"
        assert mock_req.call_args_list[0].kwargs["headers"]["Idempotency-Key"] == "idem-1"

        with pytest.raises(DaaklyAPIError) as exc_info:
            client.create_shipment({"service": "speed_post"}, idempotency_key="idem-2")
        assert exc_info.value.code == "service_paused"
        assert mock_req.call_count == 2  # no retry on service_paused


def test_client_download_label_from_file_link():
    cfg = _sample_config()
    client = DaaklyClient(cfg)

    link_resp = MagicMock(status_code=200, headers={})
    link_resp.json.return_value = {
        "url": "https://cdn.daakly.com/temp-label.pdf",
        "expires_in": 300,
        "filename": "label-ZZ123.pdf",
    }
    pdf_resp = MagicMock(status_code=200, content=b"%PDF-1.4 label")

    with (
        patch("saleor.shipping.daakly.client.requests.request", return_value=link_resp),
        patch("saleor.shipping.daakly.client.requests.get", return_value=pdf_resp),
    ):
        pdf_bytes, filename = client.download_label_pdf("ship_uuid_1")
        assert pdf_bytes.startswith(b"%PDF")
        assert filename == "label-ZZ123.pdf"


def test_verify_daakly_signature():
    secret = "whsec_my_secret_123"
    raw = b'{"id":"evt_1","type":"shipment.status_updated"}'
    ts = int(time.time())
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
    header = f"t={ts},v1={sig}"

    assert verify_daakly_signature(secret, header, raw) is True
    assert verify_daakly_signature(secret, f"t={ts - 1000},v1={sig}", raw) is False
    assert verify_daakly_signature(secret, f"t={ts},v1=deadbeef", raw) is False


def test_daakly_graphql_schema_and_error_handling():
    from saleor.graphql.api import schema
    from saleor.graphql.daakly.schema import (
        DaaklyCancelShipment,
        DaaklyCreateShipment,
        DaaklyDownloadLabel,
    )

    query_fields = schema.get_query_type().fields
    mutation_fields = schema.get_mutation_type().fields

    for name in (
        "daaklyDefaults",
        "daaklyPickupAddresses",
        "daaklyPostOffices",
        "daaklyWallet",
        "daaklyQuotes",
        "daaklyTracking",
    ):
        assert name in query_fields

    for name in (
        "daaklyCreateShipment",
        "daaklyDownloadLabel",
        "daaklyCancelShipment",
    ):
        assert name in mutation_fields

    err = ValidationError({"daakly": ValidationError("Insufficient balance", code="insufficient_balance")})
    for mutation_cls in (DaaklyCreateShipment, DaaklyDownloadLabel, DaaklyCancelShipment):
        resp = mutation_cls.handle_errors(err)
        assert len(resp.errors) == 1
        assert resp.errors[0].code == "insufficient_balance"


def test_shipping_provider_settings_and_schema():
    from saleor.graphql.api import schema
    from saleor.shipping.provider_settings import (
        DAAKLY_ENABLED_META_KEY,
        EKART_ENABLED_META_KEY,
        get_shipping_provider_settings,
        update_shipping_provider_settings,
    )

    assert "shippingProviderSettings" in schema.get_query_type().fields
    assert "shippingProviderSettingsUpdate" in schema.get_mutation_type().fields

    fake_site_settings = MagicMock()
    fake_site_settings.private_metadata = {}

    def _store(updates):
        fake_site_settings.private_metadata.update(updates)

    fake_site_settings.store_value_in_private_metadata.side_effect = _store

    # Defaults to enabled when unset
    assert get_shipping_provider_settings(fake_site_settings) == {
        "ekart_enabled": True,
        "daakly_enabled": True,
    }

    updated = update_shipping_provider_settings(
        ekart_enabled=False,
        site_settings=fake_site_settings,
    )
    assert updated == {"ekart_enabled": False, "daakly_enabled": True}
    assert fake_site_settings.private_metadata[EKART_ENABLED_META_KEY] == "false"

    updated2 = update_shipping_provider_settings(
        ekart_enabled=True,
        daakly_enabled=False,
        site_settings=fake_site_settings,
    )
    assert updated2 == {"ekart_enabled": True, "daakly_enabled": False}
    assert fake_site_settings.private_metadata[DAAKLY_ENABLED_META_KEY] == "false"

