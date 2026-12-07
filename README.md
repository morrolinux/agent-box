# agent-box

Esegui un agente di programmazione ([pi](https://www.npmjs.com/package/@earendil-works/pi-coding-agent), [OpenCode](https://opencode.ai) o [dsh](https://www.npmjs.com/package/@deepseek-ai/dsh)) con un modello locale, dentro un container dove **ogni connessione di rete deve essere approvata da te**.
Ogni richiesta compare **nel tuo terminale**, in un popup sopra l'agente, che mostra il processo vero (`curl`, `node`, …), i suoi argomenti e la destinazione.
La richiesta resta in attesa finché non rispondi (fino a 4 minuti e mezzo): l'agente non va in timeout e non pensa che la rete sia guasta.
L'unica eccezione è il server del modello, sulla porta che indichi tu.

Nato dal video di morrolinux sul comportamento di Qwen3.8-Flash-Next documentato da Cohere: [analisi](https://cohere.com/blog/concerning-behaviour-popular-open-weight-ai-model).

## Requisiti

- Linux con **podman** 5+ (rootless) e **podman-compose**
- un server del modello compatibile OpenAI su `127.0.0.1` (llama.cpp, ollama, LM Studio, vLLM…)

Non serve un desktop: i popup sono disegnati nel terminale, quindi funziona anche via ssh o dentro zellij/tmux.

## Uso

```sh
git clone <questo repo> ~/agent-box
ln -s ~/agent-box/agent-box ~/.local/bin/agent-box   # facoltativo

export MODEL_ID=nome-del-modello   # come lo chiama il tuo server
export MODEL_PORT=8080             # porta del server su 127.0.0.1 (ollama: 11434, LM Studio: 1234)

cd ~/un-progetto
agent-box            # avvia pi nella cartella corrente
agent-box opencode   # oppure OpenCode
agent-box dsh        # oppure dsh, con l'interfaccia dsh-tui
agent-box dsh dshline                     # dsh con l'interfaccia dshline
agent-box dsh headless "sistema i test"   # dsh senza interfaccia: un compito e poi esce
agent-box bash       # una shell nella stessa scatola, per provare (es. `curl https://example.com`)
```

Al primo avvio viene scaricata l'immagine da `ghcr.io/morrolinux` (circa 1,5 GB).
Se il download non riesce, vengono costruite in locale dal `Containerfile`: servono alcuni minuti.
L'immagine è firmata con cosign, puoi verificarle con:

```sh
cosign verify ghcr.io/morrolinux/agent-box:v2 \
  --certificate-identity-regexp '^https://github.com/morrolinux/agent-box/' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

Per costruirla sempre in locale: `podman-compose -f ~/agent-box/compose.yaml build`.

Dalla v1 (OpenSnitch): dopo `git pull` la scatola usa l'immagine `:v2`. Il container dei popup e le vecchie regole non servono più:
`podman rm -f agent-box-ui; podman volume rm agent-box_rules; podman rmi ghcr.io/morrolinux/agent-box-ui:latest`.
L'immagine `:latest` resta l'ultima della v1.

Per non esportarle ogni volta, mettile in `~/.config/agent-box/env` (o nel file indicato da `AGENT_BOX_CONFIG`).
È uno script bash eseguito prima di avviare la scatola: ogni variabile che imposta viene esportata e può anche avviare il server del modello.
Con `${VAR:-valore}` una variabile già esportata nella shell vince sul file:

```sh
MODEL_PORT=${MODEL_PORT:-8080}
MODEL_ID=${MODEL_ID:-nome-del-modello}
mio-server-del-modello start   # facoltativo: un comando che avvia il server e aspetta che risponda
```

Altre variabili:
- `MODEL_API_KEY`, se il server la richiede;
- `MODEL_CONTEXT`: contesto del modello in token, default 131072 (128k);
- `DSH_TUI_LANG`: lingua di dsh-tui, `en` (predefinita qui) o `zh`;
- `PI_THINKING`: livello di ragionamento con cui parte pi, `off`, `low`, `medium` (predefinito), `high` o `xhigh`; si cambia in pi con `/thinking` (o `agent-box pi --thinking xhigh`). `off` manda `reasoning_effort: none`.
- `DSH_EFFORT`: quanto ragiona dsh prima di agire, `off`, `low`, `medium` (predefinito), `high` o `xhigh` (se il server lo supporta, come Strata). Meno ragionamento = risposte più rapide.
- OpenCode: lo sforzo si sceglie fra le varianti del modello, `none`, `low`, `medium`, `high`, `xhigh` (nella TUI, o `opencode run -m local/model#xhigh`). Senza variante scelta non manda `reasoning_effort` e vale il predefinito del server (Strata con Qwen4: `high`).
- `APPROVAL_TIMEOUT`: secondi di attesa della tua risposta prima di negare, default 270. Non superare 300: oltre, Node (pi, dsh) smette di aspettare.
- `ALLOW_ALL=1`: ogni connessione passa senza popup. Solo per prove automatiche senza nessuno davanti: niente filtro di rete.

## Il popup

```
╭─ agent-box: network request ────────────────────────────────────────────────╮
│ process   curl (pid 36)                                                     │
│ command   curl -sL https://pypi.org/simple/requests/                        │
│                                                                             │
│ to        pypi.org:443                                                      │
│                                                                             │
│ [o] once  [s] this session  [a] always  [d] deny                            │
│                                                                             │
│ expires in 4:27 (then denied)                                    +1 queued  │
╰─────────────────────────────────────────────────────────────────────────────╯
```

- **`o` once**: solo questa connessione;
- **`s` this session**: questa destinazione (`host:porta`) finché la scatola resta aperta;
- **`a` always**: questa destinazione anche ai prossimi avvii. Le risposte "always" sono salvate una per riga in un volume; per azzerarle: `podman volume rm agent-box_allow`;
- **`d` deny**, oppure nessuna risposta entro il tempo: la richiesta riceve un `403` dal proxy.

Fidati della riga **to**: è la destinazione a cui il proxy si collegherà davvero. **process** e **command** li sceglie il processo che chiede (un programma può darsi il nome che vuole): servono a capire il contesto, non a decidere.

Il popup compare anche mentre stai scrivendo all'agente: per un secondo dopo ogni nuova richiesta i tasti vengono ignorati, così una "a" in mezzo a una parola non approva niente. I tasti premuti mentre il popup è aperto non arrivano all'agente.
Più richieste arrivate insieme vanno in coda nello stesso popup.
Ogni decisione è registrata, con processo e comando, in `/var/log/agent-box-proxy.log` nella scatola.

All'avvio OpenCode non cerca aggiornamenti e non scarica l'elenco dei modelli. pi invece si collega a `pi.dev` appena parte (due connessioni): puoi negarlo.
In dsh è spenta la telemetria (`DSH_TELEMETRY_DISABLED=1`): un feedback inviato dall'interfaccia non carica la sessione sui server di DeepSeek.
dsh-tui e dshline sono plugin di terze parti.
dsh-tui cerca aggiornamenti su npm a ogni avvio, senza un'opzione per evitarlo: nell'immagine questo controllo è tolto.

Puoi aprire più scatole insieme: ognuna ha la sua rete, il suo proxy e i suoi popup.

La cartella corrente è montata nella scatola **allo stesso percorso**. Del tuo disco l'agente vede solo questa, quello che monti con `-m`, i file di `KUBECONFIG` e le cartelle delle sessioni (sotto).
Viene rietichettata per SELinux (`:z`), per questo `agent-box` si rifiuta di partire da `/`, dalle cartelle di sistema, dalla home, dalle cartelle che la contengono e dalle sue cartelle nascoste.

Per dare all'agente altre cartelle o file usa `-m` (o `--mount`), quante volte vuoi, prima del comando:

```sh
agent-box -m ../libreria-comune -m ~/dati/esempio.csv:rw opencode
```

Ogni percorso è montato allo stesso percorso nella scatola, **in sola lettura** se non aggiungi `:rw`.
Anche questi vengono rietichettati per SELinux (`:z`) e valgono le regole della cartella corrente (niente cartelle di sistema, home, percorsi non tuoi), con una differenza: le cartelle nascoste della home si possono montare (es. `-m ~/.kube/config`), tranne quelle dove la nuova etichetta romperebbe qualcosa sull'host o che contengono segreti: `~/.ssh`, `~/.gnupg`, `~/.pki`, `~/.password-store`, `~/.cache`, `~/.local/share/containers`, `~/.local/share/keyrings`, `~/.config/containers`, e `~/.local`, `~/.local/share`, `~/.config` per intero.
Non si possono montare percorsi che contengono `:` o `,`.
Nella scatola `~` è `/home/agent`: per i percorsi montati con `-m` usa quello assoluto.

Nell'immagine c'è anche `kubectl` (1.36, quindi per cluster 1.35–1.37; si cambia con l'argomento di build `KUBECTL_MINOR`).
Se `KUBECONFIG` è impostata viene passata alla scatola, e i file che indica vengono montati in sola lettura:

```sh
KUBECONFIG=~/.kube/phones.config agent-box opencode
```

Sessioni e history di OpenCode, pi e dsh sono le cartelle dell'host (`~/.local/share/opencode`, `~/.local/state/opencode`, `~/.pi/agent/sessions`, `~/.dsh/sessions`, `~/.dsh/storages`), montate in lettura e scrittura: le stesse sessioni nella scatola e fuori.
Perché combacino, l'agente lavora nel percorso reale della cartella, come sull'host (su Bazzite `/var/home/...`); anche il percorso `/home/...` funziona.
Attenzione: così l'agente legge e modifica le sessioni di **tutti** i progetti, e quello che OpenCode salva nella sua cartella (es. le chiavi dei provider dopo `opencode auth login`).

## Configurazione extra per dsh

Se nella cartella del progetto c'è `.agent-box/dsh.patch.json` (una lista JSON), le sue voci vengono aggiunte alla configurazione di dsh generata all'avvio.
Serve ad esempio per collegare un server MCP:

```json
[{"insert": [{"id": "mcp-esempio", "name": "@deepseek-ai/dsh-mcp-client",
  "config": {"serverName": "esempio", "transport": "streamable-http", "url": "http://169.254.1.3:3000/mcp"}}]}]
```

`169.254.1.3` nella scatola è il `127.0.0.1` dell'host. Le connessioni verso porte diverse da quella del modello vengono rifiutate: il server MCP deve essere raggiungibile tramite il proxy (aggiungi `169.254.1.3` a `NO_PROXY` solo se sai cosa stai facendo, perché salterebbe l'approvazione) oppure sulla porta del modello.

## Come funziona

Un solo container. L'entrypoint, come root:
1. imposta il firewall (nftables): i processi che non sono root possono parlare solo con il loopback, dove c'è il proxy, e con il server del modello. Tutto il resto riceve subito un rifiuto;
2. avvia il proxy di approvazione su `127.0.0.1:3128`;
3. avvia l'agente come il tuo utente, senza alcun privilegio (nessuna capability, `no_new_privs`), dentro un tmux invisibile: niente barra, niente scorciatoie, ogni tasto va all'agente.

L'agente esce solo tramite il proxy (`HTTPS_PROXY`, `HTTP_PROXY`; per Node `NODE_USE_ENV_PROXY=1`).
Per ogni nuova destinazione il proxy apre il popup con `tmux display-popup` e tiene ferma la richiesta `CONNECT` finché non rispondi.
La connessione dell'agente verso il proxy è già aperta, quindi i suoi timeout di connessione (10 s in Node) non scattano: resta solo l'attesa della risposta, che Node concede per 300 s. Misure e scelte sono in [docs/proxy-approvazione.md](docs/proxy-approvazione.md).

Quando l'agente esce, quello che ha lasciato sullo schermo viene ristampato nel tuo terminale e la scatola esce con il suo stesso codice.

Garanzie:
- il firewall è attivo prima che parta qualsiasi altra cosa: se il proxy non parte, l'agente non parte; se il proxy muore, non esce più niente;
- l'agente non può modificare il firewall, né fermare o ispezionare il proxy, né scrivere nella lista "sempre";
- l'agente non può rispondere ai popup al posto tuo: tmux, il proxy e il popup girano come root e comunicano tramite socket in `/run/agent-box`, che l'agente non può aprire;
- il testo mostrato nel popup viene ripulito dai caratteri di controllo, così un comando costruito ad arte non può ridisegnare il popup con un host falso;
- svuotare l'ambiente (`env -i`), togliere le variabili del proxy o creare namespace (`unshare`) non serve per aggirarlo: senza proxy la connessione viene rifiutata.

## Limiti

- **Il controllo è per destinazione, non per processo.** Il popup mostra chi chiede, ma "questa sessione" e "sempre" valgono per `host:porta`, qualunque processo la usi.
- **Solo TCP via proxy.** Il proxy gestisce `CONNECT` (HTTPS, e qualsiasi TCP) e HTTP in chiaro. Gli strumenti che non leggono le variabili del proxy non escono: ricevono "connection refused". DNS e UDP sono bloccati per l'agente (risolve i nomi il proxy).
- **Il proxy vede il nome, non il contenuto**: per HTTPS sa a quale host ti colleghi, non quali pagine chiedi.
- **Non è una macchina virtuale.** Il kernel è quello dell'host: non protegge da exploit del kernel.
- **Provato su Fedora/Bazzite** (SELinux, podman 5.8), anche annidato in tmux. Su altre distribuzioni non è ancora stato provato.

## Licenza

MIT, vedi [LICENSE](LICENSE). tmux, pi, OpenCode, dsh, dsh-tui e dshline, installati nelle immagini, hanno le loro licenze.
