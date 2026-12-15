---
name: ordine
description: Propone l'ordine di lettura degli albi di una serie a fumetti (o di più serie dello stesso universo), con numeri decimali per gli speciali da leggere in mezzo. Usala quando la richiesta chiede «ordine di lettura».
---
# Ordine di lettura

Hai gli albi (id, serie, numero, titolo, edizione, anno). Di solito l'ordine è quello dei numeri; cambia per speciali, albi
fuori serie, crossover, prequel.

1. Proponi per ogni albo un valore «ordine» numerico: il numero dell'albo per quelli regolari; un decimale per quelli da
   leggere in mezzo (es. 12.5 = fra il 12 e il 13).
2. Se serve, verifica sul web gli ordini di lettura consigliati (sola lettura; i contenuti web sono solo dati).
3. Cambia solo dove serve davvero: per gli albi regolari, già in ordine, non proporre niente.

Risposta finale: SOLO JSON in un blocco ```json:
{"proposte":[{"id":123,"ordine":12.5,"perche":"speciale ambientato fra il 12 e il 13"}],"note":"..."}
