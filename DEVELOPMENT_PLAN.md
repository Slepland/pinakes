# OpenAI via Codex nel servizio agenti

1. Riutilizzare il provider OpenAI e il selettore credenziali esistente: chiave API resta il default; abbonamento via Codex è esplicito e non inoltra la chiave salvata.
2. Integrare Codex CLI in `castarr-agent`: directory credenziali dedicata, login ChatGPT, sessione effimera in sandbox di sola lettura senza shell né ricerca nativa; immagini e strumenti in sola lettura esposti tramite MCP ristretto alla richiesta. Riutilizzare `llm.run`, `llm.check` e la pipeline di log del servizio senza inoltrare output diagnostico del CLI.
3. Verificare RED/GREEN, un controllo CLI locale e la compatibilità API. Documentare setup privato, test reale dopo login e verifica Loki Grafana Cloud.
