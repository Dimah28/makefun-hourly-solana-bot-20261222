"""Dec 22 hourly Solana bot: start half-invested, rotate on momentum.

Long-only and fully deterministic. The opening bar buys half of an
equal slice of each priced coin, so the book starts at half the
buy-and-hold exposure while the spare cash waits for a signal.
After that, every twelve bars the coins are ranked by their return
over the trailing twelve bars; only the best four that gained more
than one percent stay in the book, each at an equal weight under
the 25 percent cap, and everything else is sold back to cash. The
one-percent hurdle sits far above round-trip trading cost, which
keeps the bot out of a falling tape and stops it churning on noise.
Rebalances below one percent of equity are skipped for the same
reason: fees and pool impact would eat whatever edge they carry.

Parameters come from earlier dev windows of this same template,
where this setup beat buy-and-hold in most rolling 72-bar windows
with much shallower drawdowns and comfortably more than the eight
trades the guardrails demand. That is evidence about defence in
falling windows, not a promise about the final window ahead. Every
decision is a pure function of the bars seen so far, coin name
breaking ties, so two runs emit byte-identical action logs.
"""

# SPDX-License-Identifier: MIT

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "vendor"))
import makefun_bars  # noqa: E402

WINDOW = 12            # bars looked back for the momentum ranking
CADENCE = 12           # bars between rotations
KEEP = 4               # most coins held after a rotation
OPENING_SHARE = 0.5    # fraction of equity invested on the first bar
HURDLE = 0.01          # minimum trailing gain to stay in the book
SLIPPAGE_CAP = 300     # basis points tolerated on any order
DUST = 0.01            # skip trades under this fraction of equity

closes_seen = {}       # coin -> close per batch, None until priced
book_opened = False
deferred = []          # target books waiting on sell proceeds


def ranked_targets(state):
    """Equal-weight book of the strongest coins above the hurdle."""
    gains = []
    for info in state.hello["symbols"]:
        coin = info["symbol"]
        series = closes_seen.get(coin, [])
        if len(series) <= WINDOW:
            continue
        latest, earlier = series[-1], series[-1 - WINDOW]
        if latest is None or earlier is None or earlier <= 0:
            continue
        gain = latest / earlier - 1.0
        if gain > HURDLE:
            gains.append((gain, coin))
    gains.sort(key=lambda pair: (-pair[0], pair[1]))
    room = min(KEEP, state.hello["caps"]["max_open_positions"])
    picked = [coin for _, coin in gains[:room]]
    if not picked:
        return {}
    ceiling = state.hello["caps"]["max_weight_bps"] / 10000.0
    share = min(ceiling, 1.0 / len(picked))
    return {coin: share for coin in picked}


def trade_toward(state, book):
    """Orders that move holdings toward the target book.

    A buy is never funded by a sell in the same reply, because the
    proceeds have not landed yet; when cash cannot cover the buys
    they wait one batch in the deferred queue instead.
    """
    equity = state.equity
    if equity <= 0:
        return []
    floor = int(state.hello["fees"]["min_notional_quote_units"])
    threshold = max(floor, int(DUST * equity))
    sell_orders, buy_orders = [], []
    for info in state.hello["symbols"]:
        coin = info["symbol"]
        if state.close(coin) is None:
            continue
        position = state.positions.get(coin)
        held_value = state.value(coin, position.qty) if position else 0
        goal_value = int(book.get(coin, 0.0) * equity)
        gap = goal_value - held_value
        if abs(gap) < threshold:
            continue
        if gap < 0 and position:
            if goal_value == 0:
                amount = position.qty
            else:
                amount = min(position.qty,
                             position.qty * (-gap) // max(held_value, 1))
            if amount > 0:
                sell_orders.append({
                    "side": "sell", "symbol": coin, "qty": amount,
                    "max_slippage_bps": SLIPPAGE_CAP,
                })
        elif gap > 0:
            spend = min(gap, state.weight_room(coin))
            if spend >= floor:
                buy_orders.append({
                    "side": "buy", "symbol": coin,
                    "notional_quote_units": spend,
                    "max_slippage_bps": SLIPPAGE_CAP,
                })
    wanted = sum(order["notional_quote_units"] for order in buy_orders)
    if sell_orders and wanted > state.cash:
        deferred.append(book)
        return sell_orders
    if wanted > state.cash > 0:
        scaled = []
        for order in buy_orders:
            spend = order["notional_quote_units"] * state.cash // wanted
            if spend >= floor:
                scaled.append(dict(order, notional_quote_units=spend))
        buy_orders = scaled
    return sell_orders + buy_orders


def handle_batch(state, batch):
    global book_opened
    for info in state.hello["symbols"]:
        coin = info["symbol"]
        closes_seen.setdefault(coin, []).append(state.close(coin))
    if state.warming_up:
        return []
    if deferred:
        return trade_toward(state, deferred.pop(0))
    if not book_opened:
        priced = [info["symbol"] for info in state.hello["symbols"]
                  if state.close(info["symbol"]) is not None]
        if not priced:
            return []
        book_opened = True
        ceiling = state.hello["caps"]["max_weight_bps"] / 10000.0
        share = min(ceiling, OPENING_SHARE / len(priced))
        return trade_toward(state, {coin: share for coin in priced})
    step = batch["seq"] - state.warmup_bars
    if step >= WINDOW and (step - WINDOW) % CADENCE == 0:
        return trade_toward(state, ranked_targets(state))
    return []


if __name__ == "__main__":
    makefun_bars.run(handle_batch)
