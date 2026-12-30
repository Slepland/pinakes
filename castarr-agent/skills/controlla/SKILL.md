---
name: controlla
description: Controlla i metadati degli albi di una serie a fumetti e segnala le incoerenze (numeri doppi o saltati, anni fuori posto, serie scritta in modi diversi, titoli nel campo sbagliato). Usala quando la richiesta chiede «controlla i dati».
---

Verifica anche l'edizione mancante per ogni albo. Se l'utente specifica l'edizione in «testo», proponila
per ogni id interessato con una voce autonoma in proposte: {"id":123,"campo":"edizione","valore":"Deluxe","perche":"indicazione utente"}.
Usa id e valore reali. Non limitarti alle note. Distingui edizione da editore e serie. Non estendere
un'indicazione su un solo albo alle altre uscite. Se incerta, non inventare né cancellare un'edizione.

# Controlla i metadati

Hai gli albi di una serie (id, serie, numero, titolo, edizione, anno, editore, autore, nome del file).

Cerca le incoerenze, senza web salvo dubbi veri:
- numero mancante o diverso da quello nel nome del file;
- anno chiaramente fuori sequenza;
- nome della serie scritto in modi diversi;
- titolo dell'albo che contiene numero, edizione o serie;
- edizione mischiata nel titolo o nella serie.

Per ogni problema proponi la correzione di UN campo. Non toccare ciò che è giusto. Non inventare.

Risposta finale: SOLO JSON in un blocco ```json:
{"proposte":[{"id":123,"campo":"numero","valore":"12","perche":"il file si chiama ... n. 12"}],"note":"..."}
Campi possibili: serie, numero, titolo, edizione, anno, autore, editore.
