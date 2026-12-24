"""Server settings, edited on the Settings page and stored in SQLite.

They apply to the server (every browser sees the same values), unlike the language and
theme, which are per-browser preferences kept in the page (localStorage).
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Setting:
    default: int
    minimum: int  # smallest value other than 0
    maximum: int
    zero_allowed: bool  # 0 means "off" / "unlimited"


SETTINGS: dict[str, Setting] = {
    # Global download speed limit in bytes/s (aria2 max-overall-download-limit).
    "download_limit": Setting(default=0, minimum=100_000, maximum=10_000_000_000,
                              zero_allowed=True),
    # Failed downloads are retried automatically after this many minutes.
    "retry_minutes": Setting(default=15, minimum=5, maximum=24 * 60, zero_allowed=True),
    # How often to check download.kiwix.org for new versions (age limit of the cached
    # listing), in hours. Kiwix publishes monthly at best; never more than once an hour,
    # so as not to hammer their server.
    "upstream_check_hours": Setting(default=24, minimum=1, maximum=7 * 24,
                                    zero_allowed=False),
}

DEFAULTS = {key: s.default for key, s in SETTINGS.items()}


def validate(key: str, value: object) -> int:
    """The value as an int, or ValueError if the key or value is not acceptable."""
    setting = SETTINGS.get(key)
    if setting is None:
        raise ValueError(f"unknown setting {key!r}")
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or value != int(value):
        raise ValueError(f"{key} must be a whole number")
    number = int(value)
    if number == 0 and setting.zero_allowed:
        return 0
    if not setting.minimum <= number <= setting.maximum:
        raise ValueError(f"{key} must be between {setting.minimum} and {setting.maximum}"
                         + (" (or 0)" if setting.zero_allowed else ""))
    return number
