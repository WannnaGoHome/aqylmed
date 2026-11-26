"""Email or username stored in the existing unique account identifier column."""
import re


def valid_identifier(value: str) -> bool:
    value = value.strip().lower()
    if not 3 <= len(value) <= 254:
        return False
    if "@" in value:
        return bool(re.fullmatch(r"[a-z0-9.!#%&*+/=?^_`{|}~-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+", value))
    return bool(re.fullmatch(r"[a-z0-9][a-z0-9_.-]{2,63}", value))
