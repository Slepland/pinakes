"""Agenti e provider LLM (issue #31): elenco, prompt modificabili, credenziali per provider.

- Ogni agente (riconosci, universo_dialogo, chat, fumetti) ha: attivo sì/no, provider, modello e,
  se l'hai cambiato, il suo prompt. Il testo predefinito sta nel servizio agente (castarr-agent/prompts/*.md).
- Le credenziali dei provider stanno qui, nelle impostazioni di Pinakes (database), mai nei file .md né nei log:
  tipo (abbonamento o chiave API), la chiave, lo stato (valida, scaduta, esaurita, non verificata) e quando è
  stata provata. Verso il pannello la chiave esce solo mascherata.
- La prova di una credenziale fa una chiamata vera al provider, minima (pochi token): costa quasi niente.
"""

from __future__ import annotations

import time

AGENTI = {
    "riconosci": ("Riconosci", "Riconosce un fumetto o un libro dalle prime pagine e propone i dati."),
    # una sola strada per gli universi (issue #63): il dialogo. Con «Decidi tu» prepara subito la lista intera.
    "universo_dialogo": ("Universi", "Prepara la lista di visione di un universo (Star Wars, MCU, Dragon Ball...) in "
                                     "dialogo: chiede, propone la lista e la corregge con te."),
    "chat": ("Aiuto", "La chat di aiuto per configurare Pinakes."),
    "fumetti": ("Fumetti", "Edizioni, numeri mancanti, ordine di lettura e controllo dei dati delle serie (con le skill)."),
    "sciolti": ("File non agganciati", ("Capisce che cosa sono i video sciolti di una serie (numerazione su disco, altre "
                                        "serie, doppioni) e propone un piano che rivedi e applichi tu.")),
    "riconcilia": ("Riconcilia serie", ("Propone come sono numerate su disco le stagioni di una serie (blocchi, numeri assoluti) "
                                        "quando Pinakes non riesce da solo; il piano lo controlla e lo calcola Pinakes. "
                                        "Conviene un modello più forte di Haiku.")),
    "plugin": ("Plugin", ("Le richieste dei plugin installati, ognuna con la skill che porta il plugin (per esempio provare e "
                          "correggere qualcosa che il plugin gestisce). Senza plugin che la usano non fa niente.")),
}
# «modelli»: quelli fra cui scegliere con un clic (dal più leggero). Non è un limite: si può sempre scrivere un altro nome.
PROVIDER = {
    "anthropic": {"nome": "Anthropic (Claude)", "tipi": ["abbonamento", "chiave"], "modello": "claude-haiku-5-5",
                  "modelli": {"claude-haiku-5-5": "Haiku 5.5", "claude-sonnet-5-6": "Sonnet 5.6", "claude-opus-5-6": "Opus 5.6",
                              "claude-fable-5-2": "Fable 5.2"}},
    "openai": {"nome": "OpenAI", "tipi": ["chiave", "abbonamento"], "modello": "gpt-5.4-mini",
               "modelli": {"gpt-5.4-mini": "GPT-5.4 mini", "gpt-5.4": "GPT-5.4"}},
    "deepseek": {"nome": "DeepSeek", "tipi": ["chiave"], "modello": "deepseek-flash",
                 "modelli": {"deepseek-flash": "DeepSeek Flash", "deepseek-v4-pro": "DeepSeek V4 Pro"}},
    "qwen": {"nome": "Qwen (Alibaba)", "tipi": ["chiave"], "modello": "qwen-plus",
             "modelli": {"qwen-plus": "Qwen Plus", "qwen3.8-flash": "Qwen 3.8 Flash", "qwen3.7-plus": "Qwen 3.7 Plus", "qwen4-max": "Qwen 4 Max"}},
}
STATI = {"valida": "valida", "non_valida": "scaduta o non valida", "esaurita": "esaurita", "non_raggiungibile": "non raggiungibile",
         "errore": "errore", "non_verificata": "non verificata"}
KV_AGENTI, KV_PROVIDER = "agenti_config", "provider_llm"
MASK = "••••••"


class AgentiError(ValueError):
    pass


def _mask(k: str | None) -> str:
    return (MASK + k[-4:]) if k and len(k) > 8 else (MASK if k else "")


def providers(db) -> dict:
    return db.get_json(KV_PROVIDER) or {}


def provider_list(db) -> list[dict]:
    saved = providers(db)
    out = []
    for pid, info in PROVIDER.items():
        p = saved.get(pid) or {}
        tipo = p.get("tipo") or info["tipi"][0]
        configurato = (bool(p.get("chiave")) if tipo == "chiave" else
                        pid == "anthropic" or p.get("stato") == "valida")
        out.append({"id": pid, "nome": info["nome"], "tipi": info["tipi"], "modello_suggerito": info["modello"],
                    "modelli": [{"id": m, "nome": n} for m, n in info["modelli"].items()],
                    "tipo": tipo, "chiave": _mask(p.get("chiave")) if tipo == "chiave" else "",
                    "configurato": configurato,
                    "stato": p.get("stato") or "non_verificata", "stato_testo": STATI.get(p.get("stato") or "non_verificata"),
                    "messaggio": p.get("messaggio"), "verificato": p.get("verificato")})
    return out


def save_provider(db, pid: str, data: dict) -> dict:
    if pid not in PROVIDER:
        raise AgentiError("provider sconosciuto")
    allp = providers(db)
    p = dict(allp.get(pid) or {})
    tipo = data.get("tipo") or p.get("tipo") or PROVIDER[pid]["tipi"][0]
    if tipo not in PROVIDER[pid]["tipi"]:
        raise AgentiError(f"{PROVIDER[pid]['nome']}: tipo «{tipo}» non disponibile")
    if tipo != p.get("tipo"):
        p["stato"] = "non_verificata"
        p.pop("messaggio", None)
        p.pop("verificato", None)
    p["tipo"] = tipo
    if tipo == "chiave" and "chiave" in data:
        k = str(data.get("chiave") or "").strip()
        if not k.startswith(MASK):                  # mascherata = lasciata com'era
            p["chiave"] = k or None
            p["stato"] = "non_verificata"
    allp[pid] = p
    db.set_json(KV_PROVIDER, allp)
    return next(x for x in provider_list(db) if x["id"] == pid)


def set_check(db, pid: str, res: dict) -> None:
    allp = providers(db)
    p = dict(allp.get(pid) or {"tipo": PROVIDER[pid]["tipi"][0]})
    p.update(stato=res.get("stato") or "errore", messaggio=str(res.get("messaggio") or "")[:300],
             verificato=time.strftime("%Y-%m-%d %H:%M"))
    allp[pid] = p
    db.set_json(KV_PROVIDER, allp)


def provider_for_request(db, pid: str, model: str | None) -> dict:
    p = providers(db).get(pid) or {}
    out = {"nome": pid, "modello": model or PROVIDER[pid]["modello"], "tipo": p.get("tipo") or PROVIDER[pid]["tipi"][0]}
    if p.get("chiave") and out["tipo"] == "chiave":
        out["chiave"] = p["chiave"]
    return out


# ------------------------------------------------------------------ agenti

def configs(db) -> dict:
    return db.get_json(KV_AGENTI) or {}


def agent_list(db) -> list[dict]:
    cfg = configs(db)
    out = []
    for aid, (nome, cosa) in AGENTI.items():
        c = cfg.get(aid) or {}
        out.append({"id": aid, "nome": nome, "cosa": cosa, "attivo": c.get("attivo", True),
                    "provider": c.get("provider") or "", "modello": c.get("modello") or "",
                    "prompt_modificato": bool(c.get("prompt"))})
    return out


def save_agent(db, aid: str, data: dict) -> dict:
    if aid not in AGENTI:
        raise AgentiError("agente sconosciuto")
    cfg = configs(db)
    c = dict(cfg.get(aid) or {})
    if "attivo" in data:
        c["attivo"] = bool(data["attivo"])
    if "provider" in data:
        pv = data.get("provider") or ""
        if pv and pv not in PROVIDER:
            raise AgentiError("provider sconosciuto")
        c["provider"] = pv or None
    if "modello" in data:
        c["modello"] = str(data.get("modello") or "").strip()[:80] or None
    if data.get("ripristina"):
        c.pop("prompt", None)
    elif "prompt" in data:
        txt = str(data.get("prompt") or "")
        if len(txt) > 60000:
            raise AgentiError("prompt troppo lungo")
        c["prompt"] = txt or None
    cfg[aid] = {k: v for k, v in c.items() if v is not None}
    db.set_json(KV_AGENTI, cfg)
    return next(x for x in agent_list(db) if x["id"] == aid)


def prompt_of(db, aid: str) -> str | None:
    return (configs(db).get(aid) or {}).get("prompt")


def extra(db, aid: str) -> dict:
    """Cosa aggiungere alla richiesta verso il servizio agente: provider/modello e prompt modificato.
    Solleva AgentiError se l'agente è spento."""
    c = configs(db).get(aid) or {}
    if not c.get("attivo", True):
        raise AgentiError(f"l'agente «{AGENTI[aid][0]}» è spento (Impostazioni → Agenti)")
    out: dict = {}
    if c.get("provider"):
        out["provider"] = provider_for_request(db, c["provider"], c.get("modello"))
    elif c.get("modello") or (providers(db).get("anthropic") or {}).get("tipo") == "chiave":
        out["provider"] = provider_for_request(db, "anthropic", c.get("modello"))     # la chiave Anthropic salvata
    if c.get("prompt"):
        out["prompt"] = c["prompt"]
    return out
