"""Environment-driven configuration for Daakly API."""

import os
from dataclasses import dataclass

from .exceptions import DaaklyConfigError


def _get_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        val = int(raw.strip())
        return val if val > 0 else default
    except ValueError:
        return default


@dataclass(frozen=True)
class DaaklyConfig:
    base_url: str
    api_key: str
    webhook_secret: str
    sender_name: str
    sender_line1: str
    sender_line2: str
    sender_city: str
    sender_state: str
    sender_pincode: str
    sender_phone: str
    sender_email: str
    sender_address_id: str
    default_contents: str
    default_weight_grams: int
    default_length_cm: int
    default_breadth_cm: int
    default_height_cm: int
    timeout_seconds: int

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key)

    @property
    def is_test_mode(self) -> bool:
        return self.api_key.startswith("dk_test_")

    def validate_credentials(self) -> None:
        if not self.api_key:
            raise DaaklyConfigError(
                "Daakly API key is not configured. Set DAAKLY_API_KEY in your backend .env file."
            )


def get_daakly_config() -> DaaklyConfig:
    base_url = (
        os.environ.get("DAAKLY_BASE_URL", "https://api.daakly.com/api/v1")
        .strip()
        .rstrip("/")
    )
    return DaaklyConfig(
        base_url=base_url or "https://api.daakly.com/api/v1",
        api_key=os.environ.get("DAAKLY_API_KEY", "").strip(),
        webhook_secret=os.environ.get("DAAKLY_WEBHOOK_SECRET", "").strip(),
        sender_name=os.environ.get("DAAKLY_SENDER_NAME", "EasyToPick").strip()
        or "EasyToPick",
        sender_line1=os.environ.get(
            "DAAKLY_SENDER_LINE1", "24A krishan nagar rangbari"
        ).strip()
        or "24A krishan nagar rangbari",
        sender_line2=os.environ.get("DAAKLY_SENDER_LINE2", "").strip(),
        sender_city=os.environ.get("DAAKLY_SENDER_CITY", "Kota").strip() or "Kota",
        sender_state=os.environ.get("DAAKLY_SENDER_STATE", "Rajasthan").strip()
        or "Rajasthan",
        sender_pincode=os.environ.get("DAAKLY_SENDER_PINCODE", "324005").strip()
        or "324005",
        sender_phone=os.environ.get("DAAKLY_SENDER_PHONE", "").strip(),
        sender_email=os.environ.get(
            "DAAKLY_SENDER_EMAIL", "easytopickin@gmail.com"
        ).strip(),
        sender_address_id=os.environ.get("DAAKLY_SENDER_ADDRESS_ID", "").strip(),
        default_contents=os.environ.get("DAAKLY_DEFAULT_CONTENTS", "Books").strip()
        or "Books",
        default_weight_grams=_get_int_env("DAAKLY_DEFAULT_WEIGHT_GRAMS", 500),
        default_length_cm=_get_int_env("DAAKLY_DEFAULT_LENGTH_CM", 24),
        default_breadth_cm=_get_int_env("DAAKLY_DEFAULT_BREADTH_CM", 18),
        default_height_cm=_get_int_env("DAAKLY_DEFAULT_HEIGHT_CM", 5),
        timeout_seconds=_get_int_env("DAAKLY_REQUEST_TIMEOUT", 25),
    )
