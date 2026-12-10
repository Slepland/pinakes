"""Normalizzazione dei codici lingua (ISO 639-2/B, come in Matroska)."""

from __future__ import annotations

import re

UNKNOWN = "und"

_ALIASES: dict[str, str] = {}


def _add(code: str, *aliases: str) -> None:
    for a in (code, *aliases):
        _ALIASES[a.lower()] = code


_add("ita", "it", "italian", "italiano")
_add("eng", "en", "english", "inglese")
_add("jpn", "ja", "japanese", "giapponese")
_add("fre", "fr", "fra", "french", "francese", "francais", "français")
_add("ger", "de", "deu", "german", "tedesco", "deutsch")
_add("spa", "es", "spanish", "spagnolo", "espanol", "español", "castellano")
_add("por", "pt", "portuguese", "portoghese")
_add("rus", "ru", "russian", "russo")
_add("kor", "ko", "korean", "coreano")
_add("chi", "zh", "zho", "chinese", "cinese", "mandarin")
_add("dut", "nl", "nld", "dutch", "olandese")
_add("pol", "pl", "polish", "polacco")
_add("swe", "sv", "swedish", "svedese")
_add("dan", "da", "danish", "danese")
_add("nor", "no", "nob", "norwegian", "norvegese")
_add("fin", "fi", "finnish", "finlandese")
_add("tur", "tr", "turkish", "turco")
_add("ara", "ar", "arabic", "arabo")
_add("hin", "hi", "hindi")
_add("cze", "cs", "ces", "czech", "ceco")
_add("hun", "hu", "hungarian", "ungherese")
_add("gre", "el", "ell", "greek", "greco")
_add("heb", "he", "hebrew", "ebraico")
_add("tha", "th", "thai")
_add("vie", "vi", "vietnamese", "vietnamita")
_add("ind", "id", "indonesian", "indonesiano")
_add("rum", "ro", "ron", "romanian", "rumeno")
_add("ukr", "uk", "ukrainian", "ucraino")
_add("bul", "bg", "bulgarian", "bulgaro")
_add("hrv", "hr", "croatian", "croato")
_add("srp", "sr", "serbian", "serbo")
_add("slv", "sl", "slovenian", "sloveno")
_add("slo", "sk", "slk", "slovak", "slovacco")
_add("cat", "ca", "catalan", "catalano")
_add("per", "fa", "fas", "persian", "persiano")
_add("may", "ms", "msa", "malay", "malese")
_add("tam", "ta", "tamil")
_add("tel", "te", "telugu")
_add("ice", "is", "isl", "icelandic", "islandese")
_add("lat", "la", "latin", "latino")
_add("fil", "tl", "tgl", "filipino", "tagalog")

NAMES = {
    "ita": "italiano", "eng": "inglese", "jpn": "giapponese", "fre": "francese",
    "ger": "tedesco", "spa": "spagnolo", "por": "portoghese", "rus": "russo",
    "kor": "coreano", "chi": "cinese", "dut": "olandese", "pol": "polacco",
    "swe": "svedese", "dan": "danese", "nor": "norvegese", "fin": "finlandese", "tur": "turco",
    "ara": "arabo", "hin": "hindi", "cze": "ceco", "hun": "ungherese", "gre": "greco",
    "heb": "ebraico", "tha": "thai", "vie": "vietnamita", "ind": "indonesiano", "rum": "rumeno",
    "ukr": "ucraino", "bul": "bulgaro", "hrv": "croato", "srp": "serbo", "slv": "sloveno",
    "slo": "slovacco", "cat": "catalano", "per": "persiano", "may": "malese", "tam": "tamil",
    "tel": "telugu", "ice": "islandese", "lat": "latino", "fil": "filippino",
    "und": "sconosciuta",
}


def catalog() -> list[dict]:
    """Per l'autocompletamento del pannello: [{"codice": "ita", "nome": "italiano"}, ...]."""
    short = {}
    for alias, code in _ALIASES.items():
        if len(alias) == 2:
            short.setdefault(code, alias)
    return sorted(({"codice": c, "nome": n, "breve": short.get(c)} for c, n in NAMES.items() if c != UNKNOWN),
                  key=lambda x: x["nome"])


def normalize(code: str | None) -> str:
    """'it', 'ITA', 'Italian' -> 'ita'. Codici ignoti a 3 lettere passano invariati."""
    if not code:
        return UNKNOWN
    c = code.strip().lower()
    if c in _ALIASES:
        return _ALIASES[c]
    if re.fullmatch(r"[a-z]{3}", c):
        return c
    return UNKNOWN


def guess_from_title(title: str | None) -> str:
    """Prova a dedurre la lingua dal titolo della traccia ('Italiano 5.1', 'ITA forced')."""
    if not title:
        return UNKNOWN
    for token in re.split(r"[^a-zA-Zàèéìòùç]+", title):
        if len(token) >= 3 and token.lower() in _ALIASES:
            return _ALIASES[token.lower()]
    return UNKNOWN


def iso1(code: str) -> str | None:
    """'ita' -> 'it' (per le API che usano codici a 2 lettere, come Trakt)."""
    for alias, c in _ALIASES.items():
        if c == code and len(alias) == 2:
            return alias
    return None


def name(code: str) -> str:
    return NAMES.get(code, code)
