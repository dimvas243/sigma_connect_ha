# File: custom_components/sigma_connect_ha/const.py

DOMAIN = "sigma_connect_ha"

# Config keys for advanced settings
CONF_PIN = "pin"
CONF_UPDATE_INTERVAL = "update_interval"
CONF_RETRY_TOTAL = "retry_total"
CONF_RETRY_BACKOFF_FACTOR = "retry_backoff_factor"
CONF_RETRY_ATTEMPTS_FOR_HTML = "retry_attempts_for_html"
CONF_MAX_TOTAL_ATTEMPTS = "max_total_attempts"
CONF_MAX_ACTION_ATTEMPTS = "max_action_attempts"
CONF_MAX_CONSECUTIVE_FAILURES = "max_consecutive_failures"
CONF_ENABLE_ANALYTICS = "enable_analytics"


# Default values for advanced settings
DEFAULT_UPDATE_INTERVAL = 10.0          # seconds between polling updates
DEFAULT_RETRY_TOTAL = 5                 # HTTP retry attempts on network errors
DEFAULT_RETRY_BACKOFF_FACTOR = 0.5      # Exponential backoff multiplier for HTTP retries
DEFAULT_RETRY_ATTEMPTS_FOR_HTML = 3     # Retries when parsing HTML fails
DEFAULT_MAX_TOTAL_ATTEMPTS = 3          # Coordinator fetch retry attempts
DEFAULT_MAX_ACTION_ATTEMPTS = 5         # Attempts for arm/disarm/stay actions
DEFAULT_MAX_CONSECUTIVE_FAILURES = 3    # Number of consecutive polling failures before marking data unavailable
DEFAULT_ENABLE_ANALYTICS = True

CONF_PARTITION_2_PIN = "partition_2_pin"
MIN_PARTITION_UPDATE_INTERVAL = 60.0

# Native TCP settings are independent of the HTTP polling interval.
CONF_TCP_INTERVAL = "tcp_interval"
DEFAULT_TCP_INTERVAL = 2.0
MIN_TCP_INTERVAL = 1.0
MAX_TCP_INTERVAL = 60.0
CONF_PARTITION_1_NAME = "partition_1_name"
CONF_PARTITION_2_NAME = "partition_2_name"

# Cloud entries are separate from existing local HTTP/TCP entries.
CONF_CONNECTION_MODE = "connection_mode"
MODE_CLOUD = "cloud"
CONF_CLOUD_EMAIL = "cloud_email"
CONF_CLOUD_PANELS = "cloud_panels"
