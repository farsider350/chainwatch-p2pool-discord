#!/usr/bin/env python3
"""ChainWatch v2.1: Bitcoin-style node + P2Pool HTTP/JSON Discord monitor.

Run:      python chainwatch.py
Check:    python chainwatch.py --check [--send-test]
Discover: python chainwatch.py --probe http://HOST:PORT
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures
import json
import logging
import os
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

import yaml

VERSION = "2.1"
ROOT = Path(__file__).resolve().parent
STATE_FILE = Path(os.environ.get("CHAINWATCH_STATE", ROOT / "state.json"))
UA = f"ChainWatch/{VERSION}"  # Discord/Cloudflare reject the default Python-urllib UA
LOG = logging.getLogger("chainwatch")
STOP = threading.Event()
MISSING = object()
_WARNED: set[str] = set()
_last_saved = ""


# --------------------------------------------------------------------------- helpers
def now_iso():
    return datetime.now(timezone.utc).isoformat()


def warn_once(msg):
    if msg not in _WARNED:
        _WARNED.add(msg)
        LOG.warning(msg)


def get_path(obj, path, default=None):
    """Dotted JSON path with numeric list indexes. Empty path or '.' returns obj."""
    if path in (None, "", "."):
        return obj
    cur = obj
    for part in str(path).split("."):
        if isinstance(cur, list) and part.lstrip("-").isdigit():
            try:
                cur = cur[int(part)]
            except IndexError:
                return default
        elif isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return default
    return cur


def http_json(url, timeout=15):
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(8_000_000)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{url} -> HTTP {e.code}") from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"{url} -> {e.reason}") from None
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        raise RuntimeError(f"{url} -> response is not JSON") from None


# --------------------------------------------------------------------------- formatting
def fmt_hashrate(v):
    v = float(v)
    for unit in ("H/s", "kH/s", "MH/s", "GH/s", "TH/s", "PH/s"):
        if abs(v) < 1000:
            return f"{v:,.2f} {unit}"
        v /= 1000
    return f"{v:,.2f} EH/s"


def fmt_duration(sec):
    d, r = divmod(int(float(sec)), 86400)
    h, r = divmod(r, 3600)
    m, s = divmod(r, 60)
    parts = [f"{d}d" if d else "", f"{h}h" if h or d else "", f"{m}m" if m or h or d else "", f"{s}s"]
    return " ".join(p for p in parts if p)


def fmt_number(v):
    v = float(v)
    if abs(v) >= 1000:
        return f"{v:,.0f}"
    return f"{v:.4f}".rstrip("0").rstrip(".") or "0"


def fmt_coin(amount, symbol=""):
    return (f"{amount:,.8f}".rstrip("0").rstrip(".") + f" {symbol}").strip()


def fmt_miner(value):
    """'ADDR,MERGEDADDR.worker' -> 'ADDR12…abcd (worker)'. Keeps public posts short."""
    addrs, sep, worker = str(value).rpartition(".")
    if not sep:
        addrs, worker = str(value), ""
    first = addrs.split(",")[0]
    short = first if len(first) <= 16 else f"{first[:8]}…{first[-6:]}"
    return f"{short} ({worker})" if worker else short


def apply_format(value, fmt):
    """Returns (text, is_code). Never raises: falls back to str(value).
    fmt is a name, optionally with an argument: 'coin:AUS', 'satoshi:AUS'."""
    name, _, arg = (fmt or "raw").partition(":")
    try:
        if name == "hashrate":
            return fmt_hashrate(value), True
        if name == "sum_hashrate":
            vals = value.values() if isinstance(value, dict) else value
            return fmt_hashrate(sum(float(x) for x in vals)), True
        if name == "percent":  # fraction 0..1 -> %
            return f"{float(value) * 100:.2f}%", True
        if name == "pct":  # already a percentage
            return f"{float(value):.2f}%", True
        if name == "number":
            return fmt_number(value), True
        if name == "count":
            return str(len(value)) if isinstance(value, (list, dict)) else str(value), True
        if name == "duration":
            return fmt_duration(value), True
        if name == "coin":
            return fmt_coin(float(value), arg), True
        if name == "satoshi":  # integer base units (1e-8) -> coin
            return fmt_coin(float(value) / 1e8, arg), True
        if name == "bool":
            return ("Yes" if value else "No"), True
        if name == "miner":
            return fmt_miner(value), True
        if name == "timestamp":
            ts = float(value)
            ts = ts / 1000 if ts > 1e11 else ts
            return f"<t:{int(ts)}:R>", False
    except (TypeError, ValueError):
        pass
    return (json.dumps(value) if isinstance(value, (dict, list)) else str(value)), True


def field(name, value, inline=True):
    if value is None or value == "":
        value = "N/A"
    return {"name": str(name)[:256], "value": str(value)[:1024], "inline": inline}


def render_field(spec, value):
    text, code = apply_format(value, spec.get("format", "raw"))
    return field(spec.get("label", spec.get("path", "?")), f"`{text}`" if code else text, spec.get("inline", True))


# --------------------------------------------------------------------------- discord
def discord(webhook, title, description="", fields=None, color=0x3498DB):
    if not webhook or "CHANGE_ME" in webhook:
        LOG.debug("webhook not configured; skipped: %s", title)
        return
    embed = {"title": title[:256], "description": description[:4000], "color": color,
             "timestamp": now_iso(), "footer": {"text": f"ChainWatch {VERSION}"}}
    if fields:
        embed["fields"] = fields[:25]
    body = json.dumps({"embeds": [embed]}).encode()
    headers = {"Content-Type": "application/json", "User-Agent": UA}
    for attempt in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(webhook, body, headers), timeout=15):
                return
        except urllib.error.HTTPError as e:
            text = e.read().decode(errors="replace")
            if e.code == 429 and attempt < 2:  # rate limited: honour retry_after
                try:
                    wait = float(json.loads(text).get("retry_after", 1))
                except ValueError:
                    wait = 1.0
                STOP.wait(min(wait, 30) + 0.2)
                continue
            raise RuntimeError(f"Discord HTTP {e.code}: {text[:200]}") from None


def notify(webhook, title, description="", fields=None, color=0x3498DB):
    """discord() that never raises. Returns True if sent (or webhook unconfigured)."""
    try:
        discord(webhook, title, description, fields, color)
        return True
    except Exception as e:  # noqa: BLE001
        LOG.error("Discord send failed (%s): %s", title, e)
        return False


# --------------------------------------------------------------------------- state
def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except FileNotFoundError:
        return {}
    except ValueError:
        bad = STATE_FILE.with_suffix(".corrupt")
        STATE_FILE.replace(bad)
        LOG.error("state file was corrupt; moved to %s and starting fresh", bad)
        return {}


def save_state(state):
    global _last_saved
    data = json.dumps(state, indent=2, sort_keys=True)
    if data == _last_saved:
        return
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(data)
    tmp.replace(STATE_FILE)
    _last_saved = data


# --------------------------------------------------------------------------- node RPC
class RPC:
    def __init__(self, cfg):
        self.cfg = cfg
        self.url = cfg["rpc_url"].rstrip("/")
        self.counter = 0
        self._block_mode = None  # remembers whether getblock takes verbosity 2 or bool

    def call(self, method, params=None):
        self.counter += 1
        if self.cfg.get("rpc_cookie"):
            auth = Path(self.cfg["rpc_cookie"]).expanduser().read_text().strip()
        else:
            auth = f'{self.cfg.get("rpc_user", "")}:{self.cfg.get("rpc_password", "")}'
        headers = {"Content-Type": "application/json", "User-Agent": UA,
                   "Authorization": "Basic " + base64.b64encode(auth.encode()).decode()}
        payload = json.dumps({"jsonrpc": "1.0", "id": self.counter, "method": method, "params": params or []}).encode()
        try:
            with urllib.request.urlopen(urllib.request.Request(self.url, payload, headers),
                                        timeout=int(self.cfg.get("rpc_timeout", 15))) as r:
                result = json.loads(r.read())
        except urllib.error.HTTPError as e:
            # Bitcoin-style nodes return HTTP 500 with a JSON error body
            body = e.read().decode(errors="replace")
            try:
                err = json.loads(body).get("error")
            except ValueError:
                err = None
            raise RuntimeError(f"{method}: {err}" if err else f"RPC HTTP {e.code}: {body[:200]}") from None
        if result.get("error"):
            raise RuntimeError(f"{method}: {result['error']}")
        return result.get("result")

    def getblock(self, block_hash):
        """Old Dogecoin/Bitcoin forks only accept a bool verbosity; newer ones accept 2."""
        modes = [self._block_mode] if self._block_mode is not None else [2, True]
        last = None
        for mode in modes:
            try:
                blk = self.call("getblock", [block_hash, mode])
                self._block_mode = mode
                return blk
            except RuntimeError as e:
                last = e
        raise last


def coinbase_total(rpc, block):
    txs = block.get("tx") or []
    if not txs:
        return None
    cb = txs[0]
    if isinstance(cb, str):  # verbosity-1 style: tx list holds txids only
        cb = rpc.call("getrawtransaction", [cb, 1])
    return sum(float(o.get("value", 0)) for o in cb.get("vout", []))


def announce_block(coin, rpc, height, block_hash, difficulty):
    block = rpc.getblock(block_hash)
    sym = coin.get("symbol", coin["name"])
    try:
        cb = coinbase_total(rpc, block)
        reward = fmt_coin(cb, sym) if cb is not None else "N/A"
    except Exception as e:  # noqa: BLE001
        LOG.debug("coinbase lookup failed: %s", e)
        reward = "N/A"
    fields = [
        field("Height", f"`{height:,}`"),
        field("Transactions", f"`{len(block.get('tx') or []):,}`"),
        field("Difficulty", f"`{fmt_number(difficulty)}`" if difficulty is not None else "N/A"),
        field("Coinbase total (reward + fees)", f"`{reward}`", False),
        field("Block hash", f"`{block_hash}`", False),
    ]
    if block.get("time"):
        fields.insert(3, field("Block time", f"<t:{int(block['time'])}:R>"))
    if coin.get("block_explorer"):
        fields.append(field("Explorer", f"[View block]({coin['block_explorer'].rstrip('/')}/{height})", False))
    return notify(coin["webhook"], f"🟢 {coin['name']} — New block", "A new block has been detected.", fields, 0x2ECC71)


def scan_mempool(coin, rpc, node, ev):
    name, sym = coin["name"], coin.get("symbol", coin["name"])
    current = rpc.call("getrawmempool") or []
    known = node.get("mempool")
    if known is None:  # first scan is a silent baseline
        node["mempool"] = current
        return
    known = set(known)
    threshold = float(ev.get("large_tx_threshold", 100))
    alerts_left = int(ev.get("max_mempool_alerts_per_poll", 5))
    scanned = set()
    for txid in [t for t in current if t not in known][: int(ev.get("max_tx_lookups_per_poll", 50))]:
        scanned.add(txid)
        try:
            tx = rpc.call("getrawtransaction", [txid, 1])
            total = sum(float(o.get("value", 0)) for o in tx.get("vout", []))
        except Exception as e:  # noqa: BLE001
            LOG.debug("tx %s: %s", txid, e)
            continue
        if total >= threshold and alerts_left > 0:
            alerts_left -= 1
            notify(coin["webhook"], f"🐋 {name} — Large mempool transaction",
                   f"Output total: **{total:,.8f} {sym}** (includes change outputs)",
                   [field("Transaction", f"`{txid}`", False)])
    # keep only txs still in the mempool that we've seen; unscanned ones stay "new" for next poll
    node["mempool"] = [t for t in current if t in known or t in scanned]


def process_chain(coin, rpc, state):
    name, ev, hook = coin["name"], coin.get("events", {}), coin["webhook"]
    info = rpc.call("getblockchaininfo")
    height, tip = int(info["blocks"]), info.get("bestblockhash")
    difficulty = info.get("difficulty")
    if difficulty is None:
        try:
            difficulty = rpc.call("getdifficulty")
        except Exception:  # noqa: BLE001
            difficulty = None
    node = state.setdefault("chains", {}).setdefault(name, {})
    last = node.get("height")
    if last is None:
        node.update(height=height, hash=tip, difficulty=difficulty)
        LOG.info("%s baseline at height %d", name, height)
        return
    last = int(last)

    # reorg / rollback detection against the tip we stored last time
    reorged = height < last
    if not reorged and node.get("hash"):
        try:
            reorged = rpc.call("getblockhash", [last]) != node["hash"]
        except Exception as e:  # noqa: BLE001
            LOG.warning("%s reorg check: %s", name, e)
    if reorged:
        notify(hook, f"⚠️ {name} — Reorganization",
               f"Chain no longer matches the last seen tip (height {last:,} → {height:,}).", color=0xE67E22)
        node.update(height=height, hash=tip)
        return

    if ev.get("new_blocks", True) and height > last:
        cap = max(1, int(ev.get("max_catchup_blocks", 5)))
        first = max(last + 1, height - cap + 1)
        if first > last + 1:
            notify(hook, f"ℹ️ {name} — Blocks skipped", f"{first - last - 1:,} older blocks were not announced.", color=0x95A5A6)
            node.update(height=first - 1)
        for h in range(first, height + 1):
            bh = rpc.call("getblockhash", [h])
            if not announce_block(coin, rpc, h, bh, difficulty):
                return  # Discord problem: keep state so the rest is retried, don't mark node offline
            node.update(height=h, hash=bh)

    if difficulty is not None:
        ref = node.get("difficulty")
        if ev.get("difficulty_changes", True) and ref:
            pct = (difficulty - ref) / ref * 100
            if difficulty != ref and abs(pct) >= float(ev.get("difficulty_change_pct", 5)):
                if notify(hook, f"📈 {name} — Difficulty changed",
                          f"`{fmt_number(ref)}` → `{fmt_number(difficulty)}` ({pct:+.2f}%)", color=0x9B59B6):
                    node["difficulty"] = difficulty
        else:
            node["difficulty"] = difficulty

    node.update(height=height, hash=tip)
    if ev.get("large_transactions", False):
        try:
            scan_mempool(coin, rpc, node, ev)
        except Exception as e:  # noqa: BLE001
            LOG.warning("%s mempool scan: %s", name, e)


# --------------------------------------------------------------------------- P2Pool
def _f(label, path, fmt="raw", inline=True):
    return {"label": label, "path": path, "format": fmt, "inline": inline}


def v36_preset(sym):
    """P2Pool v36 merged-mining fork (verified against a live AUS+DOGE node's JSON)."""
    return {
        "stats_sources": [
            {"path": "/global_stats", "fields": [
                _f("Pool hashrate", "pool_hash_rate", "hashrate"),
                _f("Non-stale hashrate", "pool_nonstale_hash_rate", "hashrate"),
                _f("Pool stale rate", "pool_stale_prop", "percent"),
                _f("Network hashrate", "network_hashrate", "hashrate"),
                _f("Network difficulty", "network_block_difficulty", "number"),
                _f("Min share difficulty", "min_difficulty", "number")]},
            {"path": "/local_stats", "fields": [
                _f("Node hashrate", "miner_hash_rates", "sum_hashrate"),
                _f("Workers", "miner_hash_rates", "count"),
                _f("Efficiency", "efficiency", "percent"),
                _f("Stale rate (1h)", "my_stale_proportions_in_last_hour.stale", "percent"),
                _f("Shares (1h)", "my_share_counts_in_last_hour.shares", "number"),
                _f("Shares (total)", "shares.total", "number"),
                _f("Shares (orphan)", "shares.orphan", "number"),
                _f("Peers out", "peers.outgoing", "number"),
                _f("Peers in", "peers.incoming", "number"),
                _f("Block value", "block_value", "coin:" + sym),
                _f("Uptime", "uptime", "duration"),
                _f("Whale governor active", "whale.active", "bool"),
                _f("Version", "version")]},
            {"path": "/version_signaling", "fields": [
                _f("Share chain height", "chain_height", "number"),
                _f("Share type", "current_share_name"),
                _f("Version status", "status")]},
            {"path": "/current_payouts", "fields": [_f("Payout addresses", "", "count")]},
        ],
        "events": {
            "blocks": {
                "path": "/recent_blocks", "list_path": "", "id_fields": ["hash"], "sort_by": "ts",
                "fields": [
                    _f("Block", "number", "number"), _f("Found", "ts", "timestamp"),
                    _f("Miner", "miner", "miner"), _f("Miner payout", "miner_payout", "satoshi:" + sym),
                    _f("Time to find", "time_to_find", "duration"), _f("Luck", "luck", "pct"),
                    _f("Network difficulty", "network_difficulty", "number"), _f("Status", "status"),
                    _f("Block hash", "hash", inline=False)]},
            "warnings": {  # strings in /local_stats "warnings"; re-alerts if one clears and returns
                "path": "/local_stats", "list_path": "warnings", "forget_missing": True,
                "title": "Pool warning", "emoji": "⚠️", "color": 0xE67E22, "max_alerts_per_poll": 3},
            "announcements": {
                "path": "/version_signaling", "list_path": "authority_announcements", "forget_missing": True,
                "title": "Authority announcement", "emoji": "📢", "color": 0x9B59B6},
        },
        "watches": [
            {"path": "/version_signaling", "field": "status", "label": "Version transition status",
             "title": "Share version transition", "emoji": "🔀"},
            {"path": "/version_signaling", "field": "current_share_name", "label": "Active share type", "emoji": "🔀"},
            {"path": "/local_stats", "field": "whale.active", "label": "Whale governor", "format": "bool", "emoji": "🛡️"},
            {"path": "/local_stats", "field": "peers.outgoing", "label": "Outgoing peers", "format": "number",
             "alert_below": 1, "title": "No outgoing peers", "ok_title": "Outgoing peers restored", "emoji": "🔌"},
        ],
    }


def classic_preset(sym):
    """Original forrestv p2pool web endpoints."""
    return {
        "stats_sources": [
            {"path": "/global_stats", "fields": [
                _f("Pool hashrate", "pool_hash_rate", "hashrate"), _f("Pool stale rate", "pool_stale_prop", "percent"),
                _f("Network difficulty", "network_block_difficulty", "number")]},
            {"path": "/local_stats", "fields": [
                _f("Node hashrate", "miner_hash_rates", "sum_hashrate"), _f("Workers", "miner_hash_rates", "count"),
                _f("Shares (total)", "shares.total", "number"), _f("Peers out", "peers.outgoing", "number"),
                _f("Uptime", "uptime", "duration")]},
        ],
        "events": {"blocks": {"path": "/recent_blocks", "id_fields": ["hash"], "sort_by": "ts",
                              "fields": [_f("Block", "number", "number"), _f("Found", "ts", "timestamp"),
                                         _f("Block hash", "hash", inline=False)]}},
        "watches": [],
    }


PRESETS = {"v36": v36_preset, "classic": classic_preset}
EVENT_STYLE = {"blocks": ("Pool block found", "⛏️", 0x2ECC71),
               "shares": ("New P2Pool share", "🧩", 0x1ABC9C),
               "payouts": ("Payout detected", "💰", 0xF1C40F)}
SEEN_CAP = 5000


def make_url(base, path):
    return path if re.match(r"^https?://", path) else urljoin(base.rstrip("/") + "/", path.lstrip("/"))


def resolve_pool(pool):
    name = pool.get("preset", "v36")
    preset = PRESETS[name](str(pool.get("symbol", ""))) if name in PRESETS else {}
    events = {k: dict(v) for k, v in preset.get("events", {}).items()}
    for k, v in (pool.get("events") or {}).items():
        if v in (False, None):
            events.pop(k, None)  # `blocks: false` switches an event off
        elif isinstance(v, dict):
            events[k] = {**events.get(k, {}), **v}
    return {"base": pool.get("api_url", "").rstrip("/"),
            "sources": pool.get("stats_sources", preset.get("stats_sources", [])),
            "events": events,
            "watches": pool.get("watches", preset.get("watches", []))}


def make_fetch(res, timeout):
    """Per-poll cached fetcher: each URL is requested at most once per poll."""
    cache = {}

    def fetch(path):
        if path not in cache:
            try:
                cache[path] = (True, http_json(make_url(res["base"], path), timeout))
            except Exception as e:  # noqa: BLE001
                cache[path] = (False, e)
        ok, v = cache[path]
        if not ok:
            raise v
        return v
    fetch.cache = cache
    return fetch


def build_stats(res, fetch):
    """Returns (fields, errors). Raises only if every source failed."""
    fields, errors, ok = [], [], 0
    for src in res["sources"]:
        try:
            data = fetch(src["path"])
        except Exception as e:  # noqa: BLE001
            errors.append(str(e))
            continue
        ok += 1
        specs = src.get("fields")
        if not specs:
            fields.append(field(src["path"], f"```json\n{json.dumps(data)[:900]}\n```", False))
            continue
        for spec in specs:
            val = get_path(data, spec.get("path"), MISSING)
            if val is not MISSING:
                fields.append(render_field(spec, val))
    if res["sources"] and ok == 0:
        raise RuntimeError("; ".join(errors))
    return fields, errors


def event_id(item, id_fields):
    if isinstance(item, (str, int, float)):
        return str(item)
    for p in id_fields:
        v = get_path(item, p, None)
        if v is not None and p not in ("", "."):
            return str(v)
    return json.dumps(item, sort_keys=True)[:300]


def normalise_items(data, list_path):
    items = get_path(data, list_path, None)
    if isinstance(items, dict):  # {"addr": amount} style -> [{"key": addr, "value": amount}]
        items = [{"key": k, **(v if isinstance(v, dict) else {"value": v})} for k, v in items.items()]
    return items if isinstance(items, list) else None


def sort_key(item, path):
    try:
        return float(get_path(item, path, 0) or 0)
    except (TypeError, ValueError):
        return 0.0


def event_embed_fields(item, ecfg):
    if not isinstance(item, dict):
        return []
    if ecfg.get("fields"):
        out = []
        for spec in ecfg["fields"]:
            v = get_path(item, spec.get("path"), MISSING)
            if v is not MISSING:
                out.append(render_field(spec, v))
        return out
    return [field(k, f"`{v}`", len(str(v)) < 40) for k, v in item.items()
            if not isinstance(v, (dict, list))][:8]  # no field spec: first scalar values


def process_event(name, hook, section, ecfg, data, ps):
    items = normalise_items(data, ecfg.get("list_path", ""))
    if items is None:
        warn_once(f"{name}: {section}: {ecfg['path']} (list_path '{ecfg.get('list_path', '')}') is not a list")
        return
    id_fields = ecfg.get("id_fields", ["hash", "id", "txid", "share_hash", "block_hash", "key"])
    pairs = [(event_id(i, id_fields), i) for i in items]
    seen = ps.get(section)
    if seen is None:  # first successful poll = baseline, no historical flood
        keep = sorted(pairs, key=lambda p: sort_key(p[1], ecfg["sort_by"])) if ecfg.get("sort_by") else pairs
        ps[section] = [i for i, _ in keep][-SEEN_CAP:]
        return
    current = {i for i, _ in pairs}
    if ecfg.get("forget_missing"):  # item that disappears may alert again if it returns
        seen = [i for i in seen if i in current]
    seen_set = set(seen)
    fresh = [(i, it) for i, it in pairs if i not in seen_set]
    if ecfg.get("sort_by"):
        fresh.sort(key=lambda p: sort_key(p[1], ecfg["sort_by"]))  # oldest first
    title, emoji, color = EVENT_STYLE.get(section, (section.title(), "🔔", 0x3498DB))
    title, emoji, color = ecfg.get("title", title), ecfg.get("emoji", emoji), ecfg.get("color", color)
    cap, done = int(ecfg.get("max_alerts_per_poll", 5)), []
    for ident, item in fresh[:cap]:
        desc = item if isinstance(item, str) else ""
        if not notify(hook, f"{emoji} {name} — {title}", desc, event_embed_fields(item, ecfg), color):
            break
        done.append(ident)
    else:
        extra = fresh[cap:]
        if extra:
            notify(hook, f"{emoji} {name} — {title}", f"…and {len(extra)} more new item(s).", color=color)
            done += [i for i, _ in extra]
    ps[section] = (seen + done)[-SEEN_CAP:]


def process_watches(name, hook, res, ps, fetch):
    """Value-change alerts, or threshold alerts (alert_below / alert_above) with a recovery message."""
    ws = ps.setdefault("watch", {})
    for w in res["watches"]:
        key = w.get("key") or f'{w["path"]}:{w["field"]}'
        try:
            val = get_path(fetch(w["path"]), w["field"], MISSING)
        except Exception:  # noqa: BLE001  (failure is already recorded by fetch)
            continue
        if val is MISSING:
            warn_once(f"{name}: watch {key}: field not found")
            continue
        label, fmt, emoji = w.get("label", w["field"]), w.get("format", "raw"), w.get("emoji", "🔔")
        shown = apply_format(val, fmt)[0]
        if "alert_below" in w or "alert_above" in w:
            try:
                v = float(val)
            except (TypeError, ValueError):
                continue
            below, above = w.get("alert_below"), w.get("alert_above")
            breach = (below is not None and v < float(below)) or (above is not None and v > float(above))
            was = bool(ws.get(key, False))
            limit = f"below `{below}`" if below is not None and v < float(below) else f"above `{above}`"
            if breach and not was:
                if notify(hook, f"{emoji} {name} — {w.get('title', label + ' alert')}",
                          f"{label} is `{shown}` ({limit}).", color=0xE74C3C):
                    ws[key] = True
            elif was and not breach:
                if notify(hook, f"🟢 {name} — {w.get('ok_title', label + ' back to normal')}",
                          f"{label} is `{shown}`.", color=0x2ECC71):
                    ws[key] = False
        elif key not in ws:
            ws[key] = val  # silent baseline
        elif val != ws[key]:
            before = apply_format(ws[key], fmt)[0]
            if notify(hook, f"{emoji} {name} — {w.get('title', label + ' changed')}",
                      f"{label}: `{before}` → `{shown}`", color=w.get("color", 0x3498DB)):
                ws[key] = val


def process_p2pool(pool, state):
    name, hook = pool["name"], pool["webhook"]
    timeout, res = int(pool.get("http_timeout", 10)), resolve_pool(pool)
    fetch = make_fetch(res, timeout)
    ps = state.setdefault("p2pool", {}).setdefault(name, {})
    now = time.time()

    interval = int(pool.get("stats_interval_minutes", 15))
    if interval > 0 and res["sources"] and ps.get("next_stats", 0) <= now:
        fields, errs = build_stats(res, fetch)
        for e in errs:
            warn_once(f"{name}: stats source failed: {e}")
        if fields and notify(hook, f"📊 {name} — P2Pool statistics", "Periodic pool snapshot.", fields, 0x2980B9):
            ps["next_stats"] = now + interval * 60

    for section, ecfg in res["events"].items():
        try:
            data = fetch(ecfg["path"])
        except Exception:  # noqa: BLE001
            continue
        process_event(name, hook, section, ecfg, data, ps)
    process_watches(name, hook, res, ps, fetch)

    good = [v for ok, v in fetch.cache.values() if ok]
    errs = [str(v) for ok, v in fetch.cache.values() if not ok]
    if not good:
        if errs:
            raise RuntimeError("; ".join(errs))
        if res["sources"]:  # nothing due this poll: cheap liveness check so outages are noticed
            fetch(res["sources"][0]["path"])
        return
    for e in errs:
        warn_once(f"{name}: endpoint failed: {e}")


# --------------------------------------------------------------------------- scheduler
def health_entry(state, key):
    h = state.setdefault("health", {}).get(key)
    if not isinstance(h, dict):  # older state files stored a bare bool
        h = {"down": h is False, "fails": 0}
        state["health"][key] = h
    return h


def run_target(kind, cfg, fn, state, default_threshold):
    name, hook = cfg["name"], cfg.get("webhook")
    h = health_entry(state, f"{kind}:{name}")
    label = "node" if kind == "chain" else "P2Pool API"
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        h["fails"] += 1
        LOG.error("%s %s: %s", name, label, e)
        if h["fails"] >= int(cfg.get("failure_threshold", default_threshold)) and not h["down"]:
            if notify(hook, f"🔴 {name} {label} unavailable", f"Check failed {h['fails']} times. Retrying.\n```{str(e)[:300]}```", color=0xE74C3C):
                h["down"] = True
        return
    if h["down"]:
        notify(hook, f"🟢 {name} {label} recovered", "Responding again.", color=0x2ECC71)
    h["down"], h["fails"] = False, 0


def run(config):
    state = load_state()
    coins = [c for c in config.get("coins") or [] if c.get("enabled", True)]
    pools = [p for p in config.get("p2pools") or [] if p.get("enabled", True)]
    rpcs = {c["name"]: RPC(c) for c in coins}
    poll = max(5, int(config.get("poll_interval", 15)))
    threshold = int(config.get("failure_threshold", 3))
    nxt: dict[str, float] = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: STOP.set())
    LOG.info("ChainWatch %s started: %d node(s), %d P2Pool(s)", VERSION, len(coins), len(pools))
    while not STOP.is_set():
        now = time.time()
        for c in coins:
            if nxt.get("c:" + c["name"], 0) <= now:
                nxt["c:" + c["name"]] = now + poll
                run_target("chain", c, lambda c=c: process_chain(c, rpcs[c["name"]], state), state, threshold)
        for p in pools:
            if nxt.get("p:" + p["name"], 0) <= now:
                nxt["p:" + p["name"]] = now + int(p.get("poll_seconds", 30))
                run_target("p2pool", p, lambda p=p: process_p2pool(p, state), state, threshold)
        save_state(state)
        STOP.wait(1)
    save_state(state)
    LOG.info("stopped")


# --------------------------------------------------------------------------- config / CLI
def load_config(path):
    try:
        config = yaml.safe_load(Path(path).read_text()) or {}
    except FileNotFoundError:
        sys.exit(f"Config not found: {path}\nCopy config.example.yml to config.yml first.")
    except yaml.YAMLError as e:
        sys.exit(f"Config is not valid YAML: {e}")
    errors, seen = [], set()
    for kind, req in (("coins", ("name", "rpc_url", "webhook")), ("p2pools", ("name", "api_url", "webhook"))):
        for i, item in enumerate(config.get(kind) or []):
            if not isinstance(item, dict):
                errors.append(f"{kind}[{i}] must be a mapping")
                continue
            for k in req:
                if not item.get(k):
                    errors.append(f"{kind}[{i}] ({item.get('name', '?')}): missing '{k}'")
            if kind == "p2pools" and item.get("preset", "v36") not in (*PRESETS, "custom"):
                errors.append(f"p2pools[{i}]: preset must be one of {', '.join(PRESETS)} or custom")
            if item.get("name") in seen:
                errors.append(f"duplicate name '{item['name']}' (names key the saved state)")
            seen.add(item.get("name"))
            if item.get("enabled", True) and "CHANGE_ME" in json.dumps(item):
                LOG.warning("%s '%s' still contains CHANGE_ME values", kind, item.get("name"))
    if errors:
        sys.exit("Config errors:\n  - " + "\n  - ".join(errors))
    return config


def cmd_check(config, send_test):
    bad = 0
    for c in [c for c in config.get("coins") or [] if c.get("enabled", True)]:
        try:
            info = RPC(c).call("getblockchaininfo")
            print(f"[OK]   {c['name']}: chain={info.get('chain')} height={info.get('blocks'):,} difficulty={info.get('difficulty')}")
        except Exception as e:  # noqa: BLE001
            bad += 1
            print(f"[FAIL] {c['name']}: {e}")
        if send_test:
            print("       discord:", "sent" if notify(c["webhook"], f"✅ {c['name']} test", "ChainWatch webhook works.") else "FAILED")
    for p in [p for p in config.get("p2pools") or [] if p.get("enabled", True)]:
        res = resolve_pool(p)
        fetch = make_fetch(res, int(p.get("http_timeout", 10)))
        try:
            fields, errs = build_stats(res, fetch)
            print(f"[OK]   {p['name']} stats ({len(fields)} fields)")
            for f in fields:
                print(f"         {f['name']}: {f['value']}")
            for e in errs:
                bad += 1
                print(f"[FAIL] stats source: {e}")
        except Exception as e:  # noqa: BLE001
            bad += 1
            print(f"[FAIL] {p['name']} stats: {e}\n       Run: python chainwatch.py --probe {res['base']}")
        for section, ecfg in res["events"].items():
            try:
                items = normalise_items(fetch(ecfg["path"]), ecfg.get("list_path", ""))
                print(f"[OK]   {p['name']} event '{section}': " + (f"{len(items)} item(s) currently listed" if items is not None else "NOT A LIST (check list_path)"))
                bad += items is None
            except Exception as e:  # noqa: BLE001
                bad += 1
                print(f"[FAIL] {p['name']} event '{section}': {e}")
        for w in res["watches"]:
            try:
                val = get_path(fetch(w["path"]), w["field"], MISSING)
                if val is MISSING:
                    bad += 1
                    print(f"[FAIL] watch {w['path']} {w['field']}: field not found")
                else:
                    print(f"[OK]   watch {w.get('label', w['field'])}: now `{apply_format(val, w.get('format', 'raw'))[0]}`")
            except Exception as e:  # noqa: BLE001
                bad += 1
                print(f"[FAIL] watch {w['path']}: {e}")
        if send_test:
            print("       discord:", "sent" if notify(p["webhook"], f"✅ {p['name']} test", "ChainWatch webhook works.") else "FAILED")
    return 1 if bad else 0


PROBE_PATHS = ["/", "/global_stats", "/local_stats", "/current_payouts", "/recent_blocks", "/fee", "/uptime",
               "/connected_miners", "/users", "/web/currency_info", "/web/best_share_hash", "/web/heads",
               "/peer_addresses", "/node_info", "/version", "/health", "/status", "/stats", "/metrics",
               "/api", "/api/stats", "/api/pool_stats", "/api/pool", "/api/blocks", "/api/miners",
               "/api/payouts", "/api/shares", "/blocks", "/miners", "/payouts", "/shares"]


def _tname(v):
    if isinstance(v, dict):
        return f"object({len(v)})"
    if isinstance(v, list):
        return f"list({len(v)})"
    return "null" if v is None else type(v).__name__


def shape(v):
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{k}: {_tname(x)}" for k, x in list(v.items())[:25]) + (" …" if len(v) > 25 else "") + " }"
    if isinstance(v, list):
        return f"list of {len(v)}" + (f", first item = {shape(v[0])}" if v else "")
    return repr(v)[:120]


def _probe_one(base, path):
    url = make_url(base, path)
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json,*/*"})
    try:
        with urllib.request.urlopen(req, timeout=6) as r:
            return path, r.status, r.headers.get("Content-Type", ""), r.read(300_000)
    except urllib.error.HTTPError as e:
        return path, e.code, "", b""
    except Exception as e:  # noqa: BLE001
        return path, None, str(getattr(e, "reason", e)), b""


def cmd_probe(base):
    base = base.rstrip("/")
    print(f"Probing {base} …\n")
    with concurrent.futures.ThreadPoolExecutor(8) as ex:
        results = list(ex.map(lambda p: _probe_one(base, p), PROBE_PATHS))
    if all(status is None for _, status, _, _ in results):
        print(f"Could not connect to {base}: {results[0][2]}\nCheck the host/port, that the P2Pool web server is running, and the firewall.")
        return 1
    hints: set[str] = set()
    for path, status, ctype, body in results:
        if status != 200:
            continue
        print(f"GET {path}  ->  200  {ctype}")
        text = body.decode("utf-8", "replace")
        try:
            print("    JSON:", shape(json.loads(text)))
        except ValueError:
            print("    (not JSON) " + re.sub(r"\s+", " ", text)[:200])
            hints.update(re.findall(r"""["'`](/[A-Za-z0-9_\-./]{2,60})["'`]""", text))
    found = [p for p, s, _, _ in results if s == 200]
    print(f"\n{len(found)} of {len(PROBE_PATHS)} common paths answered: {', '.join(found) or 'none'}")
    hints = {h for h in hints if h not in PROBE_PATHS and not re.search(r"\.(js|css|png|ico|svg|woff2?)$", h)}
    if hints:
        print("Paths mentioned in the page source (try these):\n  " + "\n  ".join(sorted(hints)[:40]))
    print("\nNext: put the JSON paths you want into config.yml (stats_sources / events), then run --check.")
    return 0


def main():
    ap = argparse.ArgumentParser(description="ChainWatch Discord monitor")
    ap.add_argument("--config", default=os.environ.get("CHAINWATCH_CONFIG", str(ROOT / "config.yml")))
    ap.add_argument("--check", action="store_true", help="test RPC nodes and P2Pool APIs, then exit")
    ap.add_argument("--send-test", action="store_true", help="with --check: also post a test message to each webhook")
    ap.add_argument("--probe", metavar="URL", help="discover a P2Pool API's endpoints and JSON shapes, then exit")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    if args.probe:
        sys.exit(cmd_probe(args.probe))
    config = load_config(args.config)
    if args.check:
        sys.exit(cmd_check(config, args.send_test))
    run(config)


if __name__ == "__main__":
    main()
