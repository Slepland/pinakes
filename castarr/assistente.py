"""Chat di aiuto nel pannello: l'agente aiuta a configurare Pinakes e a installare quello che manca.

All'agente si manda lo stato di Pinakes e le impostazioni SENZA segreti (password, chiavi, token,
anche quelli dentro gli indirizzi). L'agente può proporre modifiche alle impostazioni semplici;
Pinakes tiene solo quelle che esistono, non sono segrete e sono di un tipo semplice: l'utente le
applica una per una dal pannello (che passa per le solite verifiche delle impostazioni).
"""

from __future__ import annotations

import json
import re

from castarr import settings_store

SIMPLE = {"str", "int", "float", "bool", "scelta", "lista"}
_SECRET_IN_TEXT = re.compile(r"(?i)\b(apikey|api_key|apiKey|token|passkey|password|pass|key|secret)=([^&\s\"']+)")


def _scrub(text: str) -> str:
    return _SECRET_IN_TEXT.sub(lambda m: f"{m.group(1)}=••••", text)


def context(described: dict, stato: dict) -> dict:
    """Impostazioni (gruppi e campi, valori senza segreti) e stato in breve."""
    groups = []
    for g in described.get("gruppi") or []:
        fields = []
        for f in g["campi"]:
            secret = f["nome"] in settings_store.SECRET_FIELDS
            simple = f["tipo"] in SIMPLE and not secret
            value = f.get("valore")
            if not simple:          # blocchi, fonti, elenchi: basta sapere se ci sono (e quanti)
                value = (f"{len(value)} voci" if isinstance(value, list) else "impostato") if value else None
            field = {"nome": f["nome"], "etichetta": f["etichetta"], "valore": value}
            if not simple:
                field["segreto"] = True
            if simple and isinstance(f.get("scelte"), list) and len(f["scelte"]) <= 12:
                field["scelte"] = [c.get("valore", c) if isinstance(c, dict) else c for c in f["scelte"]]
            fields.append(field)
        groups.append({"gruppo": g["nome"], "campi": fields})
    out = {"impostazioni": groups, "stato": stato}
    return json.loads(_scrub(json.dumps(out, ensure_ascii=False)))


def valid_actions(actions: list, described: dict) -> list[dict]:
    """Solo le proposte su impostazioni vere, semplici e non segrete."""
    fields = {f["nome"]: f for g in described.get("gruppi") or [] for f in g["campi"]}
    out = []
    for a in actions or []:
        f = fields.get(a.get("nome"))
        if not f or f["tipo"] not in SIMPLE or f["nome"] in settings_store.SECRET_FIELDS:
            continue
        out.append({"nome": f["nome"], "etichetta": f["etichetta"], "valore": a.get("valore"),
                    "attuale": f.get("valore"), "perche": a.get("perche") or ""})
    return out
