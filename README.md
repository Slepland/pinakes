# Pinakes

*A self-hosted library manager for films, TV series, comics and books, with a player in the web panel. The interface is
in Italian.*

Pinakes è il gestore della tua libreria di film, serie TV, fumetti e libri, con un player nel pannello web: sa cosa
hai, cosa manca e quando esce la prossima puntata, rinomina e ordina i file, li converte nel formato giusto per i tuoi
dispositivi, tiene le lingue che vuoi e toglie le altre. Gira in un solo container Docker.

Immagine: [`slepland/pinakes`](https://hub.docker.com/r/slepland/pinakes) (linux/amd64 e linux/arm64). Versione 0.1.0.

## Avvertenza (leggila)

Pinakes serve a organizzare una raccolta di film, serie, fumetti e libri di cui possiedi i diritti, o che non sono
protetti dal diritto d'autore. **Sei l'unico responsabile di cosa cerchi, aggiungi e condividi con Pinakes e del
rispetto delle leggi del tuo paese.** Pinakes non contiene né distribuisce contenuti e **non include fonti**. Al primo
avvio il pannello chiede di accettare queste condizioni.

Il programma è distribuito **senza alcuna garanzia**, nei termini della licenza GPL-3.0 (vedi «Licenza»).

## Cosa serve

- Un computer sempre acceso con Docker (Linux, o Windows/Mac con Docker Desktop).
- La tua libreria in una cartella (per esempio con dentro `Serie/` e `Film/`, o le cartelle che hai già).
- Facoltativo: un account Trakt (per watchlist, visti e calendario), oppure le chiavi gratuite di TMDB o TheTVDB.

## Installazione

1. Scarica `docker-compose.yml`, `.env.example` e `castarr.yaml` da questo repository in una cartella, per esempio
   `~/pinakes`.
2. Copia `.env.example` in `.env` e metti i percorsi giusti (`MEDIA_DIR` è la cartella della libreria).
3. Avvia:
   ```sh
   docker compose up -d
   ```
4. Apri `http://IP-DEL-COMPUTER:8787`: crea il tuo utente, scegli lingua e fuso orario e segui la procedura guidata.
   Il primo utente si crea solo dalla rete di casa.

Senza compose:

```sh
docker run -d --name pinakes -p 8787:8787 \
  -v ./config:/config -v /percorso/della/libreria:/media \
  --restart unless-stopped slepland/pinakes:latest
```

## Aggiornare

```sh
docker compose pull && docker compose up -d
```

Database, backup e impostazioni restano nella cartella `config/`. Ogni giorno Pinakes copia il database in
`config/backup/` (tiene gli ultimi 7); da Impostazioni → Generale puoi fare un backup subito, ripristinarlo ed
esportare libreria e scelte per un altro computer.

## Cosa fa

- **Libreria**: riconosce le cartelle «Titolo (Anno)» e i file di serie e film, li abbina ai dati di Trakt, TMDB o
  TheTVDB; quello che non riconosce finisce in «Da abbinare».
- **Guardare**: film ed episodi si guardano dal pannello su qualunque browser; se il dispositivo non legge il formato,
  Pinakes lo converte al volo. I visti valgono per ogni utente e, se colleghi Trakt, finiscono anche lì.
- **Fumetti e libri**: una categoria di tipo Fumetti o Libri cataloga cbz, cbr, pdf ed epub, riconosce serie e
  numeri e ha un lettore nel pannello.
- **Calendario** delle uscite, esportabile o collegato a Google Calendar.
- **Regole** per catalogo: conversione, lingue da tenere, cosa fare dopo la visione.
- **Cartelle di rete** (NFS, SMB) montate da Pinakes stesso, senza montarle sul computer.

## Plugin

Pinakes da solo gestisce la libreria. Altre funzioni arrivano con i plugin, che si installano dal pannello
(Impostazioni → Plugin, con l'indirizzo GitHub del plugin) e tengono i loro file in `config/dati/<id>`. I plugin girano
dentro Pinakes con i suoi permessi: installa solo quelli di cui ti fidi. Il contratto per scriverne uno è in
`castarr/plugins.py`.

## Licenza

Copyright © gli autori di Pinakes.

Pinakes è software libero: puoi ridistribuirlo e/o modificarlo nei termini della GNU General Public License versione 3,
pubblicata dalla Free Software Foundation. È distribuito nella speranza che sia utile, ma **senza alcuna garanzia**,
nemmeno quella implicita di commerciabilità o di idoneità a uno scopo particolare. Il testo completo è nel file
[LICENSE](LICENSE).

Terze parti, con le loro licenze (nella cartella `castarr/web/vendor/`): Tabler e Tabler Icons (MIT), i font
Bricolage Grotesque e Instrument Sans (SIL Open Font License). L'immagine contiene anche ffmpeg e KCC (Kindle Comic
Converter), con le loro licenze.

Dati di film e serie da Trakt, TMDB e TheTVDB. Questo prodotto usa le API di TMDB e TheTVDB ma non è approvato né
certificato da loro.
