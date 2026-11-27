"""Native TCP configuration helpers without Home Assistant dependencies."""
import math

from .const import (
    CONF_TCP_INTERVAL, DEFAULT_TCP_INTERVAL, MIN_TCP_INTERVAL, MAX_TCP_INTERVAL,
    CONF_PARTITION_1_NAME, CONF_PARTITION_2_NAME,
)


def tcp_interval(value):
    """Validate seconds per complete sweep, including persisted options."""
    if isinstance(value, bool):
        raise ValueError("TCP interval must be numeric")
    try:
        seconds = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("TCP interval must be numeric") from exc
    if not math.isfinite(seconds) or not MIN_TCP_INTERVAL <= seconds <= MAX_TCP_INTERVAL:
        raise ValueError("TCP interval must be between 1 and 60 seconds")
    return seconds


def entry_option(entry, key, default=None):
    return entry.options.get(key, entry.data.get(key, default))


def polling_interval(entry):
    return tcp_interval(entry_option(entry, CONF_TCP_INTERVAL, DEFAULT_TCP_INTERVAL))


def partition_name(entry, partition):
    key = {"1": CONF_PARTITION_1_NAME, "2": CONF_PARTITION_2_NAME}[str(partition)]
    value = entry_option(entry, key, "")
    return (value.strip() if isinstance(value, str) else "") or f"Sigma Alarm Partition {partition}"
