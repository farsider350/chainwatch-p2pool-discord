# ChainWatch Discord v2.1

Discord webhook monitor for Bitcoin-style coin nodes (JSON-RPC) and a P2Pool HTTP API.

## What it posts
**Nodes:** new blocks · difficulty changes (with a % threshold) · reorg/rollback warning · node unavailable/recovered · optional large mempool transactions. One webhook per coin.

**P2Pool:** periodic stats snapshot · new pool blocks · node warnings · version-transition and share-type changes · low-peer alert · API unavailable/recovered.

## Install
```bash
sudo apt update && sudo apt install -y python3 python3-venv
cd chainwatch-discord
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp config.example.yml config.yml && nano config.yml
python chainwatch.py --check --send-test   # verify nodes, P2Pool API and webhooks
python chainwatch.py                       # run
```
As a service: edit `chainwatch.service` (user + paths), copy to `/etc/systemd/system/`, then
`sudo systemctl daemon-reload && sudo systemctl enable --now chainwatch`. Logs: `journalctl -u chainwatch -f`.

## P2Pool endpoint
Set `api_url` (and `symbol`). `preset: v36` is built from the real JSON of a v36 merged-mining node
(`/global_stats`, `/local_stats`, `/version_signaling`, `/current_payouts`, `/recent_blocks`).

**Stats snapshot** (every `stats_interval_minutes`): pool/non-stale/network hashrate, stale rate, network and
minimum share difficulty, node hashrate and workers, efficiency, 1h stale rate and shares, share totals and orphans,
peers, block value, uptime, whale governor, version, share-chain height, share type, version status, payout addresses.

**Events** (new items only): pool blocks found (block number, miner, payout, time to find, luck, hash), new node
`warnings`, new `authority_announcements`.

**Watches** (value changes / thresholds): version transition status, active share type, whale governor on/off,
and an alert when `peers.outgoing` drops below 1, with a recovery message. Customise with `watches:` in the config.
Miner addresses are shortened in public posts (`APdZ1TQ5…WMvDuN (warehouse)`).

Other APIs: run `python chainwatch.py --probe http://HOST:PORT` to list endpoints and JSON shapes, then override
`stats_sources` / `events` / `watches`. `preset: classic` is the original forrestv p2pool; `custom` starts empty.
The bot only does read-only GETs. Never expose coin RPC publicly.

## Commands
| Command | Purpose |
|---|---|
| `python chainwatch.py` | run the monitor |
| `--check` | test every enabled node and P2Pool endpoint, print values, exit non-zero on failure |
| `--check --send-test` | also post a test message to each webhook |
| `--probe URL` | discover a P2Pool API's endpoints/JSON shapes |
| `--config PATH`, `-v` | alternate config file, debug logging |

## Behaviour
- First poll of each chain/event list is a silent baseline, so no historical flood. State lives in `state.json` (`CHAINWATCH_STATE` to relocate); keep it between restarts.
- Outage alerts fire after `failure_threshold` consecutive failures (default 3), then one "recovered" alert.
- Discord failures (rate limit, outage) never mark a node as down; unsent block alerts are retried next poll. 429s are retried using Discord's `retry_after`.
- Entry `name`s must be unique: they key the saved state.
- Block alerts show the coinbase total (reward **plus** fees). Large-tx alerts sum all outputs, including change, so enable carefully on busy nodes.

## What changed from v2
Fixed: P2Pool baseline never applied (first poll alerted old events); stats fetched every poll instead of on schedule; dropped alerts beyond the per-poll cap; `getblock` verbosity 2 failing on Dogecoin-style nodes; Discord failures aborting state updates (duplicate/looping block alerts) and showing nodes offline; difficulty alerting on every Dogecoin block; mempool baseline alerting on startup; missing User-Agent (Discord/Cloudflare can 403 `Python-urllib`).
Added: `--check`, `--probe`, classic P2Pool preset with formatters, config validation, failure threshold, graceful shutdown, systemd hardening.

**Config break:** the flat P2Pool keys (`stats_url`, `stats_fields`, `blocks_url`…) are replaced by `api_url`, `symbol`, `preset`, `stats_sources`, `events` and `watches`.
