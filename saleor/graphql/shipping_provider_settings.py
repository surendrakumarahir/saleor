"""GraphQL queries and mutations for managing shipping providers (Ekart, Daakly)."""

import graphene

from ..permission.enums import OrderPermissions, SitePermissions
from ..shipping.daakly.config import get_daakly_config
from ..shipping.ekart.config import get_ekart_config
from ..shipping.provider_settings import (
    get_shipping_provider_settings,
    update_shipping_provider_settings,
)
from .core import ResolveInfo
from .core.doc_category import DOC_CATEGORY_SHIPPING
from .core.mutations import BaseMutation
from .decorators import one_of_permissions_required
from .site.dataloaders import get_site_promise


class ShippingProviderSettingsType(graphene.ObjectType):
    ekart_enabled = graphene.Boolean(required=True)
    daakly_enabled = graphene.Boolean(required=True)
    ekart_configured = graphene.Boolean(required=True)
    daakly_configured = graphene.Boolean(required=True)
    daakly_test_mode = graphene.Boolean(required=True)


class ShippingProviderSettingsError(graphene.ObjectType):
    field = graphene.String()
    message = graphene.String(required=True)
    code = graphene.String(required=True)


def _build_settings_type(site_settings=None) -> ShippingProviderSettingsType:
    toggles = get_shipping_provider_settings(site_settings)
    ekart_cfg = get_ekart_config()
    daakly_cfg = get_daakly_config()
    return ShippingProviderSettingsType(
        ekart_enabled=toggles["ekart_enabled"],
        daakly_enabled=toggles["daakly_enabled"],
        ekart_configured=bool(
            ekart_cfg.client_id and ekart_cfg.username and ekart_cfg.password
        ),
        daakly_configured=daakly_cfg.is_configured,
        daakly_test_mode=daakly_cfg.is_test_mode,
    )


class ShippingProviderSettingsQueries(graphene.ObjectType):
    shipping_provider_settings = graphene.Field(
        ShippingProviderSettingsType,
        description="Get enable/disable status and configuration state for Ekart and Daakly.",
    )

    @one_of_permissions_required(
        [OrderPermissions.MANAGE_ORDERS, SitePermissions.MANAGE_SETTINGS]
    )
    def resolve_shipping_provider_settings(self, info: ResolveInfo):
        site = get_site_promise(info.context).get()
        return _build_settings_type(site.settings)


class ShippingProviderSettingsUpdate(BaseMutation):
    settings = graphene.Field(
        ShippingProviderSettingsType,
        description="Updated shipping provider settings.",
    )

    class Arguments:
        ekart_enabled = graphene.Boolean(
            required=False, description="Enable or disable Ekart parcel creation."
        )
        daakly_enabled = graphene.Boolean(
            required=False, description="Enable or disable Daakly parcel creation."
        )

    class Meta:
        description = "Enable or disable Ekart and Daakly shipping integrations."
        doc_category = DOC_CATEGORY_SHIPPING
        permissions = (
            OrderPermissions.MANAGE_ORDERS,
            SitePermissions.MANAGE_SETTINGS,
        )
        error_type_class = ShippingProviderSettingsError

    @classmethod
    def perform_mutation(  # type: ignore[override]
        cls,
        _root,
        info: ResolveInfo,
        /,
        *,
        ekart_enabled: bool | None = None,
        daakly_enabled: bool | None = None,
    ):
        site = get_site_promise(info.context).get()
        update_shipping_provider_settings(
            ekart_enabled=ekart_enabled,
            daakly_enabled=daakly_enabled,
            site_settings=site.settings,
        )
        return ShippingProviderSettingsUpdate(
            settings=_build_settings_type(site.settings)
        )


class ShippingProviderSettingsMutations(graphene.ObjectType):
    shipping_provider_settings_update = ShippingProviderSettingsUpdate.Field()
