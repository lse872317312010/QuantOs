"""Lossless capture fields shared by CSV replay and offline research."""

from collections.abc import Iterable

PAIRED_EXPECTED_INTERVAL_S = 1.0

# Match the entire field after trimming ASCII spaces, before casting it to UTC.
# DuckDB normalizes some impossible offsets and Chrono accepts leap seconds.
# Both drop sub-microsecond digits. Only zero padding can be discarded safely.
_HHMM = "([01][0-9]|2[0-3]):[0-5][0-9]"
ISO_CAPTURE_PATTERN = (
    "[0-9]{4}-[0-9]{2}-[0-9]{2}[T ]"
    f"{_HHMM}:[0-5][0-9]"
    "([.][0-9]{1,6}0*)?"
    f"(Z|[+-]{_HHMM})"
)

_OPTIONAL_FIELDS = {
    "observed_at_utc", "available_timestamp_ms", "reference_timestamp_ms", "book_update_id",
}


def check_capture_header(columns: Iterable[str | None]) -> None:
    """Check source names before a reader can silently rename duplicate fields."""
    seen = set()
    for column in columns:
        key = (column or "").strip().lower()
        if not key or key in seen:
            raise ValueError("Ambiguous capture header: empty or repeated column name")
        # Optional fields are detected in Python. A differently cased name could
        # make an explicit receipt look absent and enable the legacy ID fallback.
        if key in _OPTIONAL_FIELDS and column != key:
            raise ValueError(f"Invalid capture header: expected the exact name {key}")
        seen.add(key)
