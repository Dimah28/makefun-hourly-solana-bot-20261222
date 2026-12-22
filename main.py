"""Hourly Solana trading bot (Dec 22): half-weight start, momentum rotation.

Strategy (long only, deterministic, no clock/network/random):
- Bar 0: buy half an equal-weight slice of every priced symbol
  (FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF), keeping the other
  half in cash. With no history yet the bot tracks half the
  buy-and-hold baseline's move instead of all of it, and the cash
  funds the first rotation without forced selling.
- Every 12 bars from bar 12: rank symbols by trailing 12-bar return
  and keep the top 4 whose 12-bar return clears +1% (absolute
  momentum filter with a hurdle well above round-trip cost: in a
  broad selloff, or when nothing is really climbing, the bot steps
  aside to cash instead of riding the whole universe down or
  churning on noise). Rebalance to equal weights capped at the 25%
  max-weight cap; a symbol outside the target is sold in full.
  Trades smaller than 1% of equity are skipped so fees, slippage
  and pool impact do not eat the edge.

This parameter set (lookback 12, rebalance every 12 bars, top 4,
+1% hurdle, half-weight start) was selected on earlier editions'
published dev windows of the same solana-bars-1h template: over
rolling 72-bar windows (the final window's length) it beat
equal-weight buy-and-hold in most windows with far smaller
drawdown, 16-24 trades per window against a guardrail of 8. A full
equal-weight start, a zero momentum hurdle, other lookbacks and
other rebalance cadences all did worse on those windows. Past dev
windows fell overall, so this says the bot defends well; it is not
a promise about the forward final window. Two runs on the same bars
produce byte-identical action logs: every decision is a pure
function of the bar history, with symbol name breaking ties.
"""

# SPDX-License-Identifier: MIT

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

LOOKBACK = 12
REBALANCE_EVERY = 12
TOP_N = 4
INITIAL_FRACTION = 0.5  # half of equity invested at bar 0, half cash
MIN_MOMENTUM = 0.01  # trailing 12-bar return must clear +1% to be held
MAX_SLIPPAGE_BPS = 300
MIN_TRADE_FRACTION = 0.01  # skip rebalances under 1% of equity

history = {}  # symbol -> list of latest close per batch (None before first bar)
started = False
pending_buys = []  # target weights whose buys wait for sell proceeds


def target_weights(state):
    """Equal weights over the top TOP_N symbols by trailing return."""
    scored = []
    for entry in state.hello["symbols"]:
        symbol = entry["symbol"]
        closes = history.get(symbol, [])
        if len(closes) <= LOOKBACK:
            continue
        now, then = closes[-1], closes[-1 - LOOKBACK]
        if now is None or then is None or then <= 0:
            continue
        ret = now / then - 1.0
        if ret > MIN_MOMENTUM:
            scored.append((ret, symbol))
    # Best return first; symbol name breaks ties deterministically.
    scored.sort(key=lambda item: (-item[0], item[1]))
    slots = min(TOP_N, state.hello["caps"]["max_open_positions"])
    chosen = [symbol for _, symbol in scored[:slots]]
    if not chosen:
        return {}
    cap = state.hello["caps"]["max_weight_bps"] / 10000.0
    weight = min(cap, 1.0 / len(chosen))
    return {symbol: weight for symbol in chosen}


def orders_to_target(state, weights):
    """Buy/sell orders moving current positions toward target weights.

    Sells are sent with buys in the same reply only when cash already
    covers the buys (a sell's proceeds never fund a same-reply buy);
    otherwise buys wait for the next batch, when proceeds have landed.
    """
    equity = state.equity
    if equity <= 0:
        return []
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    sells, buys = [], []
    symbols = [entry["symbol"] for entry in state.hello["symbols"]]
    for symbol in symbols:
        if state.close(symbol) is None:
            continue
        held = state.positions.get(symbol)
        held_value = state.value(symbol, held.qty) if held else 0
        want_value = int(weights.get(symbol, 0.0) * equity)
        delta = want_value - held_value
        if abs(delta) < max(min_notional, int(MIN_TRADE_FRACTION * equity)):
            continue
        if delta < 0 and held:
            if want_value == 0:
                qty = held.qty  # exit fully, no dust left behind
            else:
                qty = min(held.qty, held.qty * (-delta) // max(held_value, 1))
            if qty > 0:
                sells.append({"side": "sell", "symbol": symbol, "qty": qty,
                              "max_slippage_bps": MAX_SLIPPAGE_BPS})
        elif delta > 0:
            room = state.weight_room(symbol)
            amount = min(delta, room)
            if amount >= min_notional:
                buys.append({"side": "buy", "symbol": symbol,
                             "notional_quote_units": amount,
                             "max_slippage_bps": MAX_SLIPPAGE_BPS})
    buy_total = sum(order["notional_quote_units"] for order in buys)
    if sells and buy_total > state.cash:
        pending_buys.append(weights)
        return sells
    # Never spend cash we do not have: trim buys proportionally.
    if buy_total > state.cash and buy_total > 0:
        trimmed = []
        for order in buys:
            amount = order["notional_quote_units"] * state.cash // buy_total
            if amount >= min_notional:
                order = dict(order, notional_quote_units=amount)
                trimmed.append(order)
        buys = trimmed
    return sells + buys


def on_batch(state, batch):
    global started
    for entry in state.hello["symbols"]:
        symbol = entry["symbol"]
        history.setdefault(symbol, []).append(state.close(symbol))
    if state.warming_up:
        return []
    if pending_buys:
        return orders_to_target(state, pending_buys.pop(0))
    if not started:
        priced = [entry["symbol"] for entry in state.hello["symbols"]
                  if state.close(entry["symbol"]) is not None]
        if not priced:
            return []
        started = True
        cap = state.hello["caps"]["max_weight_bps"] / 10000.0
        weight = min(cap, INITIAL_FRACTION / len(priced))
        return orders_to_target(state, {symbol: weight for symbol in priced})
    seq = batch["seq"] - state.warmup_bars
    if seq >= LOOKBACK and (seq - LOOKBACK) % REBALANCE_EVERY == 0:
        return orders_to_target(state, target_weights(state))
    return []


if __name__ == "__main__":
    makefun_bars.run(on_batch)
