#!/usr/bin/env python3
"""
New-coin PAPER trading bot: Solana, BNB Chain, Ethereum.

- Finds newly listed tokens via DexScreener (free, no key).
- Keeps only tokens with market cap >= $100k and liquidity >= $20k (configurable).
- Runs a security check before every entry (GoPlus for BNB/ETH, RugCheck for Solana).
  If a check cannot be completed, the token is SKIPPED (fail closed).
- Applies take-profit, stop-loss, trailing stop, time stop, liquidity-drop exit
  and a daily loss limit.
- Trades with VIRTUAL money only. No wallet, no private key, no real orders.

Usage:
    pip install -r requirements.txt
    python bot.py            # run forever (paper mode)
    python bot.py --once     # one scan, then exit
    python bot.py --stats    # print results so far

Optional: create config.json to override any setting in DEFAULTS below.
"""
import argparse
import csv
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone

import requests

DEFAULTS = {
    "mode": "paper",                 # only "paper" is supported in this file
    "chains": ["solana", "bsc", "ethereum"],

    # --- entry filters ---
    "min_market_cap": 100_000,
    "max_market_cap": 5_000_000,
    "min_liquidity": 20_000,
    "min_liq_to_mcap": 0.05,         # liquidity must be at least 5% of market cap
    "min_age_minutes": 30,           # skip the first chaotic minutes
    "max_age_hours": 48,
    "min_volume_h1": 5_000,
    "min_txns_h1": 30,
    "min_buy_sell_ratio": 0.8,       # buys / sells in the last hour
    "max_change_h1_pct": 150,        # do not chase coins that already pumped hard
    "min_change_h1_pct": -20,
    "max_tax": 0.05,                 # EVM buy/sell tax limit (5%)

    # --- risk / exits ---
    "start_balance_usd": 100.0,
    "trade_size_usd": 10.0,
    "max_open_positions": 3,
    "take_profit_pct": 30.0,
    "stop_loss_pct": 10.0,
    "trailing_activate_pct": 15.0,   # trailing stop starts after +15%
    "trailing_stop_pct": 8.0,        # sell if price falls 8% from the peak
    "max_hold_minutes": 720,
    "liquidity_drop_exit_pct": 50.0, # emergency exit if liquidity halves
    "daily_loss_limit_usd": 20.0,    # stop opening new trades for the day

    # --- paper-fill realism (pessimistic on purpose) ---
    "slippage_pct": 3.0,
    "fee_pct": 0.5,

    "poll_seconds": 60,
}

STATE_FILE = "state.json"
TRADES_FILE = "trades.csv"
DEX = "https://api.dexscreener.com"
GOPLUS = "https://api.gopluslabs.io/api/v1"
RUGCHECK = "https://api.rugcheck.xyz/v1"
EVM_IDS = {"ethereum": 1, "bsc": 56}

log = logging.getLogger("bot")


# ----------------------------------------------------------------- helpers
def load_config():
    cfg = dict(DEFAULTS)
    if os.path.exists("config.json"):
        with open("config.json") as f:
            cfg.update(json.load(f))
    return cfg


def http_get(url, params=None, retries=2):
    for i in range(retries + 1):
        try:
            r = requests.get(
                url, params=params, timeout=15,
                headers={"User-Agent": "newcoin-paper-bot/1.0"},
            )
            if r.status_code == 200:
                return r.json()
            if r.status_code == 429:
                time.sleep(5 * (i + 1))
                continue
            log.debug("HTTP %s for %s", r.status_code, url)
        except (requests.RequestException, ValueError) as e:
            log.warning("request failed: %s", e)
        time.sleep(1)
    return None


def key(chain, addr):
    return addr if chain == "solana" else addr.lower()


def num(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


# ------------------------------------------------------------------- state
def new_state(cfg):
    return {
        "balance": cfg["start_balance_usd"],
        "positions": {},       # key -> position dict
        "rejected": {},        # key -> unix time of rejection (safety)
        "day": today(),
        "day_pnl": 0.0,
    }


def load_state(cfg):
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            return json.load(f)
    return new_state(cfg)


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, STATE_FILE)


def log_trade(row):
    new = not os.path.exists(TRADES_FILE)
    with open(TRADES_FILE, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(row.keys()))
        if new:
            w.writeheader()
        w.writerow(row)


# --------------------------------------------------------------- discovery
def discover(cfg):
    """Return {chain: set(token_addresses)} from DexScreener's newest lists."""
    found = {}
    for path in ("/token-profiles/latest/v1", "/token-boosts/latest/v1"):
        data = http_get(DEX + path)
        if not isinstance(data, list):
            continue
        for it in data:
            ch, addr = it.get("chainId"), it.get("tokenAddress")
            if ch in cfg["chains"] and addr:
                found.setdefault(ch, set()).add(addr)
    return found


def fetch_pairs(chain, addrs):
    """Return {key: best_pair} (highest-liquidity pair per token)."""
    out = {}
    addrs = list(addrs)
    for i in range(0, len(addrs), 30):
        chunk = addrs[i:i + 30]
        data = http_get(f"{DEX}/tokens/v1/{chain}/{','.join(chunk)}")
        if not isinstance(data, list):
            continue
        for p in data:
            try:
                k = key(chain, p["baseToken"]["address"])
            except (KeyError, TypeError):
                continue
            liq = num((p.get("liquidity") or {}).get("usd"))
            old = out.get(k)
            if old is None or liq > num((old.get("liquidity") or {}).get("usd")):
                out[k] = p
    return out


# ----------------------------------------------------------------- filters
def passes_filters(p, cfg):
    liq = num((p.get("liquidity") or {}).get("usd"))
    mcap = num(p.get("marketCap")) or num(p.get("fdv"))
    price = num(p.get("priceUsd"))
    created = num(p.get("pairCreatedAt")) / 1000
    if price <= 0 or created <= 0:
        return False, "no price/age"
    age_min = (time.time() - created) / 60
    vol_h1 = num((p.get("volume") or {}).get("h1"))
    tx = (p.get("txns") or {}).get("h1") or {}
    buys, sells = num(tx.get("buys")), num(tx.get("sells"))
    chg_h1 = num((p.get("priceChange") or {}).get("h1"))

    if liq < cfg["min_liquidity"]:
        return False, f"liquidity {liq:.0f}"
    if mcap < cfg["min_market_cap"]:
        return False, f"mcap {mcap:.0f}"
    if mcap > cfg["max_market_cap"]:
        return False, "mcap too high"
    if liq / mcap < cfg["min_liq_to_mcap"]:
        return False, "liquidity thin vs mcap"
    if age_min < cfg["min_age_minutes"]:
        return False, "too new"
    if age_min > cfg["max_age_hours"] * 60:
        return False, "too old"
    if vol_h1 < cfg["min_volume_h1"]:
        return False, "low volume"
    if buys + sells < cfg["min_txns_h1"]:
        return False, "few trades"
    if sells > 0 and buys / sells < cfg["min_buy_sell_ratio"]:
        return False, "sell pressure"
    if chg_h1 > cfg["max_change_h1_pct"]:
        return False, "already pumped"
    if chg_h1 < cfg["min_change_h1_pct"]:
        return False, "falling"
    return True, "ok"


# ------------------------------------------------------------ safety checks
def safety_evm(chain, addr, cfg):
    cid = EVM_IDS[chain]
    d = http_get(f"{GOPLUS}/token_security/{cid}", {"contract_addresses": addr})
    res = ((d or {}).get("result") or {}).get(addr.lower())
    if not res:
        return False, "no GoPlus data"
    bad_if_1 = [
        "is_honeypot", "cannot_sell_all", "hidden_owner", "can_take_back_ownership",
        "owner_change_balance", "transfer_pausable", "is_blacklisted",
        "trading_cooldown", "selfdestruct", "external_call", "is_mintable",
    ]
    for k in bad_if_1:
        if str(res.get(k, "0")) == "1":
            return False, f"GoPlus: {k}"
    if str(res.get("is_open_source", "1")) == "0":
        return False, "GoPlus: contract not open source"
    if num(res.get("buy_tax")) > cfg["max_tax"] or num(res.get("sell_tax")) > cfg["max_tax"]:
        return False, "GoPlus: tax too high"
    return True, "ok"


def safety_solana(mint, cfg):
    d = http_get(f"{RUGCHECK}/tokens/{mint}/report/summary")
    if not isinstance(d, dict):
        return False, "no RugCheck data"
    bad = [r.get("name", "?") for r in (d.get("risks") or []) if r.get("level") == "danger"]
    if bad:
        return False, "RugCheck: " + ", ".join(bad[:3])
    return True, "ok"


def is_safe(chain, addr, cfg):
    if chain in EVM_IDS:
        return safety_evm(chain, addr, cfg)
    if chain == "solana":
        return safety_solana(addr, cfg)
    return False, "unsupported chain"


# ----------------------------------------------------------- paper trading
def open_position(state, cfg, chain, addr, pair):
    size = cfg["trade_size_usd"]
    price = num(pair["priceUsd"])
    fill = price * (1 + cfg["slippage_pct"] / 100)
    qty = size * (1 - cfg["fee_pct"] / 100) / fill
    state["balance"] -= size
    state["positions"][key(chain, addr)] = {
        "chain": chain,
        "address": addr,
        "symbol": (pair.get("baseToken") or {}).get("symbol", "?"),
        "entry_price": fill,
        "qty": qty,
        "size": size,
        "opened": time.time(),
        "peak": fill,
        "entry_liq": num((pair.get("liquidity") or {}).get("usd")),
    }
    log.info("BUY  %-10s %-8s $%.2f @ %.8g", state["positions"][key(chain, addr)]["symbol"],
             chain, size, fill)


def close_position(state, cfg, k, price, reason):
    pos = state["positions"].pop(k)
    fill = price * (1 - cfg["slippage_pct"] / 100)
    proceeds = pos["qty"] * fill * (1 - cfg["fee_pct"] / 100)
    pnl = proceeds - pos["size"]
    state["balance"] += proceeds
    state["day_pnl"] += pnl
    log.info("SELL %-10s %-8s pnl $%+.2f (%s)", pos["symbol"], pos["chain"], pnl, reason)
    log_trade({
        "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "chain": pos["chain"], "symbol": pos["symbol"], "address": pos["address"],
        "size_usd": round(pos["size"], 2), "entry": pos["entry_price"], "exit": fill,
        "pnl_usd": round(pnl, 4), "pnl_pct": round(pnl / pos["size"] * 100, 2),
        "held_min": round((time.time() - pos["opened"]) / 60, 1), "reason": reason,
    })


def manage_positions(state, cfg):
    by_chain = {}
    for k, pos in state["positions"].items():
        by_chain.setdefault(pos["chain"], []).append(pos["address"])
    for chain, addrs in by_chain.items():
        pairs = fetch_pairs(chain, addrs)
        for addr in addrs:
            k = key(chain, addr)
            pos = state["positions"].get(k)
            p = pairs.get(k)
            if pos is None or p is None:
                continue
            price = num(p.get("priceUsd"))
            if price <= 0:
                continue
            liq = num((p.get("liquidity") or {}).get("usd"))
            pos["peak"] = max(pos["peak"], price)
            chg = (price / pos["entry_price"] - 1) * 100
            peak_chg = (pos["peak"] / pos["entry_price"] - 1) * 100
            held_min = (time.time() - pos["opened"]) / 60
            reason = None
            if pos["entry_liq"] > 0 and liq < pos["entry_liq"] * (1 - cfg["liquidity_drop_exit_pct"] / 100):
                reason = "liquidity_drop"
            elif chg <= -cfg["stop_loss_pct"]:
                reason = "stop_loss"
            elif chg >= cfg["take_profit_pct"]:
                reason = "take_profit"
            elif (peak_chg >= cfg["trailing_activate_pct"]
                  and price <= pos["peak"] * (1 - cfg["trailing_stop_pct"] / 100)):
                reason = "trailing_stop"
            elif held_min >= cfg["max_hold_minutes"]:
                reason = "time_stop"
            if reason:
                close_position(state, cfg, k, price, reason)


def can_open(state, cfg):
    if state["day"] != today():
        state["day"], state["day_pnl"] = today(), 0.0
    if state["day_pnl"] <= -cfg["daily_loss_limit_usd"]:
        return False, "daily loss limit hit"
    if len(state["positions"]) >= cfg["max_open_positions"]:
        return False, "max positions"
    invested = sum(p["size"] for p in state["positions"].values())
    if state["balance"] < cfg["trade_size_usd"]:
        return False, "no free balance"
    return True, "ok"


def scan_entries(state, cfg):
    ok, why = can_open(state, cfg)
    if not ok:
        log.info("no new entries: %s", why)
        return
    now = time.time()
    state["rejected"] = {k: t for k, t in state["rejected"].items() if now - t < 3600}
    for chain, addrs in discover(cfg).items():
        pairs = fetch_pairs(chain, addrs)
        for k, p in pairs.items():
            if k in state["positions"] or k in state["rejected"]:
                continue
            if p.get("chainId") != chain:
                continue
            good, reason = passes_filters(p, cfg)
            if not good:
                continue
            addr = p["baseToken"]["address"]
            safe, why_not = is_safe(chain, addr, cfg)
            if not safe:
                state["rejected"][k] = now
                log.info("skip %-10s %-8s %s", (p.get("baseToken") or {}).get("symbol", "?"), chain, why_not)
                continue
            open_position(state, cfg, chain, addr, p)
            ok, why = can_open(state, cfg)
            if not ok:
                return


def tick(state, cfg):
    manage_positions(state, cfg)
    scan_entries(state, cfg)
    save_state(state)


# ------------------------------------------------------------------- stats
def print_stats(cfg):
    state = load_state(cfg)
    print(f"Balance (cash): ${state['balance']:.2f}  | open positions: {len(state['positions'])}")
    if not os.path.exists(TRADES_FILE):
        print("No closed trades yet.")
        return
    rows = list(csv.DictReader(open(TRADES_FILE)))
    pnl = [float(r["pnl_usd"]) for r in rows]
    wins = [x for x in pnl if x > 0]
    print(f"Closed trades: {len(rows)} | wins: {len(wins)} | win rate: {len(wins)/len(rows)*100:.0f}%")
    print(f"Total PnL: ${sum(pnl):+.2f} | best: ${max(pnl):+.2f} | worst: ${min(pnl):+.2f}")
    reasons = {}
    for r in rows:
        reasons[r["reason"]] = reasons.get(r["reason"], 0) + 1
    print("Exit reasons:", reasons)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--stats", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler("bot.log")],
    )
    cfg = load_config()
    if cfg["mode"] != "paper":
        sys.exit("Only paper mode is supported. Run paper for several days first.")
    if args.stats:
        return print_stats(cfg)

    state = load_state(cfg)
    log.info("Paper bot started. chains=%s balance=$%.2f", cfg["chains"], state["balance"])
    while True:
        try:
            tick(state, cfg)
        except Exception as e:  # keep running on unexpected errors
            log.exception("tick error: %s", e)
        if args.once:
            break
        time.sleep(cfg["poll_seconds"])


if __name__ == "__main__":
    main()
