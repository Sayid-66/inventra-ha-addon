"""Name-based freezer detection shared in rule text with the Android classifier."""

import unicodedata


def is_freezer_location_name(name: str) -> bool:
    """Lowercase, fold umlauts/eszett; match freezer substrings or the token tk."""
    normalized = name.lower().translate(str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"}))
    tokens = "".join(char if char.isalpha() else " " for char in normalized).split()
    return (
        any(part in normalized for part in ("gefrier", "tiefkuehl", "tiefkuhl", "froster", "truhe"))
        or "tk" in tokens
    )


LOCATION_KINDS = frozenset({"FREEZER", "FRIDGE", "PANTRY"})


def suggest_location_kind(name: str) -> str:
    name = unicodedata.normalize("NFC", name)
    normalized = name.casefold().translate(str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"}))
    tokens = "".join(char if char.isalpha() else " " for char in normalized).split()
    if is_freezer_location_name(name) or "eisfach" in tokens or any(part in normalized for part in ("freezer", "gefrier", "tiefkuehl", "truhe")):
        return "FREEZER"
    if any(part in normalized for part in ("kuehl", "kuhl", "fridge")):
        return "FRIDGE"
    return "PANTRY"
