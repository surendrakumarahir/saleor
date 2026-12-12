"""GraphQL types for unified customer order and shipment tracking."""

import graphene

from ..core.scalars import UUID, DateTime


class TrackingStageEnum(graphene.Enum):
    PROCESSING = "PROCESSING"
    BOOKED = "BOOKED"
    IN_TRANSIT = "IN_TRANSIT"
    OUT_FOR_DELIVERY = "OUT_FOR_DELIVERY"
    DELIVERED = "DELIVERED"
    DELIVERY_ATTEMPTED = "DELIVERY_ATTEMPTED"
    RETURN_TO_ORIGIN = "RETURN_TO_ORIGIN"
    CANCELLED = "CANCELLED"


class TrackingLookupError(graphene.ObjectType):
    field = graphene.String(description="Name of the input field that caused the error.")
    message = graphene.String(required=True, description="Human-readable error message.")
    code = graphene.String(required=True, description="Machine-readable error code.")


class TrackingEventType(graphene.ObjectType):
    timestamp = graphene.String()
    status = graphene.String()
    description = graphene.String()
    location = graphene.String()
    remarks = graphene.String()
    non_delivery_reason = graphene.String()


class TrackingShipmentItemType(graphene.ObjectType):
    order_line_id = graphene.ID(required=True)
    product_name = graphene.String(required=True)
    variant_name = graphene.String()
    product_slug = graphene.String()
    quantity = graphene.Int(required=True)
    thumbnail_url = graphene.String()


class ShipmentTrackingType(graphene.ObjectType):
    fulfillment_id = graphene.ID(required=True)
    fulfillment_order = graphene.Int(required=True)
    fulfillment_status = graphene.String(required=True)
    created_at = DateTime(required=True)
    carrier_code = graphene.String(required=True)
    carrier_name = graphene.String(required=True)
    service_name = graphene.String()
    tracking_number = graphene.String()
    tracking_url = graphene.String()
    stage = TrackingStageEnum(required=True)
    stage_label = graphene.String(required=True)
    raw_status = graphene.String()
    delivered = graphene.Boolean(required=True)
    expected_delivery_date = graphene.String()
    delivered_at = graphene.String()
    payment_mode = graphene.String()
    cod_amount = graphene.String()
    last_updated_at = graphene.String()
    is_live = graphene.Boolean(required=True)
    sync_error = graphene.String()
    events = graphene.List(graphene.NonNull(TrackingEventType), required=True)
    items = graphene.List(graphene.NonNull(TrackingShipmentItemType), required=True)


class CustomerOrderTrackingType(graphene.ObjectType):
    order_id = graphene.ID(required=True)
    order_number = graphene.String(required=True)
    order_token = UUID(required=True)
    created_at = DateTime(required=True)
    order_status = graphene.String(required=True)
    order_status_display = graphene.String(required=True)
    is_paid = graphene.Boolean(required=True)
    payment_status = graphene.String(required=True)
    total_amount = graphene.String(required=True)
    currency = graphene.String(required=True)
    shipping_city = graphene.String()
    shipping_state = graphene.String()
    shipping_postal_code = graphene.String()
    shipping_country = graphene.String()
    recipient_name = graphene.String()
    street_address = graphene.String()
    is_owner_authenticated = graphene.Boolean(required=True)
    can_cancel = graphene.Boolean(required=True)
    unfulfilled_items = graphene.List(
        graphene.NonNull(TrackingShipmentItemType), required=True
    )
    shipments = graphene.List(graphene.NonNull(ShipmentTrackingType), required=True)


class CustomerOrderTrackingPayload(graphene.ObjectType):
    tracking = graphene.Field(CustomerOrderTrackingType)
    errors = graphene.List(graphene.NonNull(TrackingLookupError), required=True)
