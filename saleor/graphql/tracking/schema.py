"""GraphQL queries for unified customer order and shipment tracking."""

from __future__ import annotations

from urllib.parse import urlparse

import graphene

from ...core.utils import build_absolute_uri, get_client_ip
from ...order import FulfillmentStatus, OrderStatus
from ...order.models import Order as OrderModel
from ...permission.enums import OrderPermissions
from ...permission.utils import has_one_of_permissions
from ...product import ProductMediaTypes
from ...shipping.tracking import (
    check_and_increment_lookup_rate_limit,
    clear_lookup_failures,
    mask_person_name,
    normalize_order_number,
    record_lookup_failure,
    resolve_fulfillment_tracking,
    verify_order_contact,
)
from ...thumbnail.models import Thumbnail
from ...thumbnail.utils import get_image_or_proxy_url, get_thumbnail_size
from ..core import ResolveInfo
from ..core.scalars import UUID
from ..utils import get_user_or_app_from_context
from .types import (
    CustomerOrderTrackingPayload,
    CustomerOrderTrackingType,
    ShipmentTrackingType,
    TrackingEventType,
    TrackingLookupError,
    TrackingShipmentItemType,
)

NON_BLOCKING_FULFILLMENT_STATUSES = {
    FulfillmentStatus.CANCELED,
    FulfillmentStatus.REFUNDED,
    FulfillmentStatus.REPLACED,
    FulfillmentStatus.REFUNDED_AND_RETURNED,
    FulfillmentStatus.RETURNED,
}


def _resolve_order_line_thumbnail_url(order_line) -> str | None:
    variant = getattr(order_line, "variant", None)
    if not variant or not getattr(variant, "product", None):
        return None

    media = None
    for m in variant.media.all():
        if m.type == ProductMediaTypes.IMAGE:
            media = m
            break
    if media is None:
        for m in variant.product.media.all():
            if m.type == ProductMediaTypes.IMAGE:
                media = m
                break
    if media is None:
        return None

    size = get_thumbnail_size(256)
    thumbnail = Thumbnail.objects.filter(
        product_media_id=media.id, size=size, format=None
    ).first()
    url = get_image_or_proxy_url(thumbnail, media.id, "ProductMedia", size, None)
    if urlparse(url).netloc:
        return url
    return build_absolute_uri(url)


def _build_shipment_item(order_line, quantity: int) -> TrackingShipmentItemType:
    variant = getattr(order_line, "variant", None)
    product = getattr(variant, "product", None) if variant else None
    variant_name = (getattr(order_line, "variant_name", "") or "").strip()
    if variant_name and variant and variant_name == str(variant.id):
        variant_name = ""

    return TrackingShipmentItemType(
        order_line_id=graphene.Node.to_global_id("OrderLine", order_line.id),
        product_name=order_line.product_name,
        variant_name=variant_name or None,
        product_slug=getattr(product, "slug", None) if product else None,
        quantity=quantity,
        thumbnail_url=_resolve_order_line_thumbnail_url(order_line),
    )


def _can_customer_cancel(order: OrderModel) -> bool:
    if order.status not in {OrderStatus.UNFULFILLED, OrderStatus.UNCONFIRMED}:
        return False
    for f in order.fulfillments.all():
        if f.status not in NON_BLOCKING_FULFILLMENT_STATUSES:
            return False
    return True


class TrackingQueries(graphene.ObjectType):
    customer_order_tracking = graphene.Field(
        CustomerOrderTrackingPayload,
        order_number=graphene.String(
            required=False,
            description="Order number (e.g. '1042' or 'ORD-1042').",
        ),
        contact=graphene.String(
            required=False,
            description="Email address or 10-digit phone number associated with the order (required when unauthenticated).",
        ),
        order_token=UUID(
            required=False,
            description="Order UUID token for direct email/confirmation link tracking.",
        ),
        force_refresh=graphene.Boolean(
            default_value=False,
            description="Bypass short carrier cache (rate-limited to once every 30s per shipment).",
        ),
        description=(
            "Fetch unified live tracking details for an order across Ekart, Daakly (India Post), "
            "and manual fulfillments. Accessible to the order owner or via verified Order # + Email/Phone."
        ),
    )

    def resolve_customer_order_tracking(
        self,
        info: ResolveInfo,
        *,
        order_number: str | None = None,
        contact: str | None = None,
        order_token=None,
        force_refresh: bool = False,
    ) -> CustomerOrderTrackingPayload:
        requester = get_user_or_app_from_context(info.context)
        current_user = getattr(info.context, "user", None)
        is_staff = has_one_of_permissions(requester, [OrderPermissions.MANAGE_ORDERS])

        order: OrderModel | None = None
        parsed_number = normalize_order_number(order_number) if order_number else None

        if order_number and parsed_number is None and not order_token:
            return CustomerOrderTrackingPayload(
                tracking=None,
                errors=[
                    TrackingLookupError(
                        field="orderNumber",
                        message="Please enter a valid order number (e.g. 1042 or ORD-1042).",
                        code="invalid_order_number",
                    )
                ],
            )

        client_ip = get_client_ip(info.context) or "unknown"
        rate_scope = f"{client_ip}:{parsed_number or order_token or 'lookup'}"

        if not is_staff and not check_and_increment_lookup_rate_limit(rate_scope):
            return CustomerOrderTrackingPayload(
                tracking=None,
                errors=[
                    TrackingLookupError(
                        field="orderNumber",
                        message="Too many lookup attempts. Please wait a few minutes and try again.",
                        code="rate_limited",
                    )
                ],
            )

        base_qs = (
            OrderModel.objects.non_draft()
            .select_related("shipping_address", "billing_address", "user")
            .prefetch_related(
                "lines__variant__product__media",
                "lines__variant__media",
                "fulfillments__lines__order_line__variant__product__media",
                "fulfillments__lines__order_line__variant__media",
            )
        )

        if order_token is not None:
            order = base_qs.filter(id=order_token).first()
        elif parsed_number is not None:
            order = base_qs.filter(number=parsed_number).first()
        else:
            return CustomerOrderTrackingPayload(
                tracking=None,
                errors=[
                    TrackingLookupError(
                        field="orderNumber",
                        message="Please provide an order number or tracking token.",
                        code="missing_identifier",
                    )
                ],
            )

        is_owner = bool(
            order is not None
            and current_user
            and getattr(current_user, "is_authenticated", False)
            and order.user_id == current_user.id
        )
        is_owner_or_staff = is_owner or is_staff

        if order is None:
            if not is_staff:
                record_lookup_failure(rate_scope)
            return CustomerOrderTrackingPayload(
                tracking=None,
                errors=[
                    TrackingLookupError(
                        field="orderNumber",
                        message="We couldn't find an order matching those details. Please check your order number and email/phone.",
                        code="order_not_found",
                    )
                ],
            )

        # If lookup is via orderNumber without being the logged-in owner/staff (and without orderToken), require contact verification.
        if not is_owner_or_staff and order_token is None:
            if not contact or not contact.strip():
                return CustomerOrderTrackingPayload(
                    tracking=None,
                    errors=[
                        TrackingLookupError(
                            field="contact",
                            message="Please enter the email address or phone number used for this order.",
                            code="contact_required",
                        )
                    ],
                )
            if not verify_order_contact(order, contact):
                record_lookup_failure(rate_scope)
                return CustomerOrderTrackingPayload(
                    tracking=None,
                    errors=[
                        TrackingLookupError(
                            field="contact",
                            message="We couldn't verify that email or phone number against this order.",
                            code="verification_failed",
                        )
                    ],
                )

        clear_lookup_failures(rate_scope)

        # Build shipments (prefer non-canceled active shipments first, or include canceled if no active ones exist)
        all_fulfillments = sorted(
            order.fulfillments.all(),
            key=lambda f: (f.fulfillment_order or 0, f.created_at),
        )
        active_fulfillments = [
            f for f in all_fulfillments if f.status != FulfillmentStatus.CANCELED
        ]
        target_fulfillments = active_fulfillments or all_fulfillments

        shipments: list[ShipmentTrackingType] = []
        for fulfillment in target_fulfillments:
            f_gid = graphene.Node.to_global_id("Fulfillment", fulfillment.id)
            normalized = resolve_fulfillment_tracking(
                fulfillment,
                fulfillment_global_id=f_gid,
                force_refresh=bool(force_refresh),
            )
            items = [
                _build_shipment_item(fl.order_line, fl.quantity)
                for fl in fulfillment.lines.all()
                if fl.order_line_id is not None
            ]
            shipments.append(
                ShipmentTrackingType(
                    fulfillment_id=normalized.fulfillment_id,
                    fulfillment_order=normalized.fulfillment_order,
                    fulfillment_status=normalized.fulfillment_status,
                    created_at=normalized.created_at,
                    carrier_code=normalized.carrier_code,
                    carrier_name=normalized.carrier_name,
                    service_name=normalized.service_name,
                    tracking_number=normalized.tracking_number,
                    tracking_url=normalized.tracking_url,
                    stage=normalized.stage,
                    stage_label=normalized.stage_label,
                    raw_status=normalized.raw_status,
                    delivered=normalized.delivered,
                    expected_delivery_date=normalized.expected_delivery_date,
                    delivered_at=normalized.delivered_at,
                    payment_mode=normalized.payment_mode,
                    cod_amount=normalized.cod_amount,
                    last_updated_at=normalized.last_updated_at,
                    is_live=normalized.is_live,
                    sync_error=normalized.sync_error,
                    events=[
                        TrackingEventType(
                            timestamp=ev.timestamp,
                            status=ev.status,
                            description=ev.description,
                            location=ev.location,
                            remarks=ev.remarks,
                            non_delivery_reason=ev.non_delivery_reason,
                        )
                        for ev in normalized.events
                    ],
                    items=items,
                )
            )

        unfulfilled_items = [
            _build_shipment_item(line, line.quantity_unfulfilled)
            for line in order.lines.all()
            if line.quantity_unfulfilled > 0
        ]

        addr = order.shipping_address
        recipient_name: str | None = None
        street_address: str | None = None
        if addr:
            if is_owner_or_staff:
                recipient_name = " ".join(
                    p for p in (addr.first_name, addr.last_name) if p
                ).strip() or None
                street_address = ", ".join(
                    p.strip()
                    for p in (addr.street_address_1, addr.street_address_2)
                    if p and p.strip()
                ) or None
            else:
                recipient_name = mask_person_name(addr.first_name, addr.last_name)
                street_address = None

        tracking = CustomerOrderTrackingType(
            order_id=graphene.Node.to_global_id("Order", order.id),
            order_number=str(order.number),
            order_token=order.id,
            created_at=order.created_at,
            order_status=str(order.status),
            order_status_display=order.get_status_display(),
            is_paid=order.is_fully_paid(),
            payment_status=str(order.charge_status),
            total_amount=f"{order.total_gross_amount:.2f}",
            currency=order.currency,
            shipping_city=addr.city if addr else None,
            shipping_state=addr.country_area if addr else None,
            shipping_postal_code=addr.postal_code if addr else None,
            shipping_country=addr.country.name if addr and addr.country else None,
            recipient_name=recipient_name,
            street_address=street_address,
            is_owner_authenticated=is_owner_or_staff,
            can_cancel=_can_customer_cancel(order) if is_owner_or_staff else False,
            unfulfilled_items=unfulfilled_items,
            shipments=shipments,
        )

        return CustomerOrderTrackingPayload(tracking=tracking, errors=[])
