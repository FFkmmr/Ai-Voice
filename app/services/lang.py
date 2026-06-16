"""Language normalization to ISO 639-1 codes.

The iOS client may send a full language name ("English", "Russian") or an ISO
code ("en"). Providers like fal.ai/elevenlabs require strict ISO 639-1, so we
normalize before any provider call. Unknown input -> None (caller rejects)."""

# ISO 639-1 code -> set of accepted aliases (lowercased), incl. the code itself
SUPPORTED_LANGUAGES = {
    "en": {"en", "eng", "english"},
    "ru": {"ru", "rus", "russian", "русский"},
    "es": {"es", "spa", "spanish", "español", "espanol"},
    "de": {"de", "deu", "ger", "german", "deutsch"},
    "fr": {"fr", "fra", "fre", "french", "français", "francais"},
    "it": {"it", "ita", "italian", "italiano"},
    "pt": {"pt", "por", "portuguese", "português", "portugues"},
    "ja": {"ja", "jpn", "japanese", "日本語"},
    "ko": {"ko", "kor", "korean", "한국어"},
    "zh": {"zh", "zho", "chi", "chinese", "mandarin", "中文"},
}

_ALIAS_TO_CODE = {alias: code for code, aliases in SUPPORTED_LANGUAGES.items() for alias in aliases}


def normalize_language(value: str | None) -> str | None:
    """Returns the ISO 639-1 code for a language name or code, or None if unknown.
    Accepts e.g. 'English', 'english', 'en', 'EN', 'русский' -> 'en'/'ru'."""
    if not value:
        return None
    key = value.strip().lower()
    if key in _ALIAS_TO_CODE:
        return _ALIAS_TO_CODE[key]
    # locale like "en-US" -> take the primary subtag
    primary = key.split("-")[0]
    return _ALIAS_TO_CODE.get(primary)
