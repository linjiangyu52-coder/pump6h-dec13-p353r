"""Dip-entry bot for the pump.fun 6h paper replay.

Fresh pump.fun coins typically spike and then bleed: chasing the spike buys
the top. This bot instead waits for a coin that has already proven demand
-- a peak at least 2x its creation price, many distinct buyers, buy volume
dominating, real SOL in the curve -- and then retraced 22-55% from that
peak while net buying is returning. It buys a capped ticket and exits
mechanically: take-profit, a trailing stop once in profit, a hard stop,
a flow-reversal exit and a time stop. One trade per coin, deterministic,
standard library only.

The final window needs at least 20 round trips, so if confirmed dip
entries arrive too slowly for that pace, the entry bar is lowered in
tiers (shallower retrace, then plain breadth-confirmed momentum).

Only coins that traded in the current batch are evaluated as candidates,
and stale coins are pruned, so per-batch work stays proportional to the
batch rather than to every coin seen so far.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# Entry confirmation thresholds.
MIN_BUYERS = 14
MIN_BUY_SOL = 8.0
MIN_REAL_SOL = 6.0
MAX_REAL_SOL = 60.0
MIN_BUY_SHARE = 0.70
MAX_RUNUP = 4.0          # price vs creation price; beyond this it is extended
MIN_AGE_SLOTS = 10
MAX_AGE_SLOTS = 6000
RECENT_SLOTS = 250       # window for the recent net-flow check
MIN_RECENT_NET = 0.5     # SOL of net buying inside the recent window

# Sizing.
MAX_TICKET_SOL = 0.80
MIN_TICKET_SOL = 0.05

# Exits (fractions relative to entry price).
TAKE_PROFIT = 0.22
TRAIL_ARM = 0.14
TRAIL_DROP = 0.08
STOP_LOSS = -0.15
MAX_HOLD_SLOTS = 1500
FLOW_EXIT_SOL = -1.5     # recent net selling that forces an exit when red

# Guardrail pacing: at least 20 round trips of >= 0.01 SOL are required, so
# relax confirmation if entries are coming too slowly.
RELAX_AFTER_SLOT = 20000
RELAXED_MIN_BUYERS = 7
RELAXED_MIN_BUY_SOL = 4.0

# Dip entry: only buy after a proven run has retraced, never chase the spike.
DIP_MIN_PEAK_RUNUP = 2.0   # peak price vs creation price required
DIP_MIN_RETRACE = 0.22     # fall from peak required
DIP_MAX_RETRACE = 0.55     # deeper than this is a dead coin, not a dip

class Coin:
    __slots__ = (
        "created_slot", "creator", "buyers", "buy_sol", "sell_sol",
        "create_price", "price", "peak_price", "flow", "traded", "last_slot",
    )

    def __init__(self, slot, creator, price):
        self.created_slot = slot
        self.creator = creator
        self.buyers = set()
        self.buy_sol = 0.0
        self.sell_sol = 0.0
        self.create_price = price
        self.price = price
        self.peak_price = price
        self.flow = deque()   # (slot, signed SOL) recent trades
        self.traded = False
        self.last_slot = slot or 0


coins = {}
entries = {}   # mint -> {"slot": int, "price": float, "peak": float}
done_mints = set()

# Guardrail pacing: the final window is 6 hours and needs at least 20 round
# trips, so if confirmed dip entries are not arriving fast enough the entry
# bar is lowered in tiers. Elapsed time comes from event timestamps.
WINDOW_SECONDS = 6 * 3600
TARGET_ENTRIES = 26
_start_ts = None
_relax_level = 0


def _update_pacing(batch):
    global _start_ts, _relax_level
    ts = None
    for e in batch["events"]:
        ts = e.get("block_time") or e.get("timestamp")
        if ts:
            break
    if not ts:
        return
    if _start_ts is None:
        _start_ts = ts
    elapsed = max(0, ts - _start_ts)
    desired = TARGET_ENTRIES * elapsed / WINDOW_SECONDS
    deficit = desired - len(entries)
    if deficit < 2:
        _relax_level = 0
    elif deficit < 5:
        _relax_level = 1
    elif deficit < 8:
        _relax_level = 2
    else:
        _relax_level = 3


def _price(virtual_quote, virtual_token):
    if virtual_token <= 0:
        return 0.0
    return virtual_quote / virtual_token


def _observe(batch):
    """Fold the batch into per-coin stats; return mints that traded."""
    slot = batch["slot"]
    traded = []
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        if kind == "CreateEvent":
            if mint not in coins:
                price = _price(int(e["virtual_quote_reserves"]),
                               int(e["virtual_token_reserves"]))
                coins[mint] = Coin(e["slot"], e.get("creator"), price)
            continue
        coin = coins.get(mint)
        if coin is None:
            price = _price(int(e.get("virtual_quote_reserves", 0)),
                           int(e.get("virtual_token_reserves", 0)))
            coin = Coin(None, e.get("creator"), price)
            coins[mint] = coin
        if kind != "TradeEvent":
            continue
        coin.price = _price(int(e["virtual_quote_reserves"]),
                            int(e["virtual_token_reserves"]))
        if coin.price > coin.peak_price:
            coin.peak_price = coin.price
        coin.last_slot = e["slot"]
        sol = int(e["sol_amount"]) / SOL
        if e.get("is_buy"):
            coin.buy_sol += sol
            user = e.get("user")
            if user:
                coin.buyers.add(user)
            coin.flow.append((e["slot"], sol))
        else:
            coin.sell_sol += sol
            coin.flow.append((e["slot"], -sol))
        while coin.flow and coin.flow[0][0] < slot - RECENT_SLOTS:
            coin.flow.popleft()
        traded.append(mint)
    return traded


def _prune(slot, held):
    """Drop coins too old to enter and not held, bounding memory and scans."""
    if len(coins) < 4000:
        return
    stale = [m for m, c in coins.items()
             if m not in held and slot - c.last_slot > MAX_AGE_SLOTS]
    for mint in stale:
        del coins[mint]


def _recent_net(coin, slot):
    return sum(v for s, v in coin.flow if s >= slot - RECENT_SLOTS)


def _confirmed(coin, curve, slot, relaxed):
    if coin.created_slot is None:
        return False
    age = slot - coin.created_slot
    if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
        return False
    min_buyers = RELAXED_MIN_BUYERS if relaxed else MIN_BUYERS
    min_buy = RELAXED_MIN_BUY_SOL if relaxed else MIN_BUY_SOL
    min_real = MIN_REAL_SOL
    min_share = MIN_BUY_SHARE
    max_runup = MAX_RUNUP
    dip_peak = DIP_MIN_PEAK_RUNUP
    dip_retrace = DIP_MIN_RETRACE
    min_recent = MIN_RECENT_NET
    if _relax_level == 1:
        min_buyers = max(6, min_buyers - 4)
        min_buy *= 0.6
        min_real *= 0.66
        dip_retrace = 0.15
    elif _relax_level == 2:
        dip_peak = 0
        max_runup = 1.8
        min_buyers = 10
        min_buy = 4.0
        min_real = 3.0
        min_share = 0.65
    elif _relax_level >= 3:
        dip_peak = 0
        max_runup = 2.5
        min_buyers = 6
        min_buy = 2.5
        min_real = 2.0
        min_share = 0.58
        min_recent = 0.0
    if len(coin.buyers) < min_buyers or coin.buy_sol < min_buy:
        return False
    real_sol = curve.real_quote_reserves / SOL
    if real_sol < min_real or real_sol > MAX_REAL_SOL:
        return False
    total = coin.buy_sol + coin.sell_sol
    if total <= 0 or coin.buy_sol / total < min_share:
        return False
    if coin.create_price > 0 and coin.price / coin.create_price > max_runup:
        return False
    if dip_peak > 0:
        if coin.create_price <= 0 or coin.peak_price / coin.create_price < dip_peak:
            return False
        if coin.peak_price <= 0:
            return False
        retrace = 1.0 - coin.price / coin.peak_price
        if retrace < dip_retrace or retrace > DIP_MAX_RETRACE:
            return False
    if _recent_net(coin, slot) < min_recent:
        return False
    return True


def _exit_reason(mint, coin, slot):
    entry = entries[mint]
    if coin.price > entry["peak"]:
        entry["peak"] = coin.price
    if entry["price"] <= 0 or coin.price <= 0:
        return None
    ret = coin.price / entry["price"] - 1.0
    peak_ret = entry["peak"] / entry["price"] - 1.0
    if ret >= TAKE_PROFIT:
        return "take_profit"
    if peak_ret >= TRAIL_ARM and coin.price <= entry["peak"] * (1.0 - TRAIL_DROP):
        return "trailing"
    if ret <= STOP_LOSS:
        return "stop_loss"
    if slot - entry["slot"] >= MAX_HOLD_SLOTS:
        return "time_stop"
    if ret < 0 and _recent_net(coin, slot) < FLOW_EXIT_SOL:
        return "flow_reversal"
    return None


def on_batch(state, batch):
    _update_pacing(batch)
    traded = _observe(batch)
    slot = batch["slot"]
    caps = state.hello["caps"]
    orders = []
    pending_sells = {p.order["mint"] for p in state.pending.values()
                     if p.order["side"] == "sell"}
    pending_buys = {p.order["mint"] for p in state.pending.values()
                    if p.order["side"] == "buy"}
    _prune(slot, set(state.positions) | pending_buys)

    # Exits first, so freed slots can be reused next batch.
    for mint in sorted(state.positions):
        if mint in pending_sells or mint not in entries:
            continue
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if coin is None or curve is None or curve.complete:
            continue
        live = _price(curve.virtual_quote_reserves, curve.virtual_token_reserves)
        if live > 0:
            coin.price = live
        if _exit_reason(mint, coin, slot):
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": state.positions[mint].token_amount,
                "max_slippage_bps": 3000,
            })
            done_mints.add(mint)
            if len(orders) >= caps["max_orders_per_batch"]:
                return orders

    # Entries: confirmed coins from this batch, strongest breadth first.
    relaxed = slot > RELAX_AFTER_SLOT and len(done_mints) + len(entries) < 20
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    if slots_free <= 0:
        return orders
    ranked = []
    seen = set()
    for mint in traded:
        if mint in seen:
            continue
        seen.add(mint)
        coin = coins.get(mint)
        if coin is None or coin.traded or mint in state.positions or mint in pending_buys:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if _confirmed(coin, curve, slot, relaxed):
            ranked.append((len(coin.buyers), coin.buy_sol, mint))
    ranked.sort(reverse=True)
    for _buyers, _buy_sol, mint in ranked:
        if slots_free <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            break
        cap = state.max_buy_lamports(mint)
        amount = min(cap, int(MAX_TICKET_SOL * SOL))
        if amount < int(MIN_TICKET_SOL * SOL):
            continue
        if free < amount + tx:
            continue
        coin = coins[mint]
        coin.traded = True
        entries[mint] = {"slot": slot, "price": coin.price, "peak": coin.price}
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": 1500,
        })
        free -= amount + tx
        slots_free -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
