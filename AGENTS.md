# Istruzioni per Codex

Per il lavoro in questo repository, consulta [CLAUDE.md](CLAUDE.md) per la struttura del progetto, i comandi e le convenzioni condivise. Il [README](README.md) descrive l’installazione, l’uso e i test del server MCP.

## Privilegi su Windows

- Esegui build, test e operazioni su file e cartelle con il token utente standard. Evita shell elevate, `RunAs` e processi amministratore anche per cache, temporanei e output di build.
- Se la sessione è elevata, usa un contesto non elevato oppure segnala il blocco. In caso di accesso negato, evita di riprovare come amministratore.
- Preferisci cache disattivate o cartelle scrivibili dall’utente e mantieni le ACL ereditate. L’autorizzazione del sandbox di Codex non equivale all’elevazione di Windows.
