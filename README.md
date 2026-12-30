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

## Agenti: OpenAI con abbonamento ChatGPT (Codex CLI)

**OpenAI → chiave API** rimane la modalità predefinita. **OpenAI → abbonamento (Codex)** usa invece il
login ChatGPT del servizio agenti, con i modelli e i limiti disponibili sul piano. Non usa la chiave API
salvata, nemmeno se il login scade o la quota finisce. Tutti gli agenti configurati con OpenAI seguono
la modalità scelta per quel provider.

Usa Codex solo su un'istanza privata e per richieste fidate: usa l'account di chi fa il login, non quello
dell'utente Pinakes. Per automazioni generiche OpenAI raccomanda il [login con chiave API](https://developers.openai.com/codex/auth).
Non pubblicare la porta del servizio agenti. La CLI lavora in sola lettura, senza accesso alla shell;
la ricerca passa per gli strumenti Pinakes. I prompt e le immagini fornite all'agente sono inviati a OpenAI.

Con servizio agenti nello stesso container:

1. Costruisci l'immagine privata dal checkout di Pinakes: l'immagine pubblicata include Pinakes ma non il servizio agenti.
   ```sh
   docker build -t slepland/pinakes:codex-local .
   ```
2. Nella directory del tuo Compose, crea `codex-login` con permessi `0700` e proprietario uguale a `PUID:PGID`
   di Pinakes (predefinito `1000:1000`). Attiva le due righe commentate per Codex in `docker-compose.yml`:
   `AGENT_CODEX_HOME=/home/agente/.codex` e il volume persistente `./codex-login:/home/agente/.codex`.
   Imposta `PINAKES_VERSIONE=codex-local` nel tuo `.env` e ricrea il container con `docker compose up -d`.
3. Dal server, avvia il login come lo stesso utente del worker, adattando UID e GID se diversi:
   ```sh
   docker compose exec --user 1000:1000 pinakes sh -c 'CODEX_HOME="$AGENT_CODEX_HOME" codex login --device-auth'
   ```
   Completa l'accesso nel browser seguendo le istruzioni della CLI. Se richiesto, abilita l'autenticazione
   con codice dispositivo nelle impostazioni di sicurezza di ChatGPT. Non condividere il codice né
   `codex-login/auth.json`; non copiare il login di un altro servizio.
4. In **Impostazioni → Agenti → Provider e credenziali**, scegli **OpenAI → abbonamento (Codex)**,
   poi **Salva** e **Prova**. Seleziona OpenAI negli agenti che vuoi usare. Se il modello non è disponibile
   sul tuo piano, imposta per l'agente un modello disponibile in Codex.

Per il worker separato, attiva invece le righe Codex nel Compose in `castarr-agent/` e ricostruiscilo.
Esegui il login nello stesso modo nel servizio `agente` (utente `1000:1000`, home Codex `/home/node/.codex`).
Se Grafana Cloud è configurato, cerca l'evento `codex_prova` nei log del servizio `pinakes` dopo **Prova**.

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
