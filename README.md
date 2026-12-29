# Bank Balance Monitor Bot

**A Telegram bot that logs into several internet-banking portals with Playwright, reports account balances on demand, sends alerts for new incoming and outgoing payments, and builds cash-flow analytics from what it sees.**

![Python](https://img.shields.io/badge/python-3.9%2B-3776AB?logo=python&logoColor=white)
![Playwright](https://img.shields.io/badge/Playwright-Chromium-2EAD33?logo=playwright&logoColor=white)
![Telegram Bot API](https://img.shields.io/badge/Telegram-Bot%20API-26A5E4?logo=telegram&logoColor=white)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20Linux-lightgrey)

> **中文简介：** Telegram 机器人：使用 Playwright 登录多家网上银行，按需查询账户余额，提醒收付款，并生成现金流分析。

## Overview

A retail & fintech company in Uzbekistan keeps money in several local banks. Each bank has its own web portal and login, and some accounts are split into "retail" and "mobile" profiles. Checking the total cash position, or simply whether a client's payment has arrived, meant logging into up to five portals one after another.

This project wraps all of that into one Telegram bot. It drives headless Chromium through each bank's real login flow and reads balances from the page or from the portal's own internal API. A background loop watches for new transactions and sends a formatted alert as soon as money comes in or goes out. Every operation it sees goes into a local ledger, which powers on-demand reports: income vs. expenses, net result, top senders and recipients, per-bank breakdown and comparison with the previous period.

The whole bot is a single file built on the Python standard library plus Playwright. Telegram is called directly over the Bot API with `urllib`, without any bot framework.

## Features

- **Five profiles across three banks** (Hayot Bank retail/mobile, Aloqa Bank retail/mobile, TrustBank CIB), each with its own extraction strategy:
  - **Hayot Bank:** polls the server-rendered ZK Framework accounts table until it is ready, and reads the operations list for counterparty names.
  - **Aloqa Bank:** after login, calls the portal's internal JSON API from inside the page: account list, paginated transactions and the closing balance.
  - **TrustBank CIB:** calls the `list_saldo.jsp` endpoint and parses its JavaScript-literal (non-JSON) response with regular expressions.
- **Balances on demand.** Check one bank or all of them. "All banks" runs every profile in parallel threads, so it takes as long as the slowest bank rather than the sum of all five, and it adds a per-currency total.
- **Payment alerts (incoming and outgoing):**
  - Banks with a transaction feed send real operations with counterparty, account, date and purpose.
  - Banks that show only balances are diffed between checks. The change is matched against the bank's operations list, including combinations of 2–4 payments that add up to the change.
  - The first check of a profile only records a baseline, so starting the bot never floods the chat with old operations.
  - Alerts go into a persisted outbox first, so nothing is lost if Telegram is temporarily unreachable.
- **Health tracking.** After 3 consecutive failed checks a profile triggers a single warning and an exponential backoff (up to 2 hours). This matters because repeated wrong-password attempts could lock the bank login. A "back to normal" message is sent on recovery.
- **Cash-flow analytics** (`/report`). Covers today, yesterday, 7 days, this month or 30 days, for all banks or a single profile. It shows income, expenses, net result, change vs. the previous period, largest payments, top-5 senders and recipients, the busiest days and a per-bank breakdown. Data comes from an append-only JSONL ledger. For the bank with a transaction API, about 2 months of history are backfilled on first run.
- **Reliability by design:**
  - Per-profile locks prevent two simultaneous logins with the same credentials.
  - A fresh result (≤ 60 s) is reused instead of logging in again, and duplicate button presses are deduplicated.
  - Logins are retried only on network/timeout errors, never after the bank has rejected the credentials.
  - Browser sessions are reused via Playwright `storage_state`.
  - Telegram messages over 4096 characters are split, there is a fallback to plain text if HTML parsing fails, `429` is handled, and the polling loop restarts itself after any crash.
- **Headless-server friendly.** On Linux without a display it can start an Xvfb virtual screen for the bank that blocks headless browsers. It also applies anti-automation tweaks (real user agent, no `navigator.webdriver`). On failure it saves an HTML and PNG dump of the page for later debugging.
- **Telegram UX.** Native command menu (`setMyCommands`), inline keyboard, a "loading…" message that is replaced by the result, and a `/test` command that shows sample alerts.

## How it works

```mermaid
flowchart TD
    USER["Telegram user<br/>/all, /trustbank, /report ..."] --> POLL["bank.py bot<br/>getUpdates long polling"]
    LOOP["Background monitor<br/>every INCOMING_CHECK_MINUTES"] --> RUN
    POLL --> RUN["run_profile<br/>per-profile lock + 60 s result cache"]
    RUN --> PW["Playwright Chromium<br/>login with credentials.json"]
    PW --> HAYOT["Hayot Bank<br/>accounts table + operations list"]
    PW --> ALOQA["Aloqa Bank<br/>internal JSON API"]
    PW --> TRUST["TrustBank CIB<br/>list_saldo.jsp"]
    HAYOT --> DETECT
    ALOQA --> DETECT
    TRUST --> DETECT["Detect new operations<br/>diff vs incoming_state.json"]
    DETECT --> LEDGER[("operations_ledger.jsonl")]
    DETECT --> OUTBOX["Outbox"] --> ALERT["Telegram alerts"]
    LEDGER --> REPORT["/report analytics"]
    RUN --> SUMMARY["Balance summary<br/>back to the user"]
```

## Tech stack

| Area | Tools |
|---|---|
| Language | Python 3.9+ (threads, `concurrent.futures`) |
| Browser automation | Playwright (sync API, Chromium); Xvfb on headless Linux |
| Telegram | Raw Bot API over `urllib` (long polling, inline keyboards, `setMyCommands`) |
| Storage | JSON state files, append-only JSONL ledger |
| TLS | `certifi` CA bundle as a fallback for outdated server certificate stores |

## Project structure

```
bank-balance-monitor-bot/
├── bank.py                   # everything: bank adapters, monitor, ledger, analytics, Telegram bot, CLI
├── credentials.example.json  # template for credentials.json (bank logins per profile)
├── .env.example              # environment variables read by bank.py
└── requirements.txt
```

Created at runtime (git-ignored): `credentials.json`, `state_<profile>.json` (browser sessions), `incoming_state.json` (seen operations, last balances, health, outbox), `operations_ledger.jsonl`, `debug_*` dumps.

## Setup

```bash
pip install -r requirements.txt
python -m playwright install chromium
# Linux server without a display (only needed for the bank that blocks headless browsers):
sudo apt install -y xvfb
```

1. Copy `credentials.example.json` to `credentials.json` and fill in the logins for the profiles you use. Profiles without a login/password are skipped. `account_id` is optional: when set, the Aloqa balance is read through the API instead of from the page.
2. Copy `.env.example` to `.env` and fill it in. `bank.py` reads **process environment variables**, so export them before starting (see the header of `.env.example`, or set them in your systemd unit / Windows service).

| Variable | Default | Description |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | — | Bot token from @BotFather (required for bot mode) |
| `TELEGRAM_ALLOWED_CHAT_IDS` | empty | Comma-separated chat IDs that may use the bot and receive alerts. **If empty, the bot answers any chat**, so always set it |
| `TRUSTBANK_ENABLED` | `1` | `0` skips TrustBank on machines without the bank's iABS7-Client helper |
| `INCOMING_MONITOR` | `1` | `0` disables the background payment monitor |
| `EXPENSE_NOTIFICATIONS` | `1` | `0` sends alerts for incoming payments only |
| `INCOMING_CHECK_MINUTES` | `10` | Interval between background checks (each check is a real bank login) |
| `BANK_HEADLESS` | auto | Force headless (`1`) or headed (`0`) Chromium |

## Usage

**Command line**

```bash
python bank.py                    # pick a profile interactively
python bank.py 3                  # one profile by number (1-5) or key, e.g. aloqa_retail
python bank.py all                # all profiles in parallel + totals
python bank.py incoming           # one payment check, prints the summary
python bank.py report week        # analytics: today|yesterday|week|month|30d [profile]
python bank.py bot                # Telegram bot + background monitor (auto-restarts on crash)
```

**Telegram commands**

| Command | Action |
|---|---|
| `/start` | Inline menu with all banks |
| `/all` | Balances of all banks at once, with totals |
| `/hayot_retail`, `/hayot_mobile`, `/aloqa_retail`, `/aloqa_mobile`, `/trustbank` | Balance of one profile (sending `1`–`5` also works) |
| `/incoming` | Check for new incoming/outgoing payments right now |
| `/status` | Monitor status: interval, next run, last check, undelivered alerts |
| `/report [period]` | Cash-flow analytics with period and per-bank buttons |
| `/test` | Sample alerts in the real format (clearly marked as examples) |
| `/help` | Help |

## Security note

- No secrets are stored in the code. The bot token and allowed chat IDs come from **environment variables**, and bank logins come from a local **`credentials.json`**. Both are excluded by `.gitignore`, and only the templates are committed.
- Browser session files, the operations ledger, state files and debug dumps contain financial data and are git-ignored too.
- Always set `TELEGRAM_ALLOWED_CHAT_IDS`. Every request from a chat that isn't on the list is rejected and logged.
- Check intervals are deliberately conservative, and failed logins back off exponentially, so the bot never hammers a bank or locks an account.

---

**Кратко по-русски:** Telegram-бот, который через Playwright входит в интернет-банки (Hayot, Aloqa, TrustBank), показывает остатки по одному или по всем банкам сразу и сам присылает уведомления о новых поступлениях и расходах. Из журнала операций он строит аналитику прихода и расхода за выбранный период. Токен и чаты задаются в переменных окружения, логины к банкам лежат в локальном `credentials.json` вне git.
