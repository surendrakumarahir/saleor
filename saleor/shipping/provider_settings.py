"""Persistent enable/disable toggles for custom shipping providers (Ekart, Daakly)."""

from typing import TypedDict

from ..site.models import SiteSettings

EKART_ENABLED_META_KEY = "shipping_provider_ekart_enabled"
DAAKLY_ENABLED_META_KEY = "shipping_provider_daakly_enabled"


class ShippingProviderSettingsDict(TypedDict):
    ekart_enabled: bool
    daakly_enabled: bool


def _parse_bool_meta(value: str | None, *, default: bool = True) -> bool:
    if value is None or value == "":
        return default
    return str(value).strip().lower() in ("true", "1", "yes", "on")


def get_shipping_provider_settings(
    site_settings: SiteSettings | None = None,
) -> ShippingProviderSettingsDict:
    settings_obj = site_settings or SiteSettings.objects.first()
    if not settings_obj:
        return {"ekart_enabled": True, "daakly_enabled": True}

    pm = settings_obj.private_metadata or {}
    return {
        "ekart_enabled": _parse_bool_meta(pm.get(EKART_ENABLED_META_KEY), default=True),
        "daakly_enabled": _parse_bool_meta(pm.get(DAAKLY_ENABLED_META_KEY), default=True),
    }


def update_shipping_provider_settings(
    *,
    ekart_enabled: bool | None = None,
    daakly_enabled: bool | None = None,
    site_settings: SiteSettings | None = None,
) -> ShippingProviderSettingsDict:
    settings_obj = site_settings or SiteSettings.objects.first()
    if not settings_obj:
        from django.contrib.sites.models import Site

        site = Site.objects.get_current()
        settings_obj, _ = SiteSettings.objects.get_or_create(site=site)

    updates: dict[str, str] = {}
    if ekart_enabled is not None:
        updates[EKART_ENABLED_META_KEY] = "true" if ekart_enabled else "false"
    if daakly_enabled is not None:
        updates[DAAKLY_ENABLED_META_KEY] = "true" if daakly_enabled else "false"

    if updates:
        settings_obj.store_value_in_private_metadata(updates)
        settings_obj.save(update_fields=["private_metadata"])

    return get_shipping_provider_settings(settings_obj)
