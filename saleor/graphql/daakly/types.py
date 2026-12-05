"""GraphQL types and enums for Daakly shipping integration."""

import graphene

from ...shipping.daakly.config import get_daakly_config


class DaaklyServiceEnum(graphene.Enum):
    SPEED_POST = "speed_post"
    BUSINESS_PARCEL = "business_parcel"


class DaaklyMutationError(graphene.ObjectType):
    field = graphene.String(description="Name of the input field that caused the error.")
    message = graphene.String(required=True, description="Human-readable error message.")
    code = graphene.String(required=True, description="Daakly or validation error code.")


class DaaklyDefaultsType(graphene.ObjectType):
    configured = graphene.Boolean(required=True)
    test_mode = graphene.Boolean(required=True)
    sender_name = graphene.String(required=True)
    sender_pincode = graphene.String(required=True)
    sender_phone_configured = graphene.Boolean(required=True)
    default_weight_grams = graphene.Int(required=True)
    default_length_cm = graphene.Int(required=True)
    default_breadth_cm = graphene.Int(required=True)
    default_height_cm = graphene.Int(required=True)

    @staticmethod
    def from_config():
        cfg = get_daakly_config()
        return DaaklyDefaultsType(
            configured=cfg.is_configured,
            test_mode=cfg.is_test_mode,
            sender_name=cfg.sender_name,
            sender_pincode=cfg.sender_pincode,
            sender_phone_configured=bool(cfg.sender_phone or cfg.sender_address_id),
            default_weight_grams=cfg.default_weight_grams,
            default_length_cm=cfg.default_length_cm,
            default_breadth_cm=cfg.default_breadth_cm,
            default_height_cm=cfg.default_height_cm,
        )


class DaaklyAddressType(graphene.ObjectType):
    id = graphene.String(required=True)
    label = graphene.String(required=True)
    name = graphene.String(required=True)
    line1 = graphene.String(required=True)
    line2 = graphene.String()
    city = graphene.String()
    state = graphene.String()
    pincode = graphene.String(required=True)
    phone = graphene.String()
    is_default = graphene.Boolean()
    default_office_id = graphene.String()
    default_office_name = graphene.String()


class DaaklyPostOfficeType(graphene.ObjectType):
    id = graphene.String(required=True)
    name = graphene.String(required=True)
    pincode = graphene.String(required=True)
    status = graphene.String()
    office_type = graphene.String()
    district = graphene.String()
    state = graphene.String()


class DaaklyWalletType(graphene.ObjectType):
    available = graphene.Boolean(required=True)
    balance_paise = graphene.Int()
    spendable_paise = graphene.Int()
    owed_paise = graphene.Int()
    note = graphene.String()


class DaaklyQuoteType(graphene.ObjectType):
    quote_id = graphene.String()
    service = graphene.String(required=True)
    zone = graphene.String()
    zone_explanation = graphene.String()
    weight_g = graphene.Int()
    volumetric_weight_g = graphene.Int()
    billable_weight_g = graphene.Int()
    carrier_cost_paise = graphene.Int()
    margin_paise = graphene.Int()
    margin_tax_paise = graphene.Int()
    total_paise = graphene.Int(required=True)
    pricing_source = graphene.String()
    is_estimate = graphene.Boolean()
    expires_at = graphene.String()


class DaaklyQuotesPayload(graphene.ObjectType):
    origin_pincode = graphene.String(required=True)
    destination_pincode = graphene.String(required=True)
    serviceable = graphene.Boolean(required=True)
    zone = graphene.String()
    zone_explanation = graphene.String()
    unserviceable_reason = graphene.String()
    unserviceable_explanation = graphene.String()
    carrier_message = graphene.String()
    quotes = graphene.List(graphene.NonNull(DaaklyQuoteType), required=True)
    error = graphene.String()


class DaaklyTrackingEventType(graphene.ObjectType):
    at = graphene.String()
    status = graphene.String()
    location = graphene.String()
    note = graphene.String()
    remarks = graphene.String()
    non_delivery_reason = graphene.String()


class DaaklyTrackingType(graphene.ObjectType):
    shipment_id = graphene.String(required=True)
    consignment = graphene.String()
    status = graphene.String()
    expected_by = graphene.String()
    delivered_at = graphene.String()
    tracking_url = graphene.String(required=True)
    events = graphene.List(graphene.NonNull(DaaklyTrackingEventType), required=True)


class DaaklyCreateShipmentInput(graphene.InputObjectType):
    service = DaaklyServiceEnum(
        required=True,
        description="Daakly India Post service: SPEED_POST or BUSINESS_PARCEL.",
    )
    weight_grams = graphene.Int(
        required=True, description="Actual packed parcel weight in grams (1..35000)."
    )
    length_cm = graphene.Float(
        required=True, description="Parcel length in cm (> 0 and <= 150)."
    )
    breadth_cm = graphene.Float(
        required=True, description="Parcel breadth in cm (> 0 and <= 150)."
    )
    height_cm = graphene.Float(
        required=True, description="Parcel height in cm (> 0 and <= 150)."
    )
    quote_id = graphene.String(
        required=False, description="Optional quote_id from daaklyQuotes (valid 15 min)."
    )
    sender_address_id = graphene.String(
        required=False, description="Optional saved Daakly pickup address ID."
    )
    office_id = graphene.String(
        required=False, description="Optional drop-off post office ID."
    )
    office_name = graphene.String(
        required=False, description="Optional drop-off post office name."
    )
    office_pincode = graphene.String(
        required=False, description="Optional drop-off post office pincode."
    )
    contents = graphene.String(
        required=False, description="Parcel contents description (1..200 chars)."
    )
    fulfillment_id = graphene.ID(
        required=False,
        description="Optional existing fulfillment ID to attach consignment to.",
    )
    confirm_prepaid = graphene.Boolean(
        default_value=False,
        description="Confirm parcel is prepaid even if Saleor order is not marked paid.",
    )
    notify_customer = graphene.Boolean(
        default_value=True,
        description="If true, send Saleor fulfillment notification email to customer.",
    )


class DaaklyLabelPayload(graphene.ObjectType):
    shipment_id = graphene.String(required=True)
    filename = graphene.String(required=True)
    pdf_base64 = graphene.String(required=True)
