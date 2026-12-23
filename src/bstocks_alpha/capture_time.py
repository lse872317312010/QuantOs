"""Lossless ISO capture clocks shared by CSV replay and offline research."""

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
