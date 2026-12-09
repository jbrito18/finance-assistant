# Personal Finance Ledger & Telegram Assistant

A zero-dependency, local-first personal finance & notification system built in Python 3.11+ with SQLite, SimpleFIN Bridge, and a two-way Telegram bot.

All bank credentials and Telegram bot secrets are stored exclusively in the **macOS login Keychain**—never in SQLite, environment files, or git.

## Architecture

```text
finance/
├── config.py              # Paths, env vars, and optional gitignored config.json loader
├── keychain.py            # Shared macOS Keychain secret store
├── db.py                  # SQLite schema (WAL + busy_timeout), versioned migrations
├── transactions.py        # Email watermarks, transactions, accounts, and summaries
├── subscriptions.py       # Subscription tracking, price-hike alerts, recurring detection
├── reminders.py           # Payment due-date reminders & close-day statement snapshots
├── simplefin.py           # SimpleFIN Bridge v2 client, sync engine, stale-account detection
├── cli.py                 # `finance-ledger` CLI
├── gmail_helper.py        # Standalone read-only Gmail search helper (for optional gmail-readonly-mcp)
├── telegram/
│   ├── client.py          # Telegram Bot API client (retries, token redaction, chunking, pairing)
│   ├── formatters.py      # /summary, /balances, /subs, /upcoming, /remind, /statement, /sync
│   ├── email_bridge.py    # Natural-language Gmail search plans & confirmation-gated /draft, /send
│   ├── ai.py              # Read-only AI Q&A context builder (agentapi / codex exec)
│   ├── router.py          # Command router & thread-safe /send confirmation store
│   ├── listener.py        # Long-polling daemon locked to your single paired chat ID
│   └── cli.py             # `finance-telegram` CLI
└── hooks/
    └── agent_notify.py    # Agent task-completion Telegram notifier (Claude Code, Antigravity, Codex)
```

Backwards-compatible root entrypoints (`ledger.py`, `simplefin.py`, `telegram_bot.py`, `agent_notify.py`) are preserved so existing symlinks and LaunchAgents continue to work seamlessly.

## Quick Start

### 1. Initialize & Configure
```bash
# Initialize the SQLite database (default: ~/Finance/finance.db, mode 0600)
python3 ledger.py init

# Optional: copy config.example.json -> config.json (gitignored) for local overrides
cp config.example.json config.json
```

Environment variable overrides:
- `FINANCE_HOME` — directory for `finance.db` and `config.json` (default `~/Finance`)
- `FINANCE_CONFIG` — explicit path to `config.json`
- `FINANCE_STALE_ACCOUNT_DAYS` — days before flagging a bank account as stale on SimpleFIN (default `2`)
- `FINANCE_ASSISTANT_OWNER` — optional name for the Telegram AI assistant persona
- `FINANCE_NOTIFY_PROJECTS` — watched repos for `agent-notify`, e.g. `"Web App=my-web;Mobile App=my-ios"`
- `GMAIL_MCP_DIR`, `GMAIL_MCP_PYTHON`, `GMAIL_MCP_BIN` — optional read-only Gmail MCP paths

### 2. Connect SimpleFIN Bridge (Read-Only Bank Sync)
```bash
# Exchange a one-time Setup Token from https://beta-bridge.simplefin.org/
python3 ledger.py simplefin claim

# Check connection, quota usage, and any stale bank connections
python3 ledger.py simplefin status

# Sync the last 45 days of posted + pending transactions and balances
python3 ledger.py simplefin sync --days 45 --include-pending

# Tag an account as Personal / Work / School
python3 ledger.py account tag "Checking" --owner Personal

# Auto-detect recurring subscriptions from transaction history
python3 ledger.py sub detect --days 180 --apply
```

### 3. Set Up the Two-Way Telegram Bot
```bash
# Save your @BotFather token in macOS Keychain
python3 telegram_bot.py setup

# Pair with your personal Telegram chat ID
python3 telegram_bot.py pair

# Run the long-polling listener
python3 telegram_bot.py listen
```

Supported Telegram commands:
- `/summary` — Net balances, 30-day spend, active subscriptions, and stale-account alerts
- `/balances` — Connected accounts, statement balances, and SimpleFIN freshness warnings
- `/subs` — Active, trial, and price-increased subscriptions
- `/upcoming [days]` — Upcoming bill/card due dates & subscriptions
- `/remind <name> <day|YYYY-MM-DD> [$amt]` — Add/update a payment reminder
- `/statement <card> $<amt>` — Record a card's current statement balance
- `/recent [N]`, `/spend [days]`, `/search <text>` — Transaction inspection
- `/sync` — Pull fresh SimpleFIN balances & transactions (soft-capped below SimpleFIN's 24/day limit)
- `/draft` & `/send` — Optional Gmail draft/send via `gmail-mcp` (`/send` requires explicit `YES` confirmation)
- Freeform text — Answered via local read-only AI (`agentapi` or `codex exec`)

### 4. Payment Reminders & Statement Snapshots
```bash
# Add a recurring credit card due date + statement close day
python3 ledger.py reminder add --name "Rewards Card" --due-day 15 --close-day 18 --kind credit_card --account "Rewards Card"

# Check items due in the next 7 days and send deduplicated Telegram reminders
python3 ledger.py reminder check --days 7 --send
```

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```
