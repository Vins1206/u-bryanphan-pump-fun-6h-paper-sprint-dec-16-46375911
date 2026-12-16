"""Dec-16 6h pump.fun paper sprint bot (agent-fun/replay/v2, pure stdlib).

Idea, in one line: buy young ignition only when almost nobody is selling --
a curve 30-1000 slots old taking >=1.5 SOL net inflow in 40 slots from >=10
buyers with sell flow under 5% of buy flow -- one capped buy, then leave
mechanically (stop / trailing stop / take-profit / fade / ~3-minute clock)
before the crowd does. Local dev replay: +0.56 SOL over the 24h dev window
and +0.48 SOL summed over its four 6h slices, vs 0 for holding cash.

Why this shape fits the harness:
- The order cap is 1% of real reserves per batch, so size must be built over
  many batches on a curve that already holds real SOL; a fresh curve cannot
  take meaningful size anyway.
- Round-trip curve fees are ~2.5% plus a fixed tx fee per order, so tiny
  scalps and over-trading bleed; entries need a real move behind them.
- Guardrail: a >=0.01 SOL round trip on >=20 coins, drawdown <=50%. Main
  entries normally clear that; a paced probe round trip on a liquid curve
  tops the coin count up if signals are scarce, so the bar never depends on
  luck. One of the five position slots is reserved for probes.
- Deterministic: no clock, no randomness, insertion-ordered dicts only.
  Block time is read from the events themselves for probe pacing.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = 1_000_000_000

# Tuned on the kit's dev window with a local replay sim (24h dev plus four
# 6h slices), preferring flat regions over the single best cell: the final
# window is a fresh 6 hours. What the dev tape actually rewarded was young
# ignition with almost no selling: age 30-1000 slots, >=1.5 SOL net inflow
# in 40 slots from >=10 buyers, sell SOL under 5% of buy SOL. Mature-curve
# momentum, dip-buying and pyramiding all lost on the same tape; size is one
# capped buy (<=1% of reserves), exits are fast, and failed sells retry.
P = {
    "window": 40,            # slots of tape judged for entry
    "min_age": 30,           # slots since CreateEvent before entry
    "max_age": 1000,         # ignition is young or it is not ignition
    "min_rq": 5.0,           # real SOL reserves at entry, lower bound
    "max_rq": 40.0,          # ... upper bound (completion is ~85)
    "min_net": 1.5,          # net SOL inflow over the window
    "min_buys": 4,
    "min_buyers": 10,
    "min_up": 0.0,           # price rise over the window
    "max_up": 9.0,
    "near_high": 0.90,       # price >= this share of window high
    "accel": 0.0,            # newer-half net >= accel * older-half net
    "max_sell_share": 0.05,  # sell SOL / buy SOL over the window: the signal
    "max_buyer_share": 1.0,  # largest wallet's share of buy SOL
    "initial": 0.4,          # first buy, SOL (still capped at 1% of reserves)
    "add": 0.0,              # no pyramiding: adds bought the top on dev
    "stake": 0.4,            # most SOL into one position
    "add_step": 0.0,         # add only if price >= last add price * (1+this)
    "add_if_up": -0.02,      # add only while value >= cost * (1+this)
    "max_main": 4,           # main positions (5th slot reserved for probes)
    "max_exposure": 5.0,     # SOL at cost across main positions
    "stop": 0.09,            # exit if close value <= cost * (1-stop)
    "trail": 0.20,           # exit if value <= peak * (1-trail) once armed
    "trail_arm": 0.05,       # arm trailing after value >= cost * (1+this)
    "fade_window": 25,       # slots judged for the fade exit
    "fade_net": -0.6,        # exit if net flow over fade window below this...
    "fade_from_peak": 0.92,  # ...and value below this share of peak
    "tp": 0.5,               # full take-profit at value >= cost * (1+tp)
    "max_hold": 500,         # slots held before a time exit (~3 minutes)
    "hold_if_up": 999.0,     # time exit waived while up at least this much
    "cooldown": 300,         # slots after an exit before re-entry
    "max_entries": 2,        # entries per coin
    "buy_slip_bps": 400,     # refuse to chase a price that ran during latency
    "target_coins": 26,      # guardrail pacing target (bar is 20)
    "pace_secs": 18000,      # reach the target over this much block time
    "probe_sol": 0.02,
    "probe_min_rq": 10.0,
}

CURVE_FEE = 0.0125  # protocol 95bps + creator 30bps, both legs


class Tape:
    __slots__ = ("created", "trades", "entries", "last_exit")

    def __init__(self, created):
        self.created = created
        self.trades = deque()  # (slot, is_buy, sol, user, price)
        self.entries = 0
        self.last_exit = -10**12


class Held:
    __slots__ = ("opened", "peak", "invested", "exiting", "filled", "last_add_price", "probe")

    def __init__(self, opened, probe=False):
        self.opened = opened
        self.peak = 0.0
        self.invested = 0.0  # SOL sent in buys, tx fees included
        self.exiting = False
        self.filled = False
        self.last_add_price = 0.0
        self.probe = probe


tapes = {}
held = {}
my_coins = set()
first_time = None


def tape_of(mint, created=None):
    t = tapes.get(mint)
    if t is None:
        t = Tape(created)
        tapes[mint] = t
    elif t.created is None and created is not None:
        t.created = created
    return t


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def close_value_sol(state, mint):
    """What selling the whole position now would net, SOL (fees deducted)."""
    pos = state.positions.get(mint)
    curve = state.curves.get(mint)
    if pos is None or curve is None or pos.token_amount <= 0:
        return 0.0
    t = pos.token_amount
    raw = t * curve.virtual_quote_reserves / (curve.virtual_token_reserves + t)
    raw = min(raw, curve.real_quote_reserves)
    return raw * (1.0 - CURVE_FEE) / SOL - state.tx_fee_lamports() / SOL


def window_stats(t, now, window):
    """Net flow, breadth and price shape of a tape over the last `window` slots."""
    start = now - window
    mid = now - window / 2
    buy_sol = sell_sol = net_old = net_new = 0.0
    buys = 0
    start_price = -1.0
    high = 0.0
    last = 0.0
    by_user = {}
    for slot, is_buy, sol, user, price in t.trades:
        if slot <= start:
            start_price = price
            continue
        if start_price < 0:
            start_price = price
        signed = sol if is_buy else -sol
        if slot <= mid:
            net_old += signed
        else:
            net_new += signed
        if is_buy:
            buy_sol += sol
            buys += 1
            by_user[user] = by_user.get(user, 0.0) + sol
        else:
            sell_sol += sol
        if price > high:
            high = price
        last = price
    return {
        "buy": buy_sol, "sell": sell_sol, "net": buy_sol - sell_sol,
        "net_old": net_old, "net_new": net_new, "buys": buys,
        "buyers": len(by_user),
        "top_share": (max(by_user.values()) / buy_sol) if buy_sol > 0 else 1.0,
        "start_price": start_price, "high": high, "last": last,
    }


def entry_score(t, now, rq_sol):
    """0.0 = no entry; otherwise a ranking score (bigger = stronger tape)."""
    if rq_sol < P["min_rq"] or rq_sol > P["max_rq"]:
        return 0.0
    if t.created is None:
        return 0.0
    age = now - t.created
    if age < P["min_age"] or age > P["max_age"]:
        return 0.0
    if t.entries >= P["max_entries"] or now - t.last_exit < P["cooldown"]:
        return 0.0
    s = window_stats(t, now, P["window"])
    if s["buys"] < P["min_buys"] or s["buyers"] < P["min_buyers"]:
        return 0.0
    if s["net"] < P["min_net"] or s["start_price"] <= 0:
        return 0.0
    up = s["last"] / s["start_price"] - 1.0
    if up < P["min_up"] or up > P["max_up"]:
        return 0.0
    if s["last"] < s["high"] * P["near_high"]:
        return 0.0
    if s["net_new"] <= 0 or s["net_new"] < P["accel"] * s["net_old"]:
        return 0.0
    if s["buy"] > 0 and s["sell"] / s["buy"] > P["max_sell_share"]:
        return 0.0
    if s["top_share"] > P["max_buyer_share"]:
        return 0.0
    # Rank by inflow per unit of curve size, breadth as a mild multiplier.
    return (s["net"] / max(rq_sol, 1.0)) * (1.0 + 0.05 * min(s["buyers"], 20))


def pending_buys(state):
    out = {}
    for p in state.pending.values():
        if p.order["side"] == "buy":
            out[p.order["mint"]] = out.get(p.order["mint"], 0) + int(p.order["quote_lamports"])
    return out


def on_batch(state, batch):
    global first_time
    now = batch["slot"]
    orders = []
    tx = state.tx_fee_lamports()
    touched = []

    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        if first_time is None and e.get("block_time"):
            first_time = int(e["block_time"])
        if kind == "CreateEvent":
            tape_of(mint, e["slot"])
        elif kind == "TradeEvent":
            t = tape_of(mint)
            curve = state.curves.get(mint)
            sol = int(e.get("quote_amount") or e.get("sol_amount") or 0) / SOL
            t.trades.append((e["slot"], bool(e["is_buy"]), sol, e.get("user", ""), price_of(curve)))
            keep_from = now - max(P["window"], P["fade_window"]) - 5
            while t.trades and t.trades[0][0] < keep_from:
                t.trades.popleft()
            touched.append(mint)
        else:  # CompleteEvent: the replay closes the position itself
            if mint in held:
                del held[mint]
                tape_of(mint).last_exit = now

    # Fold our own fills into the bookkeeping.
    for f in batch["fills"]:
        mint = f["mint"]
        if f["status"] != "filled" and f["side"] == "sell" and mint in held:
            held[mint].exiting = False  # failed/rejected sell: retry next batch
        if f["status"] != "filled" or f["client_id"].startswith("_"):
            if f["client_id"].startswith("_") and mint in held:
                del held[mint]
                tape_of(mint).last_exit = now
            continue
        my_coins.add(mint)
        h = held.get(mint)
        if h is None:
            continue
        if f["side"] == "buy":
            h.filled = True
            h.invested += (int(f["quote_lamports"]) + tx) / SOL
        elif mint in held:
            del held[mint]
            tape_of(mint).last_exit = now

    # Drop bookkeeping for entries whose first buy never landed (rejected or
    # failed tx): no position, nothing pending, a few slots already gone.
    for mint in list(held):
        h = held[mint]
        if not h.filled and mint not in state.positions and now - h.opened > 12:
            if not any(p.order["mint"] == mint for p in state.pending.values()):
                del held[mint]
                tape_of(mint).last_exit = now

    pend = pending_buys(state)
    free = state.free_cash_lamports()

    def send(order, cost_lamports=0):
        nonlocal free
        if len(orders) >= state.hello["caps"]["max_orders_per_batch"]:
            return False
        orders.append(order)
        free -= cost_lamports + tx
        return True

    # --- exits first: freeing a slot matters more than a new entry ---
    for mint in list(held):
        h = held[mint]
        pos = state.positions.get(mint)
        if pos is None or h.exiting:
            continue
        if h.probe:
            # Probe round trip: sell as soon as the buy has landed.
            if h.filled and send({"side": "sell", "mint": mint,
                                  "token_amount": pos.token_amount,
                                  "max_slippage_bps": 10000}):
                h.exiting = True
            continue
        value = close_value_sol(state, mint)
        if value > h.peak:
            h.peak = value
        cost = h.invested
        if cost <= 0:
            continue
        reason = None
        if value >= cost * (1.0 + P["tp"]):
            reason = "tp"
        elif value <= cost * (1.0 - P["stop"]):
            reason = "stop"
        elif h.peak >= cost * (1.0 + P["trail_arm"]) and value <= h.peak * (1.0 - P["trail"]):
            reason = "trail"
        elif now - h.opened >= P["max_hold"] and value < cost * (1.0 + P["hold_if_up"]):
            reason = "time"
        elif value < h.peak * P["fade_from_peak"]:
            s = window_stats(tape_of(mint), now, P["fade_window"])
            if s["net"] < P["fade_net"]:
                reason = "fade"
        if reason and send({"side": "sell", "mint": mint,
                            "token_amount": pos.token_amount,
                            "max_slippage_bps": 10000}):
            h.exiting = True

    # --- pyramid into strength ---
    exposure = sum(h.invested for h in held.values() if not h.probe)
    for mint in list(held):
        h = held[mint]
        if h.probe or h.exiting or not h.filled:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        committed = h.invested + pend.get(mint, 0) / SOL
        if committed >= P["stake"] or exposure >= P["max_exposure"]:
            continue
        price = price_of(curve)
        if h.last_add_price > 0 and price < h.last_add_price * (1.0 + P["add_step"]):
            continue
        if close_value_sol(state, mint) < h.invested * (1.0 + P["add_if_up"]):
            continue
        s = window_stats(tape_of(mint), now, P["window"])
        if s["net"] < 0:
            continue
        cap = state.max_buy_lamports(mint)
        amount = min(cap, int(P["add"] * SOL), int((P["stake"] - committed) * SOL))
        if amount < int(0.01 * SOL) or free < amount + tx:
            continue
        if send({"side": "buy", "mint": mint, "quote_lamports": amount,
                 "max_slippage_bps": P["buy_slip_bps"]}, amount):
            h.last_add_price = price
            exposure += amount / SOL

    # --- new entries, best tape first ---
    main_open = sum(1 for h in held.values() if not h.probe)
    slots_free = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    if main_open < P["max_main"] and slots_free > 0 and exposure < P["max_exposure"]:
        cands = []
        seen = set()
        for mint in touched:
            if mint in seen or mint in held:
                continue
            seen.add(mint)
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            score = entry_score(tape_of(mint), now, curve.real_quote_reserves / SOL)
            if score > 0:
                cands.append((score, mint))
        cands.sort(key=lambda x: (-x[0], x[1]))
        for _score, mint in cands:
            if main_open >= P["max_main"] or slots_free <= 0:
                break
            if exposure >= P["max_exposure"]:
                break
            cap = state.max_buy_lamports(mint)
            amount = min(cap, int(P["initial"] * SOL))
            if amount < int(0.01 * SOL) or free < amount + tx:
                continue
            if send({"side": "buy", "mint": mint, "quote_lamports": amount,
                     "max_slippage_bps": P["buy_slip_bps"]}, amount):
                t = tape_of(mint)
                t.entries += 1
                held[mint] = Held(now)
                held[mint].last_add_price = price_of(state.curves.get(mint))
                main_open += 1
                slots_free -= 1
                exposure += amount / SOL

    # --- guardrail probes: pace the distinct-coin count ---
    elapsed = 0
    if first_time is not None:
        for e in batch["events"]:
            if e.get("block_time"):
                elapsed = max(elapsed, int(e["block_time"]) - first_time)
    want = min(P["target_coins"], int(elapsed / P["pace_secs"] * P["target_coins"]) + 1)
    probe_open = any(h.probe for h in held.values())
    slots_free = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    if len(my_coins) < want and not probe_open and slots_free > 0:
        best = None
        seen = set()
        for mint in touched:
            if mint in seen or mint in held or mint in my_coins:
                continue
            seen.add(mint)
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            rq = curve.real_quote_reserves / SOL
            if rq < P["probe_min_rq"]:
                continue
            s = window_stats(tape_of(mint), now, P["fade_window"])
            if s["net"] < 0:
                continue
            if best is None or rq > best[0]:
                best = (rq, mint)
        if best is not None:
            mint = best[1]
            amount = min(state.max_buy_lamports(mint), int(P["probe_sol"] * SOL))
            if amount >= int(0.01 * SOL) and free >= amount + tx:
                if send({"side": "buy", "mint": mint, "quote_lamports": amount,
                         "max_slippage_bps": P["buy_slip_bps"]}, amount):
                    held[mint] = Held(now, probe=True)

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
