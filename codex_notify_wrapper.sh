#!/bin/bash
# Forwards Codex notify events to optional local computer-use client and agent-notify (Telegram).
SKY_CLIENT="${CODEX_SKY_CLIENT:-$HOME/.codex/computer-use/Codex Computer Use.app/Contents/SharedSupport/SkyComputerUseClient.app/Contents/MacOS/SkyComputerUseClient}"
if [ -x "$SKY_CLIENT" ]; then
  "$SKY_CLIENT" "$@" >/dev/null 2>&1 || true
fi
NOTIFY_BIN="${FINANCE_AGENT_NOTIFY_BIN:-$HOME/.local/bin/agent-notify}"
if [ -x "$NOTIFY_BIN" ]; then
  "$NOTIFY_BIN" --source codex "$@" >/dev/null 2>&1 || true
fi
exit 0
