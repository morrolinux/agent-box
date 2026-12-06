#!/bin/bash
# Runs as root inside the container: lock the network down to the approval proxy, start the proxy,
# then run the agent as the unprivileged host-mapped user (no capabilities, no_new_privs) inside an
# invisible tmux, where the proxy opens its approval popups.
set -euo pipefail

# the agent runs as whoever owns the mounted project folder, the working dir (your user, thanks to keep-id)
WORKDIR=$PWD
HOST_UID=$(stat -c %u "$WORKDIR") HOST_GID=$(stat -c %g "$WORKDIR")
if [[ "$HOST_UID" == 0 ]]; then
  echo "agent-box: $WORKDIR is owned by root, refusing to run the agent as root" >&2; exit 1
fi
MODEL_PORT=${MODEL_PORT:-8080}
MODEL_ID=${MODEL_ID:-}
MODEL_CONTEXT=${MODEL_CONTEXT:-131072}
MODEL_OUTPUT=${MODEL_OUTPUT:-$(( MODEL_CONTEXT / 4 < 32768 ? MODEL_CONTEXT / 4 : 32768 ))}  # per-response cap; override with MODEL_OUTPUT
MODEL_URL="http://169.254.1.3:$MODEL_PORT/v1"
LIB=/usr/local/lib/agent-box
RUN=/run/agent-box
PROXY=http://127.0.0.1:3128

# Firewall first (fail closed): anything but root may only talk to loopback (where the proxy is)
# and to the model server; everything else is refused at once, so a tool that ignores the proxy
# gets a clear "connection refused" instead of hanging. Root (the proxy) goes out freely.
nft -f - <<NFT
table inet agentbox {
  chain output {
    type filter hook output priority 0; policy accept;
    ct state established,related accept
    oifname "lo" accept
    meta skuid 0 accept
    ip daddr 169.254.1.3 tcp dport $MODEL_PORT accept
    meta l4proto tcp reject with tcp reset
    reject with icmpx admin-prohibited
  }
}
NFT

# The proxy holds each new destination until you answer its popup (see proxy.py).
# Without a terminal there's nowhere to ask: it refuses what isn't already allowed.
mkdir -p -m 700 "$RUN"
if [[ -t 0 && -t 1 ]]; then use_tmux=1; else use_tmux=0; fi
[[ "${ALLOW_ALL:-0}" == 1 ]] && echo "agent-box: ALLOW_ALL=1, every connection is allowed without asking" >&2
AGENT_BOX_NO_PROMPT=$(( 1 - use_tmux )) setsid python3 -I "$LIB/proxy.py" </dev/null 2>>/var/log/agent-box-proxy.stderr &
for _ in $(seq 50); do [[ -S "$RUN/ctl.sock" ]] && break; sleep 0.1; done
if [[ ! -S "$RUN/ctl.sock" ]]; then
  echo "agent-box: the approval proxy did not start" >&2
  cat /var/log/agent-box-proxy.stderr >&2 || true
  exit 1
fi

# agent configs for the OpenAI-compatible model server on the host's 127.0.0.1:$MODEL_PORT
AGENT_HOME=/home/agent
mkdir -p "$AGENT_HOME/.pi/agent" "$AGENT_HOME/.config/opencode" "$AGENT_HOME/.dsh" "$AGENT_HOME/.dsh-tui"
# dsh-tui's first-run guide asks for an API key and a model, both already set up here
echo '{"completed": true, "version": 1}' > "$AGENT_HOME/.dsh-tui/onboarding.json"
# curl -i/-I would show the proxy's "200 Connection Established" before the real headers
echo 'suppress-connect-headers' > "$AGENT_HOME/.curlrc"
if [[ -n "$MODEL_ID" ]]; then
  # pi offers xhigh only when the map names it, and with no map "off" sends no reasoning_effort at
  # all (the server's default, on Strata `high`): map off to "none", hide minimal (not an OpenAI level).
  jq -n --arg url "$MODEL_URL" --arg key "${MODEL_API_KEY:-none}" --arg id "$MODEL_ID" \
    --argjson ctx "$MODEL_CONTEXT" --argjson out "$MODEL_OUTPUT" \
    '{providers: {local: {baseUrl: $url, api: "openai-completions", apiKey: $key,
      models: [{id: $id, contextWindow: $ctx, maxTokens: $out, reasoning: true,
        compat: {supportsReasoningEffort: true},
        thinkingLevelMap: {off: "none", minimal: null, low: "low", medium: "medium", high: "high", xhigh: "xhigh"}}]}}}' \
    > "$AGENT_HOME/.pi/agent/models.json"
  # start on the local model at PI_THINKING (change it in pi with /thinking or shift+tab)
  jq -n --arg id "$MODEL_ID" --arg thinking "${PI_THINKING:-medium}" \
    '{defaultProvider: "local", defaultModel: $id, defaultThinkingLevel: $thinking}' \
    > "$AGENT_HOME/.pi/agent/settings.json"
  # OpenCode offers only the variants listed here (pick one in the TUI, or `-m local/model#xhigh`);
  # each sends that `reasoning_effort`. With no variant chosen it sends none: the server's default.
  jq -n --arg url "$MODEL_URL" --arg key "${MODEL_API_KEY:-none}" --arg id "$MODEL_ID" \
    --argjson ctx "$MODEL_CONTEXT" --argjson out "$MODEL_OUTPUT" \
    '{"$schema": "https://opencode.ai/config.json",
      providers: {local: {name: "local", package: "@opencode/ai/providers/openai-compatible",
        settings: {baseURL: $url, apiKey: $key},
        models: {model: {modelID: $id, name: $id,
          capabilities: {tools: true, input: ["text"], output: ["text"]},
          limit: {context: $ctx, output: $out},
          variants: [["none", "low", "medium", "high", "xhigh"][]
            | {id: ., settings: {reasoningEffort: .}}]}}}},
      model: "local/model"}' \
    > "$AGENT_HOME/.config/opencode/opencode.json"
  # dsh reads its key only from an environment variable (JSON is valid YAML).
  # Effort levels map to the OpenAI `reasoning_effort` parameter ("off" sends "none").
  jq -n --arg url "$MODEL_URL" --arg id "$MODEL_ID" --arg effort "${DSH_EFFORT:-medium}" \
    --argjson ctx "$MODEL_CONTEXT" --argjson out "$MODEL_OUTPUT" \
    '[{id: "llm-pi-ai", config: {providers: {local: {displayName: "local", apiKeyEnv: "LOCAL_MODEL_API_KEY",
        api: "openai-completions", baseURL: $url, compat: {supportsReasoningEffort: true},
        models: [{id: $id, name: $id, contextWindow: $ctx, maxTokens: $out,
          reasoningEfforts: {off: "none", low: "low", medium: "medium", high: "high", xhigh: "xhigh"}}]}}}},
      {id: "agent-default-model", config: {provider: "local", model: $id, reasoningEffort: $effort}}]' \
    > "$AGENT_HOME/.dsh/cordis.patch.yml"
fi
# extra dsh patch entries from the project (e.g. MCP servers): <project>/.agent-box/dsh.patch.json,
# a JSON list appended to the generated patch
DSH_EXTRA="$WORKDIR/.agent-box/dsh.patch.json"
if [[ -f "$DSH_EXTRA" ]]; then
  [[ -f "$AGENT_HOME/.dsh/cordis.patch.yml" ]] || echo '[]' > "$AGENT_HOME/.dsh/cordis.patch.yml"
  if jq -s '.[0] + .[1]' "$AGENT_HOME/.dsh/cordis.patch.yml" "$DSH_EXTRA" > "$AGENT_HOME/.dsh/cordis.patch.yml.new"; then
    mv "$AGENT_HOME/.dsh/cordis.patch.yml.new" "$AGENT_HOME/.dsh/cordis.patch.yml"
  else
    echo "agent-box: $DSH_EXTRA is not a valid JSON list, ignored" >&2
    rm -f "$AGENT_HOME/.dsh/cordis.patch.yml.new"
  fi
fi
# dsh's plugin profiles come with the image: their node_modules stay root-owned and read-only
find "$AGENT_HOME" -path "$AGENT_HOME/.dsh/profiles/*/node_modules" -prune -o -exec chown -h "$HOST_UID:$HOST_GID" {} +
chmod 700 "$AGENT_HOME"

agent_env=()
case "${1:-}" in
  pi|opencode|dsh)
    if [[ -z "$MODEL_ID" ]]; then
      echo "agent-box: set MODEL_ID to the model name your server on 127.0.0.1:$MODEL_PORT serves" >&2; exit 1
    fi
    # pi on the local model, also when other options follow (e.g. `pi --thinking xhigh`)
    if [[ "$1" == pi && " $* " != *" --model "* ]]; then set -- pi --model "local/$MODEL_ID" "${@:2}"; fi
    [[ "$*" == dsh ]] && set -- dsh dsh-tui
    [[ "$1" == dsh ]] && agent_env=(LOCAL_MODEL_API_KEY="${MODEL_API_KEY:-none}")
    ;;
esac

# The agent's command, as a script tmux runs in its only pane. Every connection goes through the
# proxy (Node reads the proxy variables only with NODE_USE_ENV_PROXY=1); the model server is direct.
no_proxy=169.254.1.3,127.0.0.1,localhost,::1
{
  printf 'cd %q || exit 1\n' "$WORKDIR"
  printf 'exec setpriv --reuid=%q --regid=%q --clear-groups ' "$HOST_UID" "$HOST_GID"
  printf -- '--inh-caps=-all --ambient-caps=-all --bounding-set=-all --no-new-privs '
  printf -- 'env -u MODEL_API_KEY -u TMUX -u TMUX_PANE -u ALLOW_ALL HOME=%q ' "$AGENT_HOME"
  printf '%q ' "${agent_env[@]}" \
    "HTTPS_PROXY=$PROXY" "https_proxy=$PROXY" "HTTP_PROXY=$PROXY" "http_proxy=$PROXY" "ALL_PROXY=$PROXY" \
    "NO_PROXY=$no_proxy" "no_proxy=$no_proxy" NODE_USE_ENV_PROXY=1 NODE_OPTIONS=--disable-warning=UNDICI-EHPA \
    OPENCODE_DISABLE_AUTOUPDATE=1 OPENCODE_DISABLE_MODELS_FETCH=1 DSH_TELEMETRY_DISABLED=1 "$@"
  echo
} > "$RUN/run-agent"

if (( use_tmux )); then
  # when the agent exits, tmux saves its screen and exit status (see tmux.conf) and closes
  tmux -u -S "$RUN/tmux.sock" -f "$LIB/tmux.conf" new-session -s agent-box -- bash "$RUN/run-agent" || true
  # print what the agent left on screen, without the empty lines below it
  [[ -f "$RUN/screen" ]] && sed -e :a -e '/^\n*$/{$d;N;ba' -e '}' "$RUN/screen"
  exit "$(cat "$RUN/status" 2>/dev/null || echo 1)"
fi
echo "agent-box: no terminal, so no approval popups: connections not already allowed are refused" >&2
exec bash "$RUN/run-agent"
