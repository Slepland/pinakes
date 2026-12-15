---
name: descrivi
description: Dice in due o tre frasi cos'è una serie a fumetti (genere, autori, editore, anno, in corso o conclusa) partendo dal nome e dai file trovati in un gruppo. Usala quando la richiesta chiede «descrivi la serie» o «cos'è questa serie».
---
# Descrivi una serie

Hai il nome di una serie a fumetti, i nomi dei file che ne escono in un gruppo (campo `albi`: numero, titolo, nome del file) e, se c'è, la didascalia del post.

Scrivi in italiano, in 2 o 3 frasi, cos'è: genere, di cosa parla senza svelare la fine, autori, editore, anno di inizio, se è in corso o conclusa. Se è un'edizione speciale o un'antologia, dillo.

Cerca sul web solo se il nome non ti basta (ComicVine, Wikipedia, sito dell'editore). Non inventare: se non sei sicuro di quale serie sia, scrivi quello che si capisce dai file e metti `"sicurezza":"bassa"`.

Risposta finale: SOLO JSON in un blocco ```json:
{"descrizione":"...","editore":"...","anno":2019,"autori":"...","sicurezza":"alta|media|bassa"}
Lascia fuori i campi che non sai.
