# Distributor Deployment Telegram Bot

Watches a factory contract on BNB Smart Chain (default
`0x000310fa98E36191ec79de241d72C6CA093EAfD3`) for `DistributorCreated`
events and pushes a Telegram alert containing:

- Token name / symbol
- Token contract address
- Amount of tokens funded into the new distributor (read from the matching
  `Transfer` log inside the same transaction)
- Distributor address, owner, operator
- Block number and tx hash, with bscscan links

Two background workers run together:

- **Chain monitor** — each iteration, over the blocks since the last one
  (up to `MAX_BLOCK_RANGE`, stopping `CONFIRMATIONS` blocks short of the
  head):
  1. Polls `eth_getLogs` for new `DistributorCreated` events from the
     factory and pushes a compact alert (token, amount, tx, time).
  2. Polls `TimeSet` events and pushes a "claim time set" alert that
     names the token, the distributor, and the start/end timestamps.
  3. Polls `Withdrawn` events (owner pulled the funds back).
- **Telegram listener** — long-polls `getUpdates` and serves commands.
- **Housekeeping** — every 30 seconds, sends due claim reminders and checks
  for chains that have gone quiet.

Alerts are bilingual (zh + en). Claim-time alerts show how far away the
window is (`(in 2h 30m)`, `(lasts 7d)`), and every alert has buttons for the
token's explorer page and its OKX price chart (`<CHAIN>_CHART_URL`) above the
two footer cards.

For every round whose claim-time alert went out, the bot sends one more
alert when claiming opens and one `CLAIM_END_REMINDER` (1 hour) before it
closes (`CLAIM_REMINDERS`). Reminders are kept in
`<STATE_DIR>/.reminders.<chain>.json`, so a restart neither repeats nor
loses them; one that would go out more than 30 minutes late is skipped. When
funds are withdrawn from the distributor, its reminders show what is left, or
are dropped if nothing is.

Admins get health alerts by private message: when a chain's polls have been
failing for `HEALTH_FAILURE_ALERT` (15 minutes), again when it recovers, and
when a caught-up chain has seen no Boost event at all for `HEALTH_IDLE_ALERT`
(7 days) — maybe it's just quiet, maybe the factory moved to a new address.

The default RPC is the free, keyless `https://bsc-rpc.publicnode.com`
(see [RPC providers](#rpc-providers) for why, and for its limits).

If any `eth_getLogs` of an iteration fails, the block cursor stays put and
the same blocks are retried on the next iteration, so an RPC hiccup delays
alerts instead of dropping them; alerts already sent for those blocks are
not sent again. When the bot is behind (after downtime, or with a long
`/interval`), it polls again right away instead of waiting a full interval
per `MAX_BLOCK_RANGE`. After 3 failed iterations in a row it logs the error
with a hint, and `/status` shows it.

Two kinds of refusal fix themselves:

- A block span the RPC refuses (publicnode: more than 10,000) is lowered to
  the limit the error names and the range retried, so a `MAX_BLOCK_RANGE` set
  too high doesn't stall the chain; the log and `/status` say what to set it
  to.
- When the saved cursor is older than the history the RPC keeps (free nodes
  answer `Archive requests require a personal token`), the bot finds the
  oldest block it still serves, skips there, tells the admins which blocks it
  couldn't check, and carries on (`AUTO_SKIP_HISTORY`).

While catching up after downtime, events older than `MAX_ALERT_AGE` (24
hours) are recorded but never pushed, since day-old news would read as new.
That includes claim times whose window has yet to open, and those windows get
no reminders.

The distributor → token map is persisted in `DISTRIBUTORS_FILE` so the
bot can correlate TimeSet events to the right token across restarts.
Set `BACKFILL_BLOCKS` > 0 on first deploy to backfill the store with
distributors created before the bot started.

How TimeSet is polled depends on what the RPC allows (`TIMESET_SCAN`):

- `auto` (default) first tries matching the event topic across the whole
  chain, so distributors the bot never saw created (it was offline, they
  predate `BACKFILL_BLOCKS`, or their factory isn't in `FACTORY_ADDRESS`)
  are still caught. Unrelated contracts with a colliding event signature
  get probed once via `token()`; those rejections are remembered in a
  per-chain negative cache (`.non_distributors.<chain>.json`), persisted to
  disk so the bot doesn't re-probe the same contracts on every restart.
  Point `STATE_DIR` at a mounted volume so the cache survives redeploys.
- Many RPCs, publicnode included, answer that `eth_getLogs` needs an
  address. The chain then polls only the distributors in the store (same as
  `TIMESET_SCAN=address`), in chunks of `LOGS_ADDRESS_CHUNK` addresses, with
  TimeSet and Withdrawn fetched by the same `eth_getLogs`, and tries the
  whole-chain query again every hour. Other errors (timeouts, rate limits)
  don't change the mode: the blocks are retried on the next poll, and only
  after 3 failures in a row does the chain poll its known distributors for
  10 minutes before trying again. `/status` shows which mode each chain is
  in. While only known distributors are polled, a distributor is watched
  once the bot has seen its `DistributorCreated` event — keep the state on a
  volume, and use `BACKFILL_BLOCKS` to pick up distributors from before the
  bot started.

Withdrawn alerts only cover *confirmed* distributors — ones tied back to a
factory `DistributorCreated` event, so their `owner` is known. Contracts
the whole-chain TimeSet scan surfaced but couldn't confirm are left out of
the Withdrawn poll, so false positives never inflate its `getLogs` cost.
Their TimeSet claim-window alerts are unaffected.

## Commands

Who may do what:

- **Users** — everyone in `TELEGRAM_WHITELIST`, or everyone when it is
  empty — can use the read-only commands: `/start`, `/menu`, `/check` (or
  just send a tx hash), `/status`, `/lang`, `/id`, `/help`.
- **Admins** — `TELEGRAM_ADMINS`, which defaults to `TELEGRAM_WHITELIST` —
  can also change settings: `/activate`, `/deactivate`, `/subs`, `/preview`,
  `/interval`, `/minamount`, `/skip`, and the matching menu buttons. Anyone
  else trying them is told they are admin-only. With neither variable set,
  nobody can change settings from Telegram (the reply says how to set
  `TELEGRAM_ADMINS`).
- **Everyone else** writing to the bot privately is told they have no
  access, with their user id to send to an admin. In groups they are ignored.

In a private chat the bot also answers anything that isn't a command: a
cut-off tx hash or an address gets an explanation, other text a short hint.
In groups it only answers commands and tx hashes.

The bot is bilingual (zh / en); the default language is set via
`DEFAULT_LANG` and each user can override their own preference with `/lang`
or via the menu.

| Command | Description |
| --- | --- |
| `/start` | What the bot does, with the menu buttons. |
| `/menu` | Interactive inline-button menu (status / help / check hint / language switch; poll interval for admins). |
| `/check <tx_hash>` | Inspect a tx and report whether it holds a Boost event: new token (`DistributorCreated`), claim time (`TimeSet`) or withdrawal (`Withdrawn`). On hit, returns the same details as a live alert. RPC failures are explained in plain words — e.g. a tx older than publicnode's ~6 weeks of history. **Tip:** sending a bare tx hash (no `/check` prefix) does the same thing. |
| `/activate [chat_id]` | *Admin.* Add the current chat (or the given chat_id) to the broadcast list — add the bot to a group, send `/activate`, and alerts start flowing into that group. |
| `/deactivate [chat_id]` | *Admin.* Remove the current chat (or given chat_id) from the broadcast list. |
| `/subs` | *Admin.* List all chats currently receiving alerts. |
| `/preview` | *Admin.* Send a sample new-token alert, claim-time alert and claim-open reminder (with their buttons) to the current chat. Use it to verify formatting after changing `FOOTER_BTN*` env vars or translations. Sends to the current chat only — does not fan out. |
| `/interval [value]` | *Admin.* Show or change how often the chain monitor polls. Accepts `30s`, `3m`, `1h`, or a plain number of seconds. With no argument, opens an inline picker. Default is 3 minutes; bounded by `MIN_POLL_INTERVAL` / `MAX_POLL_INTERVAL`. |
| `/minamount [value]` | *Admin.* Show or change the minimum token amount filter at runtime. Accepts `30000`, `30,000`, `30k`, `1.5m`, or `0` to disable. Applies to new-round, claim-time and withdrawal alerts and to claim reminders; persisted across restarts. Seeded from `MIN_TOKEN_AMOUNT`. |
| `/skip [chain]` | *Admin.* Jump to the latest block, dropping the unscanned backlog (all chains, or one). Shows how many blocks would be skipped and waits for a confirm button. |
| `/status` | Factory, chain id, head block, last processed, TimeSet scan mode, failed polls in a row (if any) with the RPC's error, uptime, current poll interval, min token amount, whitelist and admin counts, your language. |
| `/lang` | Switch your language (zh / en). |
| `/id` | Returns your Telegram user id and the chat id (handy for whitelist setup). |
| `/help` | The commands you can use (admins also see theirs). |

The bot also calls `setMyCommands` at startup so the `/` popup in
Telegram clients lists the user commands with bilingual descriptions;
admins see the settings commands too in their private chat with the bot
(after they have sent it `/start` once).

The event ABIs used. Both signatures are matched, so distributors from either
the legacy (V1) or current (V2) factory are detected:

```
// V2 (current) — topic0 = 0xcf9068cf0507f6c18ee38fd73ba24a528f514f0e73ad08229b6db0541071d48d
DistributorCreated(
    address indexed owner,
    address indexed operator,
    address token,
    address distributorAddress,
    uint256 initialTotalAmount
)

// V1 (legacy) — topic0 = 0xe31b7f4b4f3b6042afb5723869d989be921bea013625e326792f25a623ea6c20
DistributorCreated(
    address indexed owner,
    address indexed operator,
    address token,
    address distributorAddress
)
```

Each log is decoded with whichever signature its `topic0` matches. For V1
events (which carry no `initialTotalAmount`), the funded amount is taken from
the token `Transfer` log to the distributor in the same transaction.

## Local setup

1. Create a Telegram bot via [@BotFather](https://t.me/BotFather) and grab the
   token. Add the bot to the target chat / channel and obtain the chat id
   (e.g. talk to [@userinfobot](https://t.me/userinfobot) or call
   `getUpdates`).
2. Install dependencies and run:

   ```bash
   python -m venv .venv && source .venv/bin/activate
   pip install -r requirements.txt
   cp .env.example .env   # edit it
   python bot.py
   ```

The bot persists the last processed block in `STATE_FILE` so restarts
don't double-send or miss events.

## Railway deployment

The repo includes `Procfile`, `runtime.txt`, and `railway.json` — Railway
will pick them up out of the box.

1. **New Project → Deploy from GitHub** and pick this repo / branch.
2. In the service **Variables** tab, set at minimum:

   ```
   TELEGRAM_TOKEN=...
   TELEGRAM_CHAT_ID=...
   TELEGRAM_WHITELIST=11111111,22222222
   TELEGRAM_ADMINS=11111111
   ```

   Optionally set `CHAINS` (`bsc`, `eth` and `base` need nothing else) and
   override `BSC_RPC_URL`, `FACTORY_ADDRESS`, etc. Leaving a chain's RPC
   unset uses its free publicnode endpoint; if `BSC_RPC_URL` / `RPC_URL`
   still points at a `bsc-dataseed` node, change or delete it — those nodes
   reject `eth_getLogs`, so the bot would get no alerts. If the RPC you set
   refuses its API key (wrong, expired or missing — Ankr answers
   `401 API key not found`), the bot runs that chain on its free default
   instead, sends the admins a private message and shows it in `/status`:
   fix the key and redeploy to switch back, or delete the variable.
3. **Persist last-processed block across restarts (recommended).** Railway's
   filesystem is ephemeral. Attach a volume to the service (e.g. mounted at
   `/data`) and set:

   ```
   STATE_FILE=/data/bot_state.json
   ```

   Without a volume, the bot still works but will lose its position on every
   redeploy and re-scan only the last `BLOCK_LOOKBACK` blocks. Bumping
   `BLOCK_LOOKBACK` is a tradeoff: deeper backfill means duplicate alerts on
   first boot.
4. Deploy. Railway runs `python bot.py` with `restartPolicyType=ON_FAILURE`
   (configured in `railway.json`), so a crash auto-restarts.
5. Open Telegram and send `/help` from a whitelisted account to verify.

### Getting your user id for the whitelist

Send the bot any private message: if you're not on the whitelist, it answers
with your user id. Otherwise `/id` shows it, or DM
[@userinfobot](https://t.me/userinfobot).

## Configuration reference

All settings are environment variables (see `.env.example`).

| Variable | Default | Purpose |
| --- | --- | --- |
| `TELEGRAM_TOKEN` | — | Bot token (required) |
| `TELEGRAM_CHAT_ID` | — | Destination chat for alerts (required) |
| `TELEGRAM_WHITELIST` | — | Comma-separated user IDs allowed to use the bot. Empty = open to everyone (read-only commands). |
| `TELEGRAM_ADMINS` | `TELEGRAM_WHITELIST` | Comma-separated user IDs allowed to change settings (`/interval`, `/minamount`, `/skip`, `/activate`…); they also get the health alerts. |
| `CLAIM_REMINDERS` | `start,end` | Reminders sent for each alerted claim window: `start` (claiming opens), `end` (closes soon). Empty = none. |
| `CLAIM_END_REMINDER` | `1h` | How long before a claim window closes the `end` reminder goes out. |
| `HEALTH_FAILURE_ALERT` | `15m` | Tell the admins when a chain's polls have been failing this long (and when it recovers). `0` = never. |
| `HEALTH_IDLE_ALERT` | `7d` | Tell the admins when a chain has seen no Boost event for this long. `0` = never. |
| `<CHAIN>_CHART_URL` | `https://web3.okx.com/token/<bsc\|ethereum\|base>/{token}` | Price-chart page behind the "📈 K线 Chart" alert button (`{token}` = token contract). Empty hides the button. |
| `CHAINS` | `bsc` | Comma-separated chains to watch. `bsc`, `eth` and `base` work with no other setting (the Boost factories are at the same addresses on all three); other chains need `<CHAIN>_RPC_URL` and explorer URLs. |
| `<CHAIN>_RPC_URL` (`RPC_URL` for bsc) | bsc: `https://bsc-rpc.publicnode.com`, eth: `https://ethereum-rpc.publicnode.com`, base: `https://base-rpc.publicnode.com` | Any EVM JSON-RPC endpoint that serves `eth_getLogs`. Use `{API_KEY}` placeholder for templating. One that refuses its API key at startup is replaced by the chain's free default, and the admins are told. |
| `<CHAIN>_RPC_API_KEY` (`RPC_API_KEY` for bsc) | — | Optional. Substituted into the RPC URL wherever `{API_KEY}` appears. |
| `FACTORY_ADDRESS` | `0x000310fa…EAfD3,0x00306cEF…3FC0` | Factory contract(s) to watch. Comma-separate to track several factories at once. |
| `POLL_INTERVAL` | `180` | Default seconds between polls. Override at runtime via `/interval`. |
| `MIN_POLL_INTERVAL` | `5` | Lower bound for `/interval`. |
| `MAX_POLL_INTERVAL` | `3600` | Upper bound for `/interval`. |
| `BLOCK_LOOKBACK` | `20` | Blocks to scan on first run when no state file exists |
| `MAX_BLOCK_RANGE` | `1000` | Blocks per poll and per `eth_getLogs` call (publicnode: at most `10000`). A span the RPC refuses is lowered to the limit it names. |
| `AUTO_SKIP_HISTORY` | `1` | When the saved block cursor is older than the history the RPC keeps, skip to the oldest block it serves and tell the admins. `0` = keep retrying until `/skip`. |
| `MAX_ALERT_AGE` | `24h` | Events older than this (found while catching up) are recorded but not pushed, claim times included, and get no reminders. `0` = push everything. |
| `CONFIRMATIONS` | `3` | Only scan blocks at least this many behind the head (reorgs, RPC backends trailing the head). |
| `MIN_TOKEN_AMOUNT` | `30000` | Initial broadcast threshold (in token units); skip broadcast when funding amount is below this. Override at runtime via `/minamount`. Applies to DistributorCreated, TimeSet and Withdrawn alerts; a TimeSet whose funding amount can't be determined is broadcast anyway rather than dropped. `/check` always shows the result. Set to `0` to disable. |
| `DISTRIBUTORS_FILE` | `.distributors.json` | Where the distributor → token map is persisted. |
| `BACKFILL_BLOCKS` | `0` | One-shot scan on startup to populate the distributor store with pre-existing distributors. `0` = skip. |
| `TIMESET_SCAN` | `auto` | `auto`: match TimeSet across the whole chain; poll the distributors in the store instead while the RPC requires an address (re-checked hourly) or for 10 minutes after 3 failures in a row. `address`: always poll only the distributors in the store. |
| `LOGS_ADDRESS_CHUNK` | `10` | Max addresses per `eth_getLogs` call when polling known distributors (publicnode: at most `10`). If the RPC refuses the count, the bot lowers it for the run and logs the value to use. |
| `STATE_FILE` | `.bot_state.json` | Where to persist `last_block` |
| `DEFAULT_LANG` | `zh` | Default UI language: `zh` or `en`. |
| `USER_LANG_FILE` | `.user_lang.json` | Where per-user `/lang` choices are stored. |
| `RUNTIME_CONFIG_FILE` | `.runtime_config.json` | Where the current `/interval` and `/minamount` values are stored. |
| `SUBSCRIBERS_FILE` | `.subscribers.json` | Where extra `/activate`-d chats are stored. |
| `FOOTER_BTN1_TEXT` / `FOOTER_BTN1_URL` | OKX rebate contact | Inline-button card appended to every broadcast. |
| `FOOTER_BTN2_TEXT` / `FOOTER_BTN2_URL` | Dune dashboard | Inline-button card appended to every broadcast. |
| `<CHAIN>_EXPLORER_TX` / `_ADDR` / `_TOKEN` (bare for bsc) | bscscan / etherscan / basescan | URL prefixes used in messages |

## RPC providers

The bot only needs a JSON-RPC endpoint — no BscScan / Etherscan API key
is required. Two ways to plug in credentials:

```ini
# A) Full URL inline
RPC_URL=https://bnb-mainnet.g.alchemy.com/v2/abc123def456

# B) Placeholder + separate key (cleaner for env vars / rotation)
RPC_URL=https://bnb-mainnet.g.alchemy.com/v2/{API_KEY}
RPC_API_KEY=abc123def456
```

Tested URL templates:

| Provider | URL template |
| --- | --- |
| Alchemy | `https://bnb-mainnet.g.alchemy.com/v2/{API_KEY}` |
| QuickNode | `https://your-endpoint.bsc.quiknode.pro/{API_KEY}/` |
| Ankr | `https://rpc.ankr.com/bsc/{API_KEY}` |
| GetBlock | `https://go.getblock.io/{API_KEY}` |
| NodeReal | `https://bsc-mainnet.nodereal.io/v1/{API_KEY}` |
| publicnode (default) | `https://bsc-rpc.publicnode.com` (no key) |

Ankr no longer answers without a key (`You must authenticate your request
with an API key`), and a key it doesn't know gets `401 API key not found`.
When the RPC you set refuses its key like that at startup, the bot logs the
node's reason and the variable to fix, runs the chain on its free default
(bsc, eth and base have one), sends the admins a private message and notes
it in `/status`, instead of skipping the chain — or exiting, when it was the
only one.

### Free BSC RPCs (tested 2026-12)

Tested with the bot's own queries: `DistributorCreated` from the two
factories, `TimeSet` by topic alone, and `TimeSet` + `Withdrawn` for lists
of distributor addresses.

| Endpoint (no key) | `eth_getLogs` | Verdict |
| --- | --- | --- |
| `https://bsc-rpc.publicnode.com` | ✅ with an address; up to 10 addresses and 10,000 blocks per call; ~6 weeks of history | **Default.** TimeSet switches to known distributors (see above). |
| `https://bsc-dataseed.binance.org` (BNB Chain's dataseed, like the old default `bsc-dataseed.bnbchain.org`) | ❌ every call: `limit exceeded` | Unusable: no alerts at all. |
| `bsc.drpc.org` | ⚠️ ranges of at most 100 blocks | Too small for `MAX_BLOCK_RANGE`. |
| `1rpc.io/bnb` | ⚠️ ranges of at most 50 blocks | Too small. |
| `rpc-bsc.48.club` | ⚠️ only the latest 250 blocks | Too small. |
| `bsc.meowrpc.com` | ❌ method not supported | Unusable. |
| `bsc-mainnet.public.blastapi.io` | ❌ rate-limited | Unusable. |

What publicnode's limits mean for the bot:

- **Addresses are required** (`-32701 Please specify an address`): the
  whole-chain TimeSet scan is refused, so `TIMESET_SCAN=auto` falls back to
  polling known distributors. Each poll costs `eth_blockNumber`, one
  `eth_getLogs` for the factories, and one per `LOGS_ADDRESS_CHUNK`
  distributors — about 16 calls for 133 distributors.
- **At most 10 addresses per call** (more is refused with HTTP 403): keep
  `LOGS_ADDRESS_CHUNK` at `10`. A bigger value left over from an older
  `.env` is lowered to 10 after the first refusal.
- **At most 10,000 blocks per call**: keep `MAX_BLOCK_RANGE` ≤ `10000`. A
  bigger value is lowered to 10,000 after the first refusal.
- **Limited history**: about 6 weeks on BSC (43 days, measured 2026-12), less
  on Ethereum and Base. Older blocks need a paid token (HTTP 403,
  `Archive requests require a personal token`). If the saved block cursor is
  older than that, the bot skips to the oldest block the node serves and tells
  the admins; with `AUTO_SKIP_HISTORY=0` polls keep failing until `/skip`
  (the admins get a health alert after `HEALTH_FAILURE_ALERT`). `/check` on a
  tx older than that (or one that doesn't exist) explains that the tx may be
  older than the node's history.

## Notes

- The bot decodes ERC-20 metadata via on-chain calls and caches it per
  token to keep per-event RPC usage low. The chain id is cached as well, so
  each `eth_call` is a single request.
- BSC is a proof-of-authority chain: the bot adds web3's POA middleware so
  block timestamps (the time shown in alerts) can be read.
