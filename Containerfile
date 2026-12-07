# The agent box: pi + OpenCode + dsh, plus the approval proxy and an invisible tmux that shows its prompts.
# Every outbound connection the agent makes goes through the proxy, which holds it until you answer
# the popup in your terminal. See entrypoint.sh and docs/proxy-approvazione.md.

FROM registry.fedoraproject.org/fedora:44 AS agent
# UTF-8 everywhere: without it tmux thinks the terminal can't show UTF-8 and turns every
# non-ASCII character (box drawing, logos, icons) into "_"
ENV LANG=C.UTF-8
ARG PI_VERSION=1.1.0
ARG OPENCODE_VERSION=2.0.30
ARG DSH_VERSION=0.2.0-rc.2
# kubectl works with servers one minor version away: 1.36 talks to 1.35, 1.36 and 1.37
ARG KUBECTL_MINOR=1.36
RUN dnf -y install nodejs npm git curl jq ripgrep fd-find findutils procps-ng iproute nftables util-linux \
      info python3 tmux ncurses-term "kubernetes${KUBECTL_MINOR}-client" \
 && dnf clean all \
 && infocmp tmux-256color >/dev/null && kubectl version --client
# npm pulls every x64 build of the OpenCode binary (~200 MB each); its postinstall keeps one in bin/.
# dsh ships node-pty prebuilds for macOS and Windows too.
RUN npm install -g "@earendil-works/pi-coding-agent@${PI_VERSION}" "@opencode/cli@${OPENCODE_VERSION}" \
      "@deepseek-ai/dsh@${DSH_VERSION}" \
 && rm -rf /usr/local/lib/node_modules/@opencode/cli/node_modules/@opencode/cli-linux-* \
      /usr/local/lib/node_modules/@deepseek-ai/dsh/node_modules/node-pty/prebuilds/darwin-* \
      /usr/local/lib/node_modules/@deepseek-ai/dsh/node_modules/node-pty/prebuilds/win32-* \
 && opencode --version && dsh --version && npm cache clean --force
# dsh's interactive front ends are third-party plugins, each in its own profile (installed with pnpm).
# dsh-tui asks npm for a newer version on every start, with no switch to turn it off: skip that check.
ARG PNPM_VERSION=12.15.0
ARG DSH_TUI_VERSION=0.17.0
ARG DSHLINE_VERSION=0.26.1
RUN npm install -g "pnpm@${PNPM_VERSION}" \
 && export DSH_HOME=/home/agent/.dsh DSH_TELEMETRY_DISABLED=1 \
 && dsh plugin --profile dsh-tui add "@deepseek-harness-tui/dsh-tui@${DSH_TUI_VERSION}" \
 && dsh plugin --profile dshline add "@dshline/dshline@${DSHLINE_VERSION}" \
 && f=$DSH_HOME/profiles/dsh-tui/node_modules/@deepseek-harness-tui/dsh-tui/lib/types/update.js \
 && sed -i 's|^export async function checkForTuiUpdate() {$|&\n    return undefined; // agent-box: no update check on start|' "$f" \
 && grep -q 'agent-box: no update check' "$f" \
 && chmod -R a+rX "$DSH_HOME" && rm -rf /root/.cache /root/.local/share/pnpm && npm cache clean --force
COPY box/ /usr/local/lib/agent-box/
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN tmux -V && python3 -I -m py_compile /usr/local/lib/agent-box/proxy.py /usr/local/lib/agent-box/prompt.py
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["pi"]
