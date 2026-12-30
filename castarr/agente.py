"""Il servizio agente (castarr-agent): un modello con soli strumenti in lettura (ricerca web, lettura di pagine).

Fa la chat di aiuto, gli universi, «Riconosci», le azioni sui fumetti e i file non agganciati. Non cerca film né serie da procurare:
tutto quello che è ricerca di filmati sta fuori da Pinakes, nei plugin (issue #33).

Interruttore in Impostazioni → Agenti → Servizio agente (agente.attivo).
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request


def _body(settings, aid: str, body: dict) -> bytes:
    """La richiesta per il servizio agente, con provider, modello e prompt scelti in Impostazioni → Agenti (issue #31)."""
    from castarr import agenti
    from castarr.db import Database
    try:
        with Database(settings.database) as db:
            extra = agenti.extra(db, aid)
    except agenti.AgentiError as e:
        raise RuntimeError(str(e)) from e
    return json.dumps({**body, **extra}).encode()


DOVE = "Impostazioni → Agenti → Servizio agente"
LOCALE = "http://127.0.0.1:8799"          # l'agente nello stesso container (docker/entrypoint.sh)


def interno() -> bool:
    """L'agente è nello stesso container (docker/entrypoint.sh): indirizzo e chiave li mette il sistema (issue #63)."""
    import os
    return bool(os.environ.get("AGENT_API_KEY")) and os.path.exists("/opt/agente/service.py")


def conf(settings) -> dict:
    """Il servizio agente: attivo, url e chiave. Con l'agente dentro il container (issue #51, #63) indirizzo e chiave
    sono quelli del sistema, anche se nelle impostazioni ne era rimasto uno di prima, ed è acceso se non l'hai spento.
    La chiave la genera l'entrypoint a ogni avvio e non si scrive da nessuna parte. Con l'agente in un altro container
    indirizzo e chiave sono quelli del pannello."""
    import os
    a = dict(getattr(settings, "agente", None) or {})
    if interno():
        a.update(url=LOCALE, chiave=os.environ["AGENT_API_KEY"])
        a.setdefault("attivo", True)
    return a


def problema(settings) -> str | None:
    """Cosa manca perché l'agente funzioni (None = pronto). Lo stesso controllo vale per la prova e per l'uso."""
    a = conf(settings)
    if not a.get("url"):
        return f"manca l'indirizzo del servizio agente ({DOVE})"
    if not a.get("chiave"):
        return f"manca la chiave del servizio agente ({DOVE})"
    if not a.get("attivo"):
        return f"il servizio agente è spento: accendilo in {DOVE}"
    return None


def attivo(settings) -> bool:
    return problema(settings) is None


def _pronto(settings) -> dict:
    p = problema(settings)
    if p:
        raise RuntimeError(f"agente non pronto: {p}")
    return conf(settings)


def prova_servizio(settings) -> dict:
    """La prova del pannello: stesso controllo dell'uso reale, poi una chiamata con la chiave."""
    p = problema(settings)
    if p:
        return {"ok": False, "messaggio": p}
    a = conf(settings)
    req = urllib.request.Request(a["url"].rstrip("/") + "/prompt/chat", headers={"X-Api-Key": a["chiave"]})
    try:
        json.load(urllib.request.urlopen(req, timeout=15))
    except urllib.error.HTTPError as e:
        if e.code == 401:
            return {"ok": False, "messaggio": f"il servizio risponde ma la chiave non è quella giusta ({DOVE})"}
        return {"ok": False, "messaggio": f"il servizio risponde con l'errore {e.code} (è aggiornato?)"}
    except (urllib.error.URLError, OSError, ValueError) as e:
        return {"ok": False, "messaggio": f"servizio agente non raggiungibile a {a['url']}: {getattr(e, 'reason', e)}"}
    return {"ok": True, "messaggio": f"servizio agente pronto ({a['url']})"}


def riconosci(settings, richiesta: dict) -> dict:
    """Fumetti e libri: chiede all'agente di riconoscere un file dalle prime pagine.
    richiesta: {"tipo": fumetto|libro, "file", "cartella", "attuali", "pagine": [jpeg base64], "testo"}.
    Ritorna la proposta ({serie, numero, titolo, autore, editore, anno, lingua, trama, sicurezza, note})."""
    a = _pronto(settings)
    req = urllib.request.Request(
        a["url"].rstrip("/") + "/riconosci", data=_body(settings, "riconosci", richiesta),
        headers={"X-Api-Key": a["chiave"], "Content-Type": "application/json"})
    try:
        res = json.load(urllib.request.urlopen(req, timeout=int(a.get("timeout", 300))))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"agente: errore {e.code}") from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise RuntimeError(f"agente: {e}") from e
    if res.get("errore"):
        raise RuntimeError(f"agente: {res['errore']}")
    return res


def universo_dialogo(settings, nome: str, ordine: str | None, messaggi: list, bozza: dict | None) -> dict:
    """Un passo della conversazione per costruire un universo: {"risposta", "bozza" | None}."""
    a = _pronto(settings)
    req = urllib.request.Request(
        a["url"].rstrip("/") + "/universo/dialogo",
        data=_body(settings, "universo_dialogo", {"nome": nome, "ordine": ordine, "messaggi": messaggi, "bozza": bozza}),
        headers={"X-Api-Key": a["chiave"], "Content-Type": "application/json"})
    try:
        res = json.load(urllib.request.urlopen(req, timeout=1000))
    except urllib.error.HTTPError as e:
        try:
            msg = json.load(e).get("errore")
        except Exception:  # noqa: BLE001
            msg = None
        raise RuntimeError(msg or f"agente: errore {e.code}") from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise RuntimeError(f"agente: {e}") from e
    if res.get("errore"):
        raise RuntimeError(f"agente: {res['errore']}")
    return res


def chat(settings, messaggi: list, contesto: dict) -> dict:
    """Chat di aiuto: {"risposta", "azioni": [{nome, valore, perche}]}."""
    a = _pronto(settings)
    req = urllib.request.Request(
        a["url"].rstrip("/") + "/chat", data=_body(settings, "chat", {"messaggi": messaggi, "contesto": contesto}),
        headers={"X-Api-Key": a["chiave"], "Content-Type": "application/json"})
    try:
        res = json.load(urllib.request.urlopen(req, timeout=300))
    except urllib.error.HTTPError as e:
        try:
            msg = json.load(e).get("errore")
        except Exception:  # noqa: BLE001
            msg = None
        raise RuntimeError(msg or f"agente: errore {e.code}") from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise RuntimeError(f"agente: {e}") from e
    if res.get("errore"):
        raise RuntimeError(f"agente: {res['errore']}")
    return res


def _get(settings, path: str, timeout: int = 30) -> dict:
    a = _pronto(settings)
    req = urllib.request.Request(a["url"].rstrip("/") + path, headers={"X-Api-Key": a["chiave"]})
    try:
        return json.load(urllib.request.urlopen(req, timeout=timeout))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"agente: errore {e.code}") from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise RuntimeError(f"agente non raggiungibile: {e}") from e


def prompt_predefinito(settings, aid: str) -> dict:
    """Il prompt predefinito di un agente (dal servizio): {"testo", "variabili"}."""
    return _get(settings, "/prompt/" + aid)


def prova_provider(settings, provider: dict) -> dict:
    """Prova una credenziale con una chiamata minima al provider, attraverso il servizio agente."""
    p = problema(settings)
    if p:
        return {"stato": "errore", "messaggio": p}
    a = conf(settings)
    req = urllib.request.Request(a["url"].rstrip("/") + "/prova", data=json.dumps({"provider": provider}).encode(),
                                 headers={"X-Api-Key": a["chiave"], "Content-Type": "application/json"})
    try:
        res = json.load(urllib.request.urlopen(req, timeout=120))
    except urllib.error.HTTPError as e:
        res = {"stato": "errore", "messaggio": f"servizio agente: errore {e.code} (è aggiornato?)"}
    except (urllib.error.URLError, OSError, ValueError) as e:
        res = {"stato": "non_raggiungibile", "messaggio": f"servizio agente non raggiungibile: {e}"}
    if provider.get("nome") == "openai" and provider.get("tipo") == "abbonamento":
        from castarr.agenti import STATI
        stato = res.get("stato")
        stato = stato if isinstance(stato, str) and stato in STATI else "errore"
        print(json.dumps({"evento": "codex_prova", "esito": stato}) + "\n", end="", flush=True)
    return res


def fumetti(settings, azione: str, dati: dict) -> dict:
    """Azioni sulle serie a fumetti (issue #36): edizione, completa, ordine, controlla. Ritorna il JSON della skill."""
    a = _pronto(settings)
    req = urllib.request.Request(a["url"].rstrip("/") + "/fumetti", data=_body(settings, "fumetti", {**dati, "azione": azione}),
                                 headers={"X-Api-Key": a["chiave"], "Content-Type": "application/json"})
    try:
        res = json.load(urllib.request.urlopen(req, timeout=700))
    except urllib.error.HTTPError as e:
        try:
            msg = json.load(e).get("errore")
        except Exception:  # noqa: BLE001
            msg = None
        raise RuntimeError(msg or f"agente: errore {e.code}") from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise RuntimeError(f"agente: {e}") from e
    if res.get("errore"):
        raise RuntimeError(f"agente: {res['errore']}")
    return res


def sciolti(settings, dati: dict) -> dict:
    """File non agganciati di una serie (issue #80): {"spiegazione", "file": [{file, azione, episodio, serie, perche}]}."""
    a = _pronto(settings)
    req = urllib.request.Request(a["url"].rstrip("/") + "/sciolti", data=_body(settings, "sciolti", dati),
                                 headers={"X-Api-Key": a["chiave"], "Content-Type": "application/json"})
    try:
        res = json.load(urllib.request.urlopen(req, timeout=700))
    except urllib.error.HTTPError as e:
        try:
            msg = json.load(e).get("errore")
        except Exception:  # noqa: BLE001
            msg = None
        raise RuntimeError(msg or f"agente: errore {e.code}") from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise RuntimeError(f"agente: {e}") from e
    if res.get("errore"):
        raise RuntimeError(f"agente: {res['errore']}")
    return res


def riconcilia(settings, dati: dict) -> dict:
    """Le dimensioni delle stagioni su disco di una serie: {"spiegazione", "dimensioni": {"1": 14, ...}, "assolute": {file: n}}."""
    a = _pronto(settings)
    req = urllib.request.Request(a["url"].rstrip("/") + "/riconcilia", data=_body(settings, "riconcilia", dati),
                                 headers={"X-Api-Key": a["chiave"], "Content-Type": "application/json"})
    try:
        res = json.load(urllib.request.urlopen(req, timeout=900))
    except urllib.error.HTTPError as e:
        try:
            msg = json.load(e).get("errore")
        except Exception:  # noqa: BLE001
            msg = None
        raise RuntimeError(msg or f"agente: errore {e.code}") from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise RuntimeError(f"agente: {e}") from e
    if res.get("errore"):
        raise RuntimeError(f"agente: {res['errore']}")
    return res


def plugin(settings, skill: dict, dati: dict, timeout: int = 700) -> dict:
    """Una richiesta di un plugin con la sua skill: skill={"nome", "testo"} (il testo di SKILL.md, portato dal plugin),
    dati: il JSON da dare all'agente. Ritorna il JSON che la skill chiede. L'agente ha solo gli strumenti in lettura
    (ricerca web e lettura di pagine): quello che propone lo controlla e lo applica il plugin."""
    a = _pronto(settings)
    req = urllib.request.Request(a["url"].rstrip("/") + "/plugin", data=_body(settings, "plugin", {"skill": skill, "dati": dati}),
                                 headers={"X-Api-Key": a["chiave"], "Content-Type": "application/json"})
    try:
        res = json.load(urllib.request.urlopen(req, timeout=timeout))
    except urllib.error.HTTPError as e:
        try:
            msg = json.load(e).get("errore")
        except Exception:  # noqa: BLE001
            msg = None
        raise RuntimeError(msg or f"agente: errore {e.code}{' (è aggiornato?)' if e.code == 404 else ''}") from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise RuntimeError(f"agente: {e}") from e
    if res.get("errore"):
        raise RuntimeError(f"agente: {res['errore']}")
    return res
