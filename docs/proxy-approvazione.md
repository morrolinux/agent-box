# Nota: proxy che trattiene le richieste in attesa di approvazione

Stato: scritta il 2026-12-05. **Implementata il 2026-12-06** e rilasciata come v2 (immagine `:v2`)
(proxy in `box/proxy.py`, popup in `box/prompt.py`, tmux in `box/tmux.conf`, `entrypoint.sh`).
Differenza dal progetto qui sotto: proxy, popup e tmux girano come root del container invece che
come un utente `boxui` dedicato (l'agente è comunque un altro uid, senza capability e con
`no_new_privs`), ed è stata aggiunta la risposta "questa sessione".

## Il problema

Oggi OpenSnitch trattiene il SYN della connessione finché non rispondi al popup.
Ma il cronometro dell'agente parte prima, e se approvi tardi la richiesta è già fallita:
l'agente vede un "errore di rete" e spesso non riprova.

Misurato con il SYN scartato (namespace di rete con `nft ... drop`, script in `proxy-test/`):

| Runtime | Agenti | Si arrende dopo | Errore |
|---|---|---|---|
| Node 24 (`fetch`/undici) | pi, dsh | **10 s** | `UND_ERR_CONNECT_TIMEOUT` (connectTimeout di undici) |
| Bun 1.4 | opencode (binario Bun) | ~135 s | i tentativi SYN del kernel (`tcp_syn_retries=6`) |

Allungare il timeout del popup non serve: per Node il limite è di 10 s, dentro l'agente.
Nemmeno congelare il processo (SIGSTOP, cgroup freezer, seccomp su `connect()`) serve:
l'orologio monotono va avanti, e alla ripresa il timer dell'agente è già scaduto.

## L'idea

Un proxy HTTP esplicito dentro la scatola. L'agente si collega al proxy, che risponde
subito, e manda `CONNECT host:443`. Il proxy non risponde a quel `CONNECT` finché la
connessione non è approvata. Il connect timeout di Node è già soddisfatto (il TCP verso
il proxy è aperto) e resta solo l'attesa della risposta, che ha un limite molto più alto.

Misurato con `proxy-test/holdproxy.py`, che trattiene il `CONNECT` per N secondi:

| Attesa | Node 24 (`NODE_USE_ENV_PROXY=1`) | Bun 1.4 (`HTTPS_PROXY`) |
|---|---|---|
| 60 s | OK | OK |
| 200 s | OK | OK |
| 320 s | **FAIL a 300 s** (`UND_ERR_HEADERS_TIMEOUT`) | OK |

Dentro l'immagine `ghcr.io/morrolinux/agent-box:latest`, con un'attesa di 15 s, passano
Node v22.23.1 (con l'avviso "EnvHttpProxyAgent is experimental") e curl.

**Quindi avresti ~5 minuti per rispondere invece di 10 s.** Il limite reale è il
`headersTimeout` di undici (300 s), per pi e dsh.

## Come implementarlo in agent-box

### 1. Il proxy

- Gira nel container `agent`, avviato dall'entrypoint **prima** di `setpriv`.
  Non deve girare come l'utente dell'agente, che altrimenti potrebbe ucciderlo o
  riconfigurarlo. Usa root, che ha già `SYS_PTRACE`, o meglio un utente dedicato.
- Ascolta su `127.0.0.1:3128`.
- Gestisce `CONNECT host:port` (HTTPS) e le richieste HTTP in chiaro con URI assoluto
  (`GET http://...`), perché `HTTP_PROXY` serve anche a quelle.
- Si collega a monte con un socket creato a mano, così può impostare `TCP_SYNCNT`
  (fino a 127). Altrimenti il kernel smette di ritentare il SYN dopo ~127 s, mentre il
  popup è ancora aperto. In alternativa alza `net.ipv4.tcp_syn_retries` nel netns.
- Risponde `200 Connection Established` solo dopo che la connessione a monte è riuscita.
  Se è negata o va in timeout risponde `403`, con un motivo leggibile
  (es. `X-Agent-Box: denied by user`), così l'agente capisce che non è un guasto di rete.
- Python asyncio basta. È già nell'immagine e `holdproxy.py` è un punto di partenza.

### 2. L'approvazione: due strade

> **Superato (2026-12-06):** si è deciso di togliere OpenSnitch e chiedere l'approvazione
> con un popup tmux nel terminale. Vedi la sezione "Decisione: approvazione nel terminale
> con tmux" più sotto. A e B restano qui come storia della scelta.

**A. Tenere OpenSnitch (più semplice).** Il proxy apre la connessione a monte e
OpenSnitch la intercetta come oggi. Il popup però mostra **il proxy** come processo, non
`curl` o `node`, e le regole "sempre" vanno fatte per host, non per processo.
Per non perdere l'informazione sul processo vero, il proxy può risalire al PID del client:
dall'inode del socket in `/proc/net/tcp` cerchi il processo in `/proc/*/fd` (serve
`SYS_PTRACE`, che c'è già). Il PID va almeno scritto in un log. Si potrebbe anche
mostrarlo nel popup, ma OpenSnitch non lo permette per una connessione aperta da un
altro processo.
Il timeout del popup va alzato sotto i 300 s, per esempio a 240 s.

**B. Approvazione propria del proxy.** Il proxy chiede lui, con un suo popup nel
container `ui` o con notifica e risposta. Così mostra davvero il processo client e i suoi
argomenti, ma è più lavoro e duplica OpenSnitch.

Consiglio: **A** per partire.

### 3. Variabili d'ambiente dell'agente (in `entrypoint.sh`, nell'`env` dopo `setpriv`)

```
HTTPS_PROXY=http://127.0.0.1:3128  https_proxy=http://127.0.0.1:3128
HTTP_PROXY=http://127.0.0.1:3128   http_proxy=http://127.0.0.1:3128
NO_PROXY=169.254.1.3,127.0.0.1,localhost  no_proxy=...   # il modello resta diretto
NODE_USE_ENV_PROXY=1                                       # Node non usa HTTPS_PROXY senza questo
```

Servono sia maiuscole che minuscole: curl, ad esempio, per l'HTTP in chiaro legge solo
`http_proxy` minuscolo. git, npm, pip, Bun e curl le rispettano; Node solo con
`NODE_USE_ENV_PROXY=1`.

### 4. Il traffico che ignora il proxy

`bash /dev/tcp`, binari che non leggono le variabili, socket raw... Due scelte:
- **Rifiuto immediato** con nftables (`meta skuid <uid agente>` verso tutto tranne
  `127.0.0.1:3128` e il modello → `reject`). L'errore è subito chiaro ("connection
  refused") invece di un timeout ambiguo. Con il proxy l'agente non ha più bisogno del
  DNS, perché risolve il proxy, quindi anche `ALLOW_DNS` diventa inutile per lui.
- **Lasciarlo a OpenSnitch** come oggi: popup per processo, ma con il vecchio limite di
  10 s per Node.

Consiglio: il rifiuto immediato. Questo traffico è l'eccezione.

### 5. Istruzioni all'agente (comunque utili)

Nel prompt di sistema o in un AGENTS.md generato: "le connessioni di rete passano da
un'approvazione manuale; una risposta 403 dal proxy significa negata dall'utente, non
ritentare. Un errore di connessione rifiutata significa che lo strumento non usa il proxy."

## Cose da verificare quando lo implementi

- Il `fetch` interno di dsh e pi (librerie del modello, strumenti web) passa da undici
  globale? Con `NODE_USE_ENV_PROXY=1` dovrebbe, ma va provato su ogni agente reale, non
  solo su `fetch` nudo.
- opencode, con le richieste fatte dai suoi strumenti (webfetch ecc.).
- Cosa fa OpenSnitch quando il SYN ritrasmesso arriva mentre il popup è aperto. Oggi
  funziona per il primo SYN, ma con `TCP_SYNCNT` alto ce ne saranno molti.
- Il WebSocket e l'HTTP/2 attraverso `CONNECT`: dovrebbero funzionare, perché il tunnel
  è TCP grezzo.

## Decisione: approvazione nel terminale con tmux

Decisa e implementata il 2026-12-06 (branch `tmux-approval`). Provata con pi, OpenCode,
dsh headless, curl e `fetch` di Node, anche con risposte date dopo 15, 40 e 60 secondi.

### Cosa vedi

L'agente gira in un tmux interno, invisibile: niente barra di stato, nessun tasto prefisso.
Quando arriva una richiesta, il proxy apre un `display-popup` sopra l'agente. Il popup è
modale: prende la tastiera finché non rispondi e si chiude da solo. Non serve Wayland, e
funziona anche via ssh o dentro lo zellij dell'host.

```
┌─ agent-box: richiesta di rete ──────────────── 4:12 ─┐
│ processo  curl (pid 812)                             │
│ comando   curl -sL https://pypi.org/simple/requests/ │
│ verso     pypi.org:443                               │
│                                                      │
│ [u] una volta  [s] sempre questo host  [n] nega      │
│ (+2 richieste in coda)                               │
└──────────────────────────────────────────────────────┘
```

Si è scelto tmux e non zellij perché `display-popup` è modale, mentre un pannello
flottante di zellij no. L'utente usa zellij sull'host: il tmux interno annidato non deve
catturare nessun tasto.

### Architettura (un solo container)

Spariscono il container `ui`, OpenSnitch con i popup e il supervisor che riavvia
opensnitchd, il socket Wayland, `ALLOW_DNS` e le regole OpenSnitch in `opensnitch/`.

L'entrypoint, come root, fa questo:
1. Imposta le regole nftables nel netns. L'utente dell'agente può raggiungere solo
   `127.0.0.1:3128` (il proxy) e il server del modello, e tutto il resto riceve
   `reject`. L'utente `boxui` può uscire.
2. Avvia come utente dedicato `boxui`, **diverso** dall'utente dell'agente:
   - il proxy (`127.0.0.1:3128`);
   - il server tmux, su un socket privato (es. `/run/agent-box/tmux.sock`, directory
     `0700` di `boxui`).
3. Crea la sessione tmux con un solo pannello che esegue
   `setpriv --reuid=$HOST_UID ... --no-new-privs <agente>`, cioè lo stesso `setpriv`
   di oggi.
4. Esegue `exec tmux -S /run/agent-box/tmux.sock attach` come `boxui`, sul TTY del
   container.

Quando l'agente esce, il pannello si chiude, la sessione finisce, `attach` termina e il
container esce.

Sul proxy, per ogni richiesta in attesa:
- trova il PID del client (inode del socket in `/proc/net/tcp`, poi `/proc/*/fd`;
  `boxui` ha bisogno di `CAP_SYS_PTRACE` oppure di leggere `/proc` di un altro utente)
  e la sua riga di comando (`/proc/<pid>/cmdline`);
- mette la richiesta in coda. Se non c'è già un popup aperto, lancia
  `tmux -S ... display-popup -E -w 64 -h 10 -T "agent-box" -- agent-box-prompt`;
- `agent-box-prompt` (Python con curses, oppure semplici sequenze ANSI) legge la coda dal
  proxy tramite un socket unix di `boxui`. Mostra la richiesta e il conto alla rovescia
  (limite **< 300 s**, consigliato 270), legge un tasto e manda la risposta al proxy. Se ci
  sono altre richieste in coda mostra la successiva, altrimenti esce e il popup si chiude.
- Allo scadere del tempo la risposta è "nega". Il proxy risponde `403`
  (`X-Agent-Box: timeout` oppure `denied by user`).
- Le risposte "sempre" vanno salvate in un volume (oggi `agent-box_rules`) come lista di
  `host:porta`, non per processo: con il proxy l'identità del processo è solo informativa.

### Configurazione di tmux interno (invisibile)

```
set -g prefix None
set -g prefix2 None
unbind -a                      # nessuna scorciatoia: ogni tasto va all'agente
unbind -a -T root
set -g status off
set -g mouse off               # scroll/selezione restano al terminale dell'host
set -g escape-time 0           # niente ritardo sull'ESC per le TUI degli agenti
set -g default-terminal tmux-256color
set -ga terminal-overrides ",*:Tc"   # truecolor
set -g allow-passthrough on    # sequenze come OSC 52 (appunti) verso il terminale esterno
set -g set-clipboard on
set -g history-limit 50000
```

### Sicurezza: perché un utente separato

Se tmux girasse come l'utente dell'agente, l'agente potrebbe fare
`tmux send-keys -t <popup> u` e approvarsi da solo, oppure leggere la coda. Con `boxui`:
- il socket di tmux sta in una directory `0700` di `boxui`;
- i pty degli altri pannelli (`/dev/pts/N`) appartengono a `boxui`, con modo `0620` e
  gruppo `tty`. `setpriv --clear-groups` toglie l'agente dal gruppo `tty`, quindi non può
  aprirli;
- proxy e prompt parlano tramite un socket unix di `boxui`: non serve un segreto
  condiviso;
- l'agente non vede l'ambiente né la memoria dei processi `boxui` (uid diverso,
  `no_new_privs`, nessuna capability).

Restano da verificare:
- che l'agente non possa sfruttare il proprio pty (che è di `boxui`, aperto e passato
  da tmux) per mandare comandi al server tmux. Le sequenze di escape in uscita sono
  interpretate da tmux: controllare che nessuna permetta di eseguire comandi.
  `allow-passthrough` inoltra le sequenze al terminale **esterno**: decidere se tenerlo.
- che l'utente dell'agente non possa usare `ptrace` sui processi `boxui`. Gli uid sono
  diversi e `no_new_privs` è attivo, ma va provato.

### Da verificare in pratica

- Che il popup appaia mentre l'agente usa lo schermo alternativo (pi, opencode e dsh-tui
  sono TUI a schermo intero) e che, alla chiusura, l'agente si ridisegni bene. Se serve,
  dopo il popup si fa un `tmux refresh-client` o si manda SIGWINCH al pannello.
- Che `display-popup` funzioni annidato nello zellij dell'host: dimensioni, colori e
  bordi Unicode.
- La versione di tmux in Fedora 44: `display-popup` richiede tmux ≥ 3.2, e il titolo `-T`
  e i bordi una versione ≥ 3.3.
- Una richiesta che arriva mentre il popup è già aperto deve andare in coda, senza aprire
  un secondo popup.
- `agent-box bash` (la shell di prova) deve funzionare nello stesso modo.
- Copia e incolla e la selezione col mouse con `mouse off`.

## Riferimento: OpenShell

NVIDIA OpenShell, installato in morros dal 2026-12-05, applica la policy di rete con un
proxy, ma **rifiuta subito** e accoda una regola proposta che approvi dopo (`openshell
rule approve`). L'agente deve riprovare. Questo schema "trattieni e poi rilascia" non lo ha.
