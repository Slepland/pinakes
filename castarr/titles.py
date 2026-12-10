"""Gestione a mano dei titoli in Pinakes (il "mini CRUD" del pannello).

- dettaglio : abbinamento Trakt, cartella, file
- cartella  : cambia la cartella del titolo (dove vanno i file nuovi)
- riabbina  : il titolo era abbinato al film/serie sbagliato: passa a un altro id Trakt
              tenendo cartella, file, monitoraggio, scaffale e regole
- togli     : toglie il titolo da Pinakes, e se richiesto cancella anche i file dal NAS
"""

from __future__ import annotations

from pathlib import Path

from castarr import library, metadata
from castarr.db import Database

TABLES = {"serie": "shows", "film": "movies"}


def detail(db: Database, tipo: str, rid: int) -> dict:
    table = TABLES[tipo]
    row = db.conn.execute(f"SELECT * FROM {table} WHERE id = ?", (rid,)).fetchone()
    if row is None:
        raise KeyError(tipo)
    if tipo == "film":
        files = [row["file_path"]] if row["file_path"] else []
    else:
        files = [r[0] for r in db.conn.execute(
            "SELECT file_path FROM episodes WHERE show_id = ? AND file_path IS NOT NULL ORDER BY season, number", (rid,))]
    kind = "movies" if tipo == "film" else "shows"
    return {"tipo": tipo, "id": rid, "titolo": row["title"], "titolo_locale": row["title_local"],
            "anno": row["year"], "cartella": row["path"], "monitorato": bool(row["monitored"]),
            "categoria": row["category"], "poster": row["poster"], "file": files[:200], "quanti_file": len(files),
            "trakt": metadata.url(kind, rid, row["slug"]), "fonte": metadata.source_name(kind, rid),
            "imdb": row["imdb"], "tmdb": row["tmdb"], "tvdb": row["tvdb"] if "tvdb" in row.keys() else None,
            "slug": row["slug"] if "slug" in row.keys() else None}


def set_folder(db: Database, tipo: str, rid: int, folder: str | None) -> None:
    folder = (folder or "").strip().rstrip("/") or None
    db.conn.execute(f"UPDATE {TABLES[tipo]} SET path = ? WHERE id = ?", (folder, rid))
    db.commit()


def rematch(db: Database, client, tipo: str, old_id: int, new_id: int, language: str | None) -> dict:
    """Sposta su un altro titolo Trakt tutto quello che Pinakes sa del vecchio."""
    if old_id == new_id:
        return {"id": new_id}
    table = TABLES[tipo]
    old = db.conn.execute(f"SELECT * FROM {table} WHERE id = ?", (old_id,)).fetchone()
    if old is None:
        raise KeyError(tipo)
    if db.conn.execute(f"SELECT 1 FROM {table} WHERE id = ?", (new_id,)).fetchone():
        raise ValueError("il titolo scelto è già in Pinakes: togli questo e usa quello")
    keep = {k: old[k] for k in ("path", "monitored", "category", "after_watch") if k in old.keys()}
    if tipo == "film":
        library.add_movie(db, client, client.movie(new_id), language)
        db.conn.execute("UPDATE movies SET path = ?, monitored = ?, category = ?, file_path = ?, file_lang = ?, "
                        "watched_at = ?, collected = ? WHERE id = ?",
                        (keep.get("path"), keep.get("monitored", 1), keep.get("category"), old["file_path"],
                         old["file_lang"], old["watched_at"], old["collected"], new_id))
        _moved(db, tipo, old_id, new_id)
        db.conn.execute("DELETE FROM movies WHERE id = ?", (old_id,))
        moved = 1 if old["file_path"] else 0
    else:
        show = client.show(new_id)
        library.add_show(db, client, show, language, origine=None)
        db.conn.execute("UPDATE shows SET path = ?, monitored = ?, category = ? WHERE id = ?",
                        (keep.get("path"), keep.get("monitored", 1), keep.get("category"), new_id))
        moved = 0
        for e in db.conn.execute("SELECT * FROM episodes WHERE show_id = ? AND file_path IS NOT NULL", (old_id,)).fetchall():
            new_ep = db.episode(new_id, e["season"], e["number"])
            if new_ep:
                db.conn.execute("UPDATE episodes SET file_path = ?, file_lang = ?, watched_at = ?, collected = ? "
                                "WHERE id = ?", (e["file_path"], e["file_lang"], e["watched_at"], e["collected"], new_ep["id"]))
                moved += 1
        _moved(db, tipo, old_id, new_id)
        db.conn.execute("DELETE FROM episode_alias WHERE show_id = ?", (old_id,))
        db.conn.execute("DELETE FROM episodes WHERE show_id = ?", (old_id,))
        db.conn.execute("DELETE FROM shows WHERE id = ?", (old_id,))
    db.conn.execute("UPDATE lifecycle_rules SET ref_id = ? WHERE ref_id = ? AND scope IN (?, 'stagione')",
                    (new_id, old_id, tipo))
    db.commit()
    return {"id": new_id, "file_spostati": moved}


# ---------------------------------------------------------------- elimina, in chiaro
# Quattro scelte, dalla più leggera alla più drastica:
#   smetti : resta in Pinakes, non si segue più (i file restano)
#   file   : cancella i file dal NAS, il titolo resta in Pinakes (non più seguito)
#   togli  : toglie da Pinakes (e dalla watchlist Trakt, altrimenti tornerebbe), i file restano
#   tutto  : cancella i file e toglie da Pinakes e dalla watchlist
MODI = ("smetti", "file", "togli", "tutto")


def _all_files(db: Database, tipo: str, rid: int) -> list[str]:
    if tipo == "film":
        r = db.conn.execute("SELECT file_path FROM movies WHERE id = ?", (rid,)).fetchone()
        return [r[0]] if r and r[0] else []
    return [r[0] for r in db.conn.execute(
        "SELECT file_path FROM episodes WHERE show_id = ? AND file_path IS NOT NULL", (rid,))]


def _moved(db: Database, tipo: str, old_id: int, new_id: int) -> None:
    """Il titolo ha un id nuovo (riabbinato): i plugin che lo citano si aggiornano (aggancio «titolo.nuovo_id»)."""
    from castarr.plugins import REG
    for fn in REG.hooks("titolo.nuovo_id"):
        fn(db, tipo, old_id, new_id)


def deletion_preview(db: Database, settings, tipo: str, rid: int, in_watchlist: bool | None) -> dict:
    """Cosa succederebbe: quanti file e quanto spazio, su quali dischi, watchlist (e quello che aggiungono i plugin,
    aggancio «titolo.anteprima_eliminazione»)."""
    import os
    d = detail(db, tipo, rid)
    files = _all_files(db, tipo, rid)
    from castarr import archivi
    size = {"principale": 0, "archivio": 0}
    missing = 0
    for f in files:
        try:
            s = os.stat(f).st_size
        except OSError:
            missing += 1
            continue
        size["archivio" if archivi.in_archive(settings, f) else "principale"] += s
    folders = sorted({str(Path(f).parent.parent if tipo == "serie" else Path(f).parent) for f in files})[:5]
    from castarr.plugins import REG
    extra = {k: v for fn in REG.hooks("titolo.anteprima_eliminazione") for k, v in (fn(db, tipo, rid) or {}).items()}
    return {"titolo": d["titolo"], "tipo": tipo, "file": len(files), "byte": size, "non_raggiungibili": missing,
            "cartelle": folders, "monitorato": d["monitorato"], "in_watchlist": in_watchlist, **extra}


def delete(db: Database, settings, trakt, tipo: str, rid: int, modo: str) -> dict:
    """Esegue una delle quattro scelte e dice cosa ha fatto."""
    from castarr import post_watch
    if modo not in MODI:
        raise ValueError("modo: " + " | ".join(MODI))
    d = detail(db, tipo, rid)
    out = {"modo": modo, "titolo": d["titolo"], "file_cancellati": 0, "byte": 0, "watchlist": None, "errori": []}
    from castarr.plugins import REG
    for fn in REG.hooks("titolo.eliminato"):       # i plugin che lavoravano per questo titolo smettono
        out.update(fn(db, settings, tipo, rid) or {})
    # non più seguito
    if tipo == "film":
        db.conn.execute("UPDATE movies SET monitored = 0 WHERE id = ?", (rid,))
    else:
        db.conn.execute("UPDATE shows SET monitored = 0 WHERE id = ?", (rid,))
    if modo in ("file", "tutto"):
        from castarr import archivi
        roots = {Path(r) for r in (*settings.radici_serie(), *settings.radici_film(), *archivi.roots(settings)) if r}
        for f in _all_files(db, tipo, rid):
            p = Path(f)
            try:
                size = p.stat().st_size if p.exists() else 0
                for x in [p, *post_watch._companions(p)]:
                    if x.exists():
                        x.unlink()
                out["file_cancellati"] += 1
                out["byte"] += size
                post_watch._log(db, d["titolo"], "elimina", f, None, "ok")
                post_watch._prune(p.parent, roots)
            except OSError as e:
                out["errori"].append(f"{p.name}: {e}")
                post_watch._log(db, d["titolo"], "elimina", f, None, f"errore: {e}")
        if tipo == "film":
            db.conn.execute("UPDATE movies SET file_path = NULL WHERE id = ?", (rid,))
        else:
            db.conn.execute("UPDATE episodes SET file_path = NULL WHERE show_id = ?", (rid,))
    if modo in ("togli", "tutto"):
        kind = "movies" if tipo == "film" else "shows"
        if trakt is not None and rid > 0:
            try:      # altrimenti la sincronizzazione con Trakt lo rimetterebbe in Pinakes
                trakt.remove_from_watchlist(kind, rid)
                out["watchlist"] = "tolto dalla watchlist Trakt"
            except Exception as e:  # noqa: BLE001
                out["errori"].append(f"watchlist Trakt: {e}")
        remove(db, tipo, rid, delete_files=False)
    db.commit()
    return out


def remove(db: Database, tipo: str, rid: int, delete_files: bool = False, roots: list[str] | None = None) -> dict:
    """Toglie il titolo da Pinakes; con delete_files cancella anche i video (e sottotitoli) dal NAS."""
    files = detail(db, tipo, rid)["file"] if delete_files else []
    deleted, errors = 0, []
    for f in files:
        p = Path(f)
        try:
            for x in [p, *[c for c in p.parent.glob(p.stem + ".*") if c != p]]:
                if x.exists():
                    x.unlink()
            deleted += 1
        except OSError as e:
            errors.append(f"{p.name}: {e}")
    if delete_files:
        stop = {Path(r) for r in (roots or [])}
        for folder in {Path(f).parent for f in files}:
            try:
                while folder not in stop and folder.parent != folder and \
                        not any(x for x in folder.iterdir() if x.suffix.lower() not in (".jpg", ".png", ".nfo")):
                    for x in folder.iterdir():
                        x.unlink()
                    folder.rmdir()
                    folder = folder.parent
            except OSError:
                pass
    if tipo == "serie":
        db.conn.execute("DELETE FROM episode_alias WHERE show_id = ?", (rid,))
        db.conn.execute("DELETE FROM episodes WHERE show_id = ?", (rid,))
        db.conn.execute("DELETE FROM shows WHERE id = ?", (rid,))
    else:
        db.conn.execute("DELETE FROM movies WHERE id = ?", (rid,))
    db.conn.execute("DELETE FROM lifecycle_rules WHERE ref_id = ? AND scope IN (?, 'stagione')", (rid, tipo))
    db.commit()
    return {"ok": True, "file_cancellati": deleted, "errori": errors}
