"""GraphQL queries and mutations for Daakly (India Post) shipment workflow."""

import base64
import uuid
from collections import defaultdict
from typing import cast
from uuid import UUID

import graphene
from django.core.exceptions import ValidationError

from ...account.models import User
from ...core.tracing import traced_atomic_transaction
from ...order import FulfillmentStatus, OrderStatus, events as order_events
from ...order.actions import (
    OrderFulfillmentLineInfo,
    cancel_fulfillment as cancel_saleor_fulfillment,
    create_fulfillments,
    fulfillment_tracking_updated,
)
from ...order.models import Order as OrderModel
from ...order.notifications import send_fulfillment_update
from ...permission.enums import OrderPermissions
from ...shipping.daakly import DaaklyClient, DaaklyError, get_daakly_config
from ...shipping.daakly.payload import (
    MAX_DIMENSION_CM,
    MAX_WEIGHT_GRAMS,
    PUBLIC_TRACKING_URL_TEMPLATE,
    build_create_shipment_payload,
    sanitize_pincode_str,
    validate_daakly_config_or_raise,
)
from ...shipping.provider_settings import get_shipping_provider_settings
from ...warehouse.models import Stock, Warehouse
from ..app.dataloaders import get_app_promise
from ..core import ResolveInfo
from ..core.context import SyncWebhookControlContext
from ..core.doc_category import DOC_CATEGORY_ORDERS
from ..core.mutations import BaseMutation
from ..core.utils import from_global_id_or_error
from ..decorators import permission_required
from ..order.types import Fulfillment, Order
from ..plugins.dataloaders import get_plugin_manager_promise
from ..site.dataloaders import get_site_promise
from .types import (
    DaaklyAddressType,
    DaaklyCreateShipmentInput,
    DaaklyDefaultsType,
    DaaklyLabelPayload,
    DaaklyMutationError,
    DaaklyPostOfficeType,
    DaaklyQuotesPayload,
    DaaklyQuoteType,
    DaaklyServiceEnum,
    DaaklyTrackingEventType,
    DaaklyTrackingType,
    DaaklyWalletType,
)


def _resolve_warehouse_for_order_line(order, order_line) -> Warehouse | None:
    allocation = (
        order_line.allocations.filter(quantity_allocated__gt=0)
        .select_related("stock__warehouse")
        .first()
    )
    if allocation and allocation.stock_id:
        return allocation.stock.warehouse

    if order_line.variant_id:
        stock = (
            Stock.objects.filter(
                product_variant_id=order_line.variant_id,
                warehouse__channels=order.channel_id,
            )
            .select_related("warehouse")
            .order_by("-quantity")
            .first()
        )
        if stock:
            return stock.warehouse

    return Warehouse.objects.for_channel(order.channel_id).first() or Warehouse.objects.first()


def _save_daakly_metadata(
    fulfillment,
    *,
    shipment: dict,
    config_test_mode: bool,
) -> None:
    shipment_id = str(shipment.get("id") or "")
    consignment = str(shipment.get("consignment") or "")
    tracking_url = PUBLIC_TRACKING_URL_TEMPLATE.format(consignment=consignment or shipment_id)
    service_raw = str(shipment.get("service") or "")
    service_label = (
        "Speed Post"
        if service_raw == "speed_post"
        else ("Business Parcel" if service_raw == "business_parcel" else service_raw)
    )
    fulfillment.store_value_in_private_metadata(
        {
            "daakly_shipment_id": shipment_id,
            "daakly_reference": str(shipment.get("reference") or ""),
            "daakly_consignment": consignment,
            "daakly_service": service_raw,
            "daakly_status": str(shipment.get("status") or "booked"),
            "daakly_postage_paise": str(shipment.get("postage_paise") or 0),
            "daakly_billable_weight_g": str(shipment.get("billable_weight_g") or ""),
            "daakly_zone": str(shipment.get("zone") or ""),
            "daakly_tracking_url": tracking_url,
            "daakly_test_mode": "true" if config_test_mode else "false",
            "daakly_label_downloaded": "false",
        }
    )
    fulfillment.store_value_in_metadata(
        {
            "carrier_code": "daakly",
            "carrier_name": "India Post",
            "service_name": service_label or "India Post",
            "tracking_url": tracking_url,
            "tracking_stage": "BOOKED",
        }
    )
    fulfillment.save(update_fields=["private_metadata", "metadata"])


class DaaklyQueries(graphene.ObjectType):
    daakly_defaults = graphene.Field(
        DaaklyDefaultsType,
        description="Get Daakly configuration status, sandbox mode flag, and default dimensions.",
    )
    daakly_pickup_addresses = graphene.List(
        graphene.NonNull(DaaklyAddressType),
        description="List saved pickup addresses in Daakly.",
    )
    daakly_post_offices = graphene.List(
        graphene.NonNull(DaaklyPostOfficeType),
        pincode=graphene.String(required=True),
        description="List bookable India Post offices for an origin pincode.",
    )
    daakly_wallet = graphene.Field(
        DaaklyWalletType,
        description="Fetch prepaid Daakly wallet balance (live keys only).",
    )
    daakly_quotes = graphene.Field(
        DaaklyQuotesPayload,
        order_id=graphene.ID(required=True),
        weight_grams=graphene.Int(required=True),
        length_cm=graphene.Float(required=True),
        breadth_cm=graphene.Float(required=True),
        height_cm=graphene.Float(required=True),
        origin_pincode=graphene.String(required=False),
        service=DaaklyServiceEnum(required=False),
        description="Get Daakly India Post quotes (speed_post and business_parcel) before booking.",
    )
    daakly_tracking = graphene.Field(
        DaaklyTrackingType,
        shipment_id=graphene.String(required=True),
        description="Fetch current Daakly shipment details and India Post scan events.",
    )

    @permission_required(OrderPermissions.MANAGE_ORDERS)
    def resolve_daakly_defaults(self, _info: ResolveInfo):
        return DaaklyDefaultsType.from_config()

    @permission_required(OrderPermissions.MANAGE_ORDERS)
    def resolve_daakly_pickup_addresses(self, _info: ResolveInfo):
        config = get_daakly_config()
        if not config.is_configured:
            return []
        try:
            items = DaaklyClient(config).get_addresses(kind="pickup")
        except DaaklyError:
            return []
        return [
            DaaklyAddressType(
                id=str(item.get("id") or ""),
                label=str(item.get("label") or item.get("name") or ""),
                name=str(item.get("name") or ""),
                line1=str(item.get("line1") or ""),
                line2=item.get("line2"),
                city=item.get("city"),
                state=item.get("state"),
                pincode=str(item.get("pincode") or ""),
                phone=item.get("phone"),
                is_default=bool(item.get("is_default", False)),
                default_office_id=item.get("default_office_id"),
                default_office_name=item.get("default_office_name"),
            )
            for item in items
        ]

    @permission_required(OrderPermissions.MANAGE_ORDERS)
    def resolve_daakly_post_offices(self, _info: ResolveInfo, pincode: str):
        try:
            clean_pin = sanitize_pincode_str(pincode)
        except ValidationError:
            return []
        try:
            items = DaaklyClient(get_daakly_config()).get_post_offices(clean_pin)
        except DaaklyError:
            return []
        return [
            DaaklyPostOfficeType(
                id=str(item.get("id") or item.get("office_id") or ""),
                name=str(item.get("name") or item.get("office_name") or ""),
                pincode=str(item.get("pincode") or clean_pin),
                status=item.get("status"),
                office_type=item.get("office_type"),
                district=item.get("district"),
                state=item.get("state"),
            )
            for item in items
        ]

    @permission_required(OrderPermissions.MANAGE_ORDERS)
    def resolve_daakly_wallet(self, _info: ResolveInfo):
        config = get_daakly_config()
        if not config.is_configured:
            return DaaklyWalletType(available=False, note="DAAKLY_API_KEY not configured.")
        if config.is_test_mode:
            return DaaklyWalletType(
                available=False,
                note="Sandbox mode (dk_test_…): wallet is not debited in test mode.",
            )
        try:
            wallet = DaaklyClient(config).get_wallet()
        except DaaklyError as exc:
            return DaaklyWalletType(available=False, note=exc.message)
        return DaaklyWalletType(
            available=True,
            balance_paise=wallet.get("balance_paise"),
            spendable_paise=wallet.get("spendable_paise"),
            owed_paise=wallet.get("owed_paise"),
        )

    @permission_required(OrderPermissions.MANAGE_ORDERS)
    def resolve_daakly_quotes(
        self,
        _info: ResolveInfo,
        order_id: str,
        weight_grams: int,
        length_cm: float,
        breadth_cm: float,
        height_cm: float,
        origin_pincode: str | None = None,
        service: str | None = None,
    ):
        _, order_pk = from_global_id_or_error(order_id, Order)
        order = (
            OrderModel.objects.select_related("shipping_address")
            .filter(pk=order_pk)
            .first()
        )
        if not order or not order.shipping_address:
            return DaaklyQuotesPayload(
                origin_pincode="",
                destination_pincode="",
                serviceable=False,
                quotes=[],
                error="Order or shipping address not found.",
            )

        try:
            dest_pin = sanitize_pincode_str(order.shipping_address.postal_code)
        except ValidationError as exc:
            msg = exc.messages[0] if exc.messages else "Invalid shipping pincode."
            return DaaklyQuotesPayload(
                origin_pincode="",
                destination_pincode=str(order.shipping_address.postal_code or ""),
                serviceable=False,
                quotes=[],
                error=msg,
            )

        config = get_daakly_config()
        try:
            orig_pin = sanitize_pincode_str(origin_pincode or config.sender_pincode)
        except ValidationError as exc:
            msg = exc.messages[0] if exc.messages else "Invalid origin pincode."
            return DaaklyQuotesPayload(
                origin_pincode=str(origin_pincode or config.sender_pincode or ""),
                destination_pincode=dest_pin,
                serviceable=False,
                quotes=[],
                error=msg,
            )

        if weight_grams < 1 or weight_grams > MAX_WEIGHT_GRAMS:
            return DaaklyQuotesPayload(
                origin_pincode=orig_pin,
                destination_pincode=dest_pin,
                serviceable=False,
                quotes=[],
                error=f"Weight must be between 1g and {MAX_WEIGHT_GRAMS}g.",
            )
        if any(d <= 0 or d > MAX_DIMENSION_CM for d in (length_cm, breadth_cm, height_cm)):
            return DaaklyQuotesPayload(
                origin_pincode=orig_pin,
                destination_pincode=dest_pin,
                serviceable=False,
                quotes=[],
                error=f"Dimensions must be > 0 and <= {MAX_DIMENSION_CM} cm.",
            )

        quote_payload: dict = {
            "origin_pincode": orig_pin,
            "destination_pincode": dest_pin,
            "weight_g": int(weight_grams),
            "length_cm": float(length_cm) if not float(length_cm).is_integer() else int(length_cm),
            "breadth_cm": float(breadth_cm) if not float(breadth_cm).is_integer() else int(breadth_cm),
            "height_cm": float(height_cm) if not float(height_cm).is_integer() else int(height_cm),
        }
        if service is not None:
            quote_payload["service"] = str(getattr(service, "value", service))

        try:
            res = DaaklyClient(config).get_quotes(quote_payload)
        except DaaklyError as exc:
            return DaaklyQuotesPayload(
                origin_pincode=orig_pin,
                destination_pincode=dest_pin,
                serviceable=False,
                quotes=[],
                error=exc.message,
            )

        quotes = [
            DaaklyQuoteType(
                quote_id=q.get("quote_id"),
                service=str(q.get("service") or ""),
                zone=q.get("zone"),
                zone_explanation=q.get("zone_explanation"),
                weight_g=q.get("weight_g"),
                volumetric_weight_g=q.get("volumetric_weight_g"),
                billable_weight_g=q.get("billable_weight_g"),
                carrier_cost_paise=q.get("carrier_cost_paise"),
                margin_paise=q.get("margin_paise"),
                margin_tax_paise=q.get("margin_tax_paise"),
                total_paise=int(q.get("total_paise") or 0),
                pricing_source=q.get("pricing_source"),
                is_estimate=bool(q.get("is_estimate", False)),
                expires_at=q.get("expires_at"),
            )
            for q in (res.get("quotes") or [])
            if isinstance(q, dict)
        ]

        return DaaklyQuotesPayload(
            origin_pincode=str(res.get("origin_pincode") or orig_pin),
            destination_pincode=str(res.get("destination_pincode") or dest_pin),
            serviceable=bool(res.get("serviceable", bool(quotes))),
            zone=res.get("zone"),
            zone_explanation=res.get("zone_explanation"),
            unserviceable_reason=res.get("unserviceable_reason"),
            unserviceable_explanation=res.get("unserviceable_explanation"),
            carrier_message=res.get("carrier_message"),
            quotes=quotes,
        )

    @permission_required(OrderPermissions.MANAGE_ORDERS)
    def resolve_daakly_tracking(self, _info: ResolveInfo, shipment_id: str):
        clean_id = (shipment_id or "").strip()
        config = get_daakly_config()
        if not clean_id or not config.is_configured:
            return DaaklyTrackingType(
                shipment_id=clean_id,
                tracking_url=PUBLIC_TRACKING_URL_TEMPLATE.format(consignment=clean_id),
                events=[],
            )
        ship = DaaklyClient(config).get_shipment(clean_id)
        consignment = str(ship.get("consignment") or clean_id)
        events = [
            DaaklyTrackingEventType(
                at=ev.get("at"),
                status=ev.get("status"),
                location=ev.get("location"),
                note=ev.get("note"),
                remarks=ev.get("remarks"),
                non_delivery_reason=ev.get("non_delivery_reason"),
            )
            for ev in (ship.get("events") or [])
            if isinstance(ev, dict)
        ]
        return DaaklyTrackingType(
            shipment_id=clean_id,
            consignment=consignment,
            status=ship.get("status"),
            expected_by=ship.get("expected_by"),
            delivered_at=ship.get("delivered_at"),
            tracking_url=PUBLIC_TRACKING_URL_TEMPLATE.format(consignment=consignment),
            events=events,
        )


class DaaklyCreateShipment(BaseMutation):
    order = graphene.Field(Order, description="Updated Saleor order.")
    fulfillment = graphene.Field(
        Fulfillment, description="Created or updated fulfillment with India Post consignment."
    )
    shipment_id = graphene.String(description="Daakly shipment UUID.")
    consignment = graphene.String(description="India Post article number (AWB).")
    tracking_url = graphene.String(description="Public Daakly tracking URL.")
    postage_paise = graphene.Int(description="Total postage debited in paise.")

    class Arguments:
        order_id = graphene.ID(required=True, description="ID of the Saleor order.")
        input = DaaklyCreateShipmentInput(required=True)

    class Meta:
        description = "Book an India Post parcel in Daakly and fulfill the order in Saleor."
        doc_category = DOC_CATEGORY_ORDERS
        permissions = (OrderPermissions.MANAGE_ORDERS,)
        error_type_class = DaaklyMutationError

    @classmethod
    def perform_mutation(  # type: ignore[override]
        cls, _root, info: ResolveInfo, /, *, order_id: str, input: dict
    ):
        user = cast(User, info.context.user)
        order = cls.get_node_or_error(info, order_id, field="orderId", only_type=Order)
        cls.check_channel_permissions(info, [order.channel_id])

        if order.status in {
            OrderStatus.DRAFT,
            OrderStatus.UNCONFIRMED,
            OrderStatus.CANCELED,
            OrderStatus.EXPIRED,
        }:
            raise ValidationError(
                {
                    "orderId": ValidationError(
                        f"Cannot create Daakly parcel for order with status {order.status}.",
                        code="invalid_order_status",
                    )
                }
            )

        confirm_prepaid = bool(input.get("confirm_prepaid", False))
        if not order.is_fully_paid() and not confirm_prepaid:
            raise ValidationError(
                {
                    "orderId": ValidationError(
                        "Daakly (India Post) supports Prepaid shipments only (no COD). "
                        "Mark order as paid or confirm Prepaid before booking.",
                        code="cod_not_supported",
                    )
                }
            )

        site = get_site_promise(info.context).get()
        if not get_shipping_provider_settings(site.settings)["daakly_enabled"]:
            raise ValidationError(
                {
                    "daakly": ValidationError(
                        "Daakly shipping is currently disabled in Admin Settings.",
                        code="provider_disabled",
                    )
                }
            )

        config = get_daakly_config()
        validate_daakly_config_or_raise(config)

        service = str(getattr(input["service"], "value", input["service"]))
        weight_grams = int(input["weight_grams"])
        length_cm = float(input["length_cm"])
        breadth_cm = float(input["breadth_cm"])
        height_cm = float(input["height_cm"])
        quote_id = input.get("quote_id")
        sender_address_id = input.get("sender_address_id")
        office_id = input.get("office_id")
        office_name = input.get("office_name")
        office_pincode = input.get("office_pincode")
        contents = input.get("contents")
        fulfillment_id = input.get("fulfillment_id")
        notify_customer = bool(input.get("notify_customer", True))

        target_fulfillment = None
        unfulfilled_lines = [line for line in order.lines.all() if line.quantity_unfulfilled > 0]

        if fulfillment_id:
            target_fulfillment = cls.get_node_or_error(
                info, fulfillment_id, field="fulfillmentId", only_type=Fulfillment
            )
            if target_fulfillment.order_id != order.pk:
                raise ValidationError(
                    {
                        "fulfillmentId": ValidationError(
                            "Fulfillment does not belong to this order.",
                            code="invalid_fulfillment",
                        )
                    }
                )
            if target_fulfillment.tracking_number and (
                target_fulfillment.private_metadata.get("daakly_status") != "cancelled"
                and target_fulfillment.private_metadata.get("ekart_status") != "CANCELLED"
            ):
                raise ValidationError(
                    {
                        "fulfillmentId": ValidationError(
                            f"Fulfillment already has tracking number {target_fulfillment.tracking_number}.",
                            code="shipment_already_exists",
                        )
                    }
                )
            lines_to_ship = [
                fl.order_line
                for fl in target_fulfillment.lines.select_related("order_line")
            ]
        elif unfulfilled_lines:
            lines_to_ship = unfulfilled_lines
        else:
            existing_without_tracking = (
                order.fulfillments.filter(
                    status__in=[
                        FulfillmentStatus.FULFILLED,
                        FulfillmentStatus.WAITING_FOR_APPROVAL,
                    ],
                    tracking_number="",
                )
                .order_by("-created_at")
                .first()
            )
            if existing_without_tracking:
                target_fulfillment = existing_without_tracking
                lines_to_ship = [
                    fl.order_line
                    for fl in target_fulfillment.lines.select_related("order_line")
                ]
            else:
                raise ValidationError(
                    {
                        "orderId": ValidationError(
                            "All order items are already fulfilled with tracking numbers.",
                            code="shipment_already_exists",
                        )
                    }
                )

        lines_for_warehouses: defaultdict[UUID, list[OrderFulfillmentLineInfo]] = defaultdict(list)
        primary_warehouse: Warehouse | None = None
        if target_fulfillment is None:
            for line in lines_to_ship:
                warehouse = _resolve_warehouse_for_order_line(order, line)
                if not warehouse:
                    raise ValidationError(
                        {
                            "orderId": ValidationError(
                                "No warehouse is configured for this order's channel.",
                                code="missing_warehouse",
                            )
                        }
                    )
                if primary_warehouse is None:
                    primary_warehouse = warehouse
                lines_for_warehouses[warehouse.pk].append(
                    {"order_line": line, "quantity": line.quantity_unfulfilled}
                )
        else:
            first_fl = target_fulfillment.lines.select_related("stock__warehouse").first()
            primary_warehouse = (
                first_fl.stock.warehouse
                if first_fl and first_fl.stock_id
                else Warehouse.objects.for_channel(order.channel_id).first()
                or Warehouse.objects.first()
            )

        payload = build_create_shipment_payload(
            order=order,
            config=config,
            service=service,
            weight_g=weight_grams,
            length_cm=length_cm,
            breadth_cm=breadth_cm,
            height_cm=height_cm,
            quote_id=quote_id,
            sender_address_id=sender_address_id,
            fallback_warehouse=primary_warehouse,
            office_id=office_id,
            office_name=office_name,
            office_pincode=office_pincode,
            contents=contents,
            lines_to_ship=lines_to_ship,
        )

        # Persist and reuse the same Idempotency-Key across retries for this parcel
        pending_key = (
            order.private_metadata.get("daakly_pending_idempotency_key") or ""
        ).strip()
        if not pending_key:
            pending_key = str(uuid.uuid4())
            order.store_value_in_private_metadata(
                {"daakly_pending_idempotency_key": pending_key}
            )
            order.save(update_fields=["private_metadata"])

        client = DaaklyClient(config)
        try:
            shipment = client.create_shipment(payload, idempotency_key=pending_key)
        except DaaklyError as exc:
            if exc.code == "idempotency_key_reused":
                # Body changed from an earlier completed booking; rotate key cleanly for next attempt
                order.delete_value_from_private_metadata("daakly_pending_idempotency_key")
                order.save(update_fields=["private_metadata"])
            raise ValidationError(
                {"daakly": ValidationError(exc.message, code=exc.code)}
            ) from exc

        consignment = str(shipment.get("consignment") or shipment.get("id"))
        shipment_id = str(shipment["id"])
        tracking_url = PUBLIC_TRACKING_URL_TEMPLATE.format(consignment=consignment)
        postage_paise = int(shipment.get("postage_paise") or 0)

        app = get_app_promise(info.context).get()
        manager = get_plugin_manager_promise(info.context).get()

        with traced_atomic_transaction():
            order.delete_value_from_private_metadata("daakly_pending_idempotency_key")
            order.save(update_fields=["private_metadata"])

            if target_fulfillment is None:
                created = create_fulfillments(
                    user,
                    app,
                    order,
                    dict(lines_for_warehouses),
                    manager,
                    site.settings,
                    notify_customer=notify_customer,
                    allow_stock_to_be_exceeded=True,
                    auto_approved=True,
                    tracking_number=consignment,
                )
                result_fulfillment = created[0]
            else:
                target_fulfillment.tracking_number = consignment
                target_fulfillment.save(update_fields=["tracking_number"])
                fulfillment_tracking_updated(
                    target_fulfillment, user, app, consignment, manager
                )
                if notify_customer:
                    send_fulfillment_update(order, target_fulfillment, manager)
                result_fulfillment = target_fulfillment

            _save_daakly_metadata(
                result_fulfillment,
                shipment=shipment,
                config_test_mode=config.is_test_mode,
            )

            mode_label = " [SANDBOX]" if config.is_test_mode else ""
            postage_inr = f"₹{postage_paise / 100:.2f}"
            order_events.external_notification_event(
                order=order,
                user=user,
                app=app,
                message=(
                    f"Daakly parcel booked{mode_label} (AWB: {consignment}, {service}, "
                    f"{weight_grams}g, Postage: {postage_inr})"
                ),
                parameters={
                    "provider": "daakly",
                    "shipment_id": shipment_id,
                    "consignment": consignment,
                    "service": service,
                    "postage_paise": postage_paise,
                },
            )

        order.refresh_from_db()
        return DaaklyCreateShipment(
            order=SyncWebhookControlContext(order),
            fulfillment=SyncWebhookControlContext(node=result_fulfillment),
            shipment_id=shipment_id,
            consignment=consignment,
            tracking_url=tracking_url,
            postage_paise=postage_paise,
        )


class DaaklyDownloadLabel(BaseMutation):
    label = graphene.Field(DaaklyLabelPayload, description="Daakly label PDF in base64.")
    fulfillment = graphene.Field(Fulfillment, description="Updated fulfillment metadata.")

    class Arguments:
        fulfillment_id = graphene.ID(
            required=True, description="ID of the fulfillment booked via Daakly."
        )
        regenerate = graphene.Boolean(
            default_value=False,
            description="Pass true to force Daakly to regenerate the label PDF.",
        )

    class Meta:
        description = "Download an India Post shipping label PDF from Daakly."
        doc_category = DOC_CATEGORY_ORDERS
        permissions = (OrderPermissions.MANAGE_ORDERS,)
        error_type_class = DaaklyMutationError

    @classmethod
    def perform_mutation(  # type: ignore[override]
        cls,
        _root,
        info: ResolveInfo,
        /,
        *,
        fulfillment_id: str,
        regenerate: bool = False,
    ):
        fulfillment = cls.get_node_or_error(
            info, fulfillment_id, field="fulfillmentId", only_type=Fulfillment
        )
        cls.check_channel_permissions(info, [fulfillment.order.channel_id])

        shipment_id = (
            fulfillment.private_metadata.get("daakly_shipment_id") or ""
        ).strip()
        if not shipment_id:
            raise ValidationError(
                {
                    "fulfillmentId": ValidationError(
                        "No Daakly shipment ID found on this fulfillment.",
                        code="missing_shipment_id",
                    )
                }
            )

        config = get_daakly_config()
        validate_daakly_config_or_raise(config)

        try:
            pdf_bytes, filename = DaaklyClient(config).download_label_pdf(
                shipment_id, regenerate=bool(regenerate)
            )
        except DaaklyError as exc:
            raise ValidationError(
                {"daakly": ValidationError(exc.message, code=exc.code)}
            ) from exc

        fulfillment.store_value_in_private_metadata({"daakly_label_downloaded": "true"})
        fulfillment.save(update_fields=["private_metadata"])

        encoded = base64.b64encode(pdf_bytes).decode("ascii")
        return DaaklyDownloadLabel(
            label=DaaklyLabelPayload(
                shipment_id=shipment_id,
                filename=filename,
                pdf_base64=encoded,
            ),
            fulfillment=SyncWebhookControlContext(node=fulfillment),
        )


class DaaklyCancelShipment(BaseMutation):
    order = graphene.Field(Order, description="Updated Saleor order.")
    fulfillment = graphene.Field(Fulfillment, description="Updated or canceled fulfillment.")
    shipment_id = graphene.String(description="Canceled Daakly shipment ID.")
    refund_status = graphene.String(
        description="Daakly refund outcome: refunded, held, or forfeited."
    )

    class Arguments:
        fulfillment_id = graphene.ID(
            required=True, description="ID of the Saleor fulfillment to cancel in Daakly."
        )
        reason = graphene.String(
            required=False, description="Optional cancellation reason (max 200 chars)."
        )
        cancel_fulfillment = graphene.Boolean(
            default_value=True,
            description="If true, also cancel the Saleor fulfillment and restock items.",
        )

    class Meta:
        description = "Cancel a Daakly parcel before hand-over to India Post."
        doc_category = DOC_CATEGORY_ORDERS
        permissions = (OrderPermissions.MANAGE_ORDERS,)
        error_type_class = DaaklyMutationError

    @classmethod
    def perform_mutation(  # type: ignore[override]
        cls,
        _root,
        info: ResolveInfo,
        /,
        *,
        fulfillment_id: str,
        reason: str | None = None,
        cancel_fulfillment: bool = True,
    ):
        user = cast(User, info.context.user)
        fulfillment = cls.get_node_or_error(
            info, fulfillment_id, field="fulfillmentId", only_type=Fulfillment
        )
        order = fulfillment.order
        cls.check_channel_permissions(info, [order.channel_id])

        shipment_id = (
            fulfillment.private_metadata.get("daakly_shipment_id") or ""
        ).strip()
        if not shipment_id:
            raise ValidationError(
                {
                    "fulfillmentId": ValidationError(
                        "No Daakly shipment ID found on this fulfillment.",
                        code="missing_shipment_id",
                    )
                }
            )

        config = get_daakly_config()
        validate_daakly_config_or_raise(config)

        try:
            res = DaaklyClient(config).cancel_shipment(shipment_id, reason=reason)
        except DaaklyError as exc:
            raise ValidationError(
                {"daakly": ValidationError(exc.message, code=exc.code)}
            ) from exc

        if res.get("refunded_at"):
            refund_status = "refunded"
        elif res.get("refund_hold_until"):
            refund_status = "held_7_days"
        elif res.get("refund_forfeited_at"):
            refund_status = "forfeited"
        else:
            refund_status = "cancelled"

        app = get_app_promise(info.context).get()
        manager = get_plugin_manager_promise(info.context).get()

        with traced_atomic_transaction():
            from ...shipping.tracking import invalidate_daakly_tracking_cache

            invalidate_daakly_tracking_cache(shipment_id)
            fulfillment.store_value_in_private_metadata(
                {
                    "daakly_status": str(res.get("status") or "cancelled"),
                    "daakly_refund_status": refund_status,
                }
            )
            fulfillment.store_value_in_metadata({"tracking_stage": "CANCELLED"})
            fulfillment.save(update_fields=["private_metadata", "metadata"])

            consignment = fulfillment.private_metadata.get("daakly_consignment") or fulfillment.tracking_number
            order_events.external_notification_event(
                order=order,
                user=user,
                app=app,
                message=f"Daakly parcel cancelled (AWB: {consignment}, refund: {refund_status})",
                parameters={
                    "provider": "daakly",
                    "shipment_id": shipment_id,
                    "refund_status": refund_status,
                },
            )

            if cancel_fulfillment and fulfillment.can_edit():
                first_fl = fulfillment.lines.select_related("stock__warehouse").first()
                warehouse = (
                    first_fl.stock.warehouse
                    if first_fl and first_fl.stock_id
                    else Warehouse.objects.for_channel(order.channel_id).first()
                )
                fulfillment = cancel_saleor_fulfillment(
                    fulfillment, user, app, warehouse, manager
                )

        order.refresh_from_db()
        return DaaklyCancelShipment(
            order=SyncWebhookControlContext(order),
            fulfillment=SyncWebhookControlContext(node=fulfillment),
            shipment_id=shipment_id,
            refund_status=refund_status,
        )


class DaaklyMutations(graphene.ObjectType):
    daakly_create_shipment = DaaklyCreateShipment.Field()
    daakly_download_label = DaaklyDownloadLabel.Field()
    daakly_cancel_shipment = DaaklyCancelShipment.Field()
