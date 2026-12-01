"""Constants for the Plant Ranger integration."""

from datetime import timedelta
from typing import Final

DOMAIN: Final = "plant_ranger"
BTHOME_DOMAIN: Final = "bthome"

CONF_ENABLE_DEMO: Final = "enable_demo"
CONF_PLANT_ID: Final = "plant_id"

SUBENTRY_TYPE_PLANT: Final = "plant"

DEFAULT_TITLE: Final = "Plant Ranger"

# Public OAuth client registered with Plant Ranger for Home Assistant. It carries no
# secret; the authorization code flow is protected with PKCE instead.
OAUTH2_CLIENT_ID: Final = "home_assistant"

SCAN_INTERVAL: Final = timedelta(minutes=10)
FORWARD_INTERVAL: Final = timedelta(seconds=60)

# Most samples the API accepts in one request.
MAX_SAMPLES: Final = 100

# Most requests sent per forward interval.
MAX_BATCHES: Final = 10

# Longest retry backoff.
MAX_RETRY_INTERVAL: Final = timedelta(minutes=10)

# How long an unsent sample is kept.
PENDING_RETENTION: Final = timedelta(hours=24)

MANUFACTURER: Final = "Plant Ranger"

DEMO_PLANT_NAME: Final = "Demo Monstera"
