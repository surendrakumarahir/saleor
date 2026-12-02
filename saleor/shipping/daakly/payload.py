"""Payload builders and validators for Daakly API v1."""

import re
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from django.core.exceptions import ValidationError

from .config import DaaklyConfig
from .exceptions import DaaklyError

MAX_PARTY_FIELD_LEN = 80
MAX_WEIGHT_GRAMS = 35000
MAX_DIMENSION_CM = 150
PUBLIC_TRACKING_URL_TEMPLATE = "https://www.daakly.com/track?c={consignment}"


def sanitize_phone_str(raw_phone: Any, *, field_name: str = "phone") -> str:
    """Normalize an Indian mobile number into a 10-digit string."""
    digits = re.sub(r"\D", "", str(raw_phone or ""))
    if len(digits) > 10 and digits.startswith("91"):
        digits = digits[2:]
    if len(digits) > 10 and digits.startswith("0"):
        digits = digits.lstrip("0")
    if len(digits) > 10:
        digits = digits[-10:]

    if len(digits) != 10:
        raise ValidationError(
            {
                field_name: ValidationError(
                    f"A valid 10-digit Indian phone number is required for Daakly (got '{raw_phone or ''}').",
                    code="invalid_phone",
                )
            }
        )
    return digits


def sanitize_pincode_str(raw_pin: Any, *, field_name: str = "pincode") -> str:
    """Normalize a 6-digit Indian pincode into a string."""
    digits = re.sub(r"\D", "", str(raw_pin or ""))
    if len(digits) != 6:
        raise ValidationError(
            {
                field_name: ValidationError(
                    f"A valid 6-digit Indian pincode is required for Daakly (got '{raw_pin or ''}').",
                    code="invalid_pincode",
                )
            }
        )
    return digits


def split_address_lines(parts: list[str], *, max_len: int = MAX_PARTY_FIELD_LEN) -> tuple[str, str | None, str | None]:
    """Split arbitrary address lines into (line1, line2, line3), each <= 80 chars."""
    tokens: list[str] = []
    for part in parts:
        clean = " ".join((part or "").split()).strip()
        if clean:
            tokens.append(clean)

    full = ", ".join(tokens)
    if not full:
        return ("Address not provided", None, None)

    chunks: list[str] = []
    remaining = full
    while remaining and len(chunks) < 3:
        if len(remaining) <= max_len:
            chunks.append(remaining)
            remaining = ""
            break
        split_at = remaining.rfind(", ", 0, max_len + 1)
        if split_at <= 0:
            split_at = remaining.rfind(" ", 0, max_len + 1)
        if split_at <= 0:
            split_at = max_len
        chunks.append(remaining[:split_at].rstrip(" ,"))
        remaining = remaining[split_at:].lstrip(" ,")

    line1 = chunks[0][:max_len]
    line2 = chunks[1][:max_len] if len(chunks) > 1 and chunks[1] else None
    line3 = chunks[2][:max_len] if len(chunks) > 2 and chunks[2] else None
    return line1, line2, line3


def rupees_to_paise(amount: Decimal | int | float | str | None) -> int:
    """Convert INR rupees to integer paise cleanly without floating point drift."""
    if amount is None:
        return 0
    dec = Decimal(str(amount))
    if dec <= Decimal("0"):
        return 0
    return int((dec * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def build_receiver_party(order) -> dict[str, Any]:
    addr = order.shipping_address
    if not addr:
        raise ValidationError(
            {"orderId": ValidationError("Order has no shipping address.", code="missing_shipping_address")}
        )

    name = (
        f"{addr.first_name} {addr.last_name}".strip()
        or addr.company_name
        or order.user_email
        or f"Customer #{order.number}"
    )[:MAX_PARTY_FIELD_LEN]

    phone = sanitize_phone_str(
        addr.phone or (order.billing_address.phone if order.billing_address else ""),
        field_name="shippingAddress",
    )
    pincode = sanitize_pincode_str(addr.postal_code, field_name="shippingAddress")
    line1, line2, line3 = split_address_lines(
        [addr.street_address_1 or "", addr.street_address_2 or "", addr.city_area or ""]
    )
    city = ((addr.city or "").strip() or "City")[:MAX_PARTY_FIELD_LEN]
    state = ((addr.country_area or "").strip() or "India")[:MAX_PARTY_FIELD_LEN]

    party: dict[str, Any] = {
        "name": name,
        "line1": line1,
        "city": city,
        "state": state,
        "pincode": pincode,
        "phone": phone,
    }
    if addr.company_name and addr.company_name.strip():
        party["company"] = addr.company_name.strip()[:MAX_PARTY_FIELD_LEN]
    if line2:
        party["line2"] = line2
    if line3:
        party["line3"] = line3
    if order.user_email and "@" in order.user_email:
        party["email"] = order.user_email.strip()[:MAX_PARTY_FIELD_LEN]
    return party


def build_sender_party(config: DaaklyConfig, fallback_warehouse=None) -> dict[str, Any]:
    raw_phone = config.sender_phone
    if not raw_phone and fallback_warehouse and getattr(fallback_warehouse, "address", None):
        raw_phone = str(fallback_warehouse.address.phone or "")

    phone = sanitize_phone_str(raw_phone, field_name="senderPhone")
    pincode = sanitize_pincode_str(config.sender_pincode, field_name="senderPincode")
    line1, line2, line3 = split_address_lines([config.sender_line1, config.sender_line2])

    party: dict[str, Any] = {
        "name": config.sender_name[:MAX_PARTY_FIELD_LEN],
        "line1": line1,
        "city": config.sender_city[:MAX_PARTY_FIELD_LEN],
        "state": config.sender_state[:MAX_PARTY_FIELD_LEN],
        "pincode": pincode,
        "phone": phone,
    }
    if line2:
        party["line2"] = line2
    if line3:
        party["line3"] = line3
    if config.sender_email and "@" in config.sender_email:
        party["email"] = config.sender_email[:MAX_PARTY_FIELD_LEN]
    return party


def build_create_shipment_payload(
    *,
    order,
    config: DaaklyConfig,
    service: str,
    weight_g: int,
    length_cm: float,
    breadth_cm: float,
    height_cm: float,
    quote_id: str | None = None,
    sender_address_id: str | None = None,
    fallback_warehouse=None,
    office_id: str | None = None,
    office_name: str | None = None,
    office_pincode: str | None = None,
    contents: str | None = None,
    lines_to_ship=None,
) -> dict[str, Any]:
    if service not in ("speed_post", "business_parcel"):
        raise ValidationError(
            {"service": ValidationError("Service must be speed_post or business_parcel.", code="invalid_service")}
        )
    if weight_g < 1 or weight_g > MAX_WEIGHT_GRAMS:
        raise ValidationError(
            {"weightGrams": ValidationError(f"Weight must be between 1g and {MAX_WEIGHT_GRAMS}g.", code="invalid_weight")}
        )
    for dim_name, dim_val in (("lengthCm", length_cm), ("breadthCm", breadth_cm), ("heightCm", height_cm)):
        if dim_val <= 0 or dim_val > MAX_DIMENSION_CM:
            raise ValidationError(
                {dim_name: ValidationError(f"Dimension must be > 0 and <= {MAX_DIMENSION_CM} cm.", code="invalid_dimensions")}
            )

    target_lines = list(lines_to_ship) if lines_to_ship is not None else list(order.lines.all())
    if contents and contents.strip():
        resolved_contents = contents.strip()[:200]
    else:
        desc_parts = []
        for line in target_lines:
            name = (line.product_name or config.default_contents).strip()
            qty = getattr(line, "quantity_unfulfilled", 0) or line.quantity
            desc_parts.append(f"{name} (x{qty})")
        resolved_contents = (", ".join(desc_parts) or config.default_contents)[:200]

    declared_paise = rupees_to_paise(order.total_gross_amount)
    receiver = build_receiver_party(order)

    payload: dict[str, Any] = {
        "service": service,
        "receiver": receiver,
        "weight_g": int(weight_g),
        "length_cm": float(length_cm) if not float(length_cm).is_integer() else int(length_cm),
        "breadth_cm": float(breadth_cm) if not float(breadth_cm).is_integer() else int(breadth_cm),
        "height_cm": float(height_cm) if not float(height_cm).is_integer() else int(height_cm),
        "contents": resolved_contents,
        "declared_value_paise": declared_paise,
        "handover_mode": "dropoff",
        "client_reference": f"ORD-{order.number}"[:24],
    }

    if quote_id and quote_id.strip():
        payload["quote_id"] = quote_id.strip()

    chosen_sender_id = (sender_address_id or config.sender_address_id or "").strip()
    if chosen_sender_id:
        payload["sender_address_id"] = chosen_sender_id
    else:
        payload["sender"] = build_sender_party(config, fallback_warehouse=fallback_warehouse)

    if office_id and office_id.strip():
        payload["office_id"] = office_id.strip()
    if office_name and office_name.strip():
        payload["office_name"] = office_name.strip()
    if office_pincode and office_pincode.strip():
        payload["office_pincode"] = sanitize_pincode_str(office_pincode, field_name="officePincode")

    return payload


def validate_daakly_config_or_raise(config: DaaklyConfig) -> None:
    try:
        config.validate_credentials()
    except DaaklyError as exc:
        raise ValidationError({"daakly": ValidationError(exc.message, code=exc.code)}) from exc
