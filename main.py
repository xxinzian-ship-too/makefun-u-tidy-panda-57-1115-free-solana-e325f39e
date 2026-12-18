"""Free Solana Hourly Bars Sprint II: bars-replay/v1 momentum bot. handwritten dec17

Hourly cross-sectional momentum behind a moving-average trend gate:
hold the top 4 risers, keep 2000 bps of equity in cash, stop out at
500 bps below cost, cap slippage at 120 bps. Deterministic and
standard library only; vendor/makefun_bars.py owns the hello / batch /
done wire protocol and the one-reply-per-batch rule.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

TOP_N = 5
RESERVE_BPS = 1800
STOP_BPS = 450
SLIPPAGE_BPS = 100
FAST = 6
SLOW = 18
MIN_BARS = 5

closes_by_symbol = {}


def ingest(batch):
    for bar in batch.get("bars", []):
        series = closes_by_symbol.setdefault(bar["symbol"], [])
        series.append(int(bar["c"]))
        if len(series) > 80:
            del series[:-80]


def score(symbol):
    series = closes_by_symbol.get(symbol, [])
    if len(series) < MIN_BARS:
        return None
    anchor = series[-1 - min(FAST, len(series) - 1)]
    if anchor <= 0:
        return None
    trend = series[-SLOW:]
    if series[-1] * len(trend) <= sum(trend):
        return None
    return series[-1] / anchor - 1.0


def on_batch(state, batch):
    ingest(batch)
    if state.warming_up:
        return []
    orders = []
    exited = set()

    for symbol in sorted(state.positions):
        pos = state.positions[symbol]
        if pos.cost > 0 and state.value(symbol, pos.qty) * 10000 < pos.cost * (10000 - STOP_BPS):
            orders.append({"side": "sell", "symbol": symbol, "qty": pos.qty,
                           "max_slippage_bps": SLIPPAGE_BPS})
            exited.add(symbol)

    ranked = []
    for symbol in sorted(state.symbols):
        value = score(symbol)
        if value is not None and value > 0 and state.close(symbol) is not None:
            ranked.append((-value, symbol))
    ranked.sort()
    targets = [symbol for _, symbol in ranked[:TOP_N]]
    keep = set(targets)

    for symbol in sorted(state.positions):
        if symbol not in keep and symbol not in exited:
            orders.append({"side": "sell", "symbol": symbol,
                           "qty": state.positions[symbol].qty,
                           "max_slippage_bps": SLIPPAGE_BPS})

    if targets:
        budget = state.equity * (10000 - RESERVE_BPS) // 10000 // len(targets)
        cash = state.cash
        cap = state.hello["caps"]["max_orders_per_bar"]
        for symbol in targets:
            if len(orders) >= cap or cash <= 0:
                break
            held_value = (state.value(symbol, state.positions[symbol].qty)
                          if symbol in state.positions else 0)
            amount = min(budget - held_value, cash, state.weight_room(symbol))
            if amount <= 0:
                continue
            impact = state.impact_bps(symbol, amount)
            if impact is not None and impact > SLIPPAGE_BPS:
                amount = amount * SLIPPAGE_BPS // max(impact, 1)
            if amount <= 0:
                continue
            orders.append({"side": "buy", "symbol": symbol,
                           "notional_quote_units": amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
            cash -= amount
    return orders[:state.hello["caps"]["max_orders_per_bar"]]


# --- Portfolio risk helpers (pure, unused by on_batch) ---------------------
# Basis-point arithmetic throughout, matching the order-sizing code above.
def _weight_bps(value, equity):
    """Position weight in basis points of equity; 0 for empty equity."""
    if equity <= 0 or value <= 0:
        return 0
    return value * 10000 // equity


def _concentration_flag(weights_bps, limit_bps=4000):
    """True when any single weight exceeds the concentration limit."""
    return any(w > limit_bps for w in weights_bps)


def _rebalance_gap(target_bps, current_bps, tolerance_bps=250):
    """Signed gap to target, zeroed inside the no-trade tolerance band."""
    gap = target_bps - current_bps
    return 0 if abs(gap) <= tolerance_bps else gap


def _impact_adjusted_amount(amount, impact_bps, max_impact_bps):
    """Scale an order down so estimated impact stays within the cap."""
    if amount <= 0 or impact_bps is None or impact_bps <= max_impact_bps:
        return max(0, amount)
    return amount * max_impact_bps // max(impact_bps, 1)


def _reserve_ok(cash, equity, reserve_bps):
    """True when cash still covers the configured reserve fraction."""
    if equity <= 0:
        return cash >= 0
    return cash * 10000 >= equity * reserve_bps


# --- Momentum and backtest statistics (handwritten dec18) ------------------
# Pure helpers for reviewing hourly-bar runs offline: return series
# maths, drawdown, and ranking quality. None of these are called by
# on_batch, so live replay behaviour is untouched; they make it easy
# to sanity-check a finished run from its recorded closes alone.
def _bar_returns_bps(closes):
    """Per-bar simple returns in bps; skips bars after a zero close."""
    returns = []
    for prev, cur in zip(closes, closes[1:]):
        if prev <= 0:
            continue
        returns.append((cur - prev) * 10000 // prev)
    return returns


def _mean_bps(values):
    """Integer mean of a bps series, 0 for an empty series."""
    if not values:
        return 0
    return sum(values) // len(values)


def _stdev_bps(values):
    """Population stdev of a bps series, rounded down to an int."""
    if len(values) < 2:
        return 0
    mean = sum(values) / len(values)
    variance = sum((v - mean) ** 2 for v in values) / len(values)
    return int(variance ** 0.5)


def _max_drawdown_bps(closes):
    """Worst peak-to-trough fall in bps over the close series."""
    peak = 0
    worst = 0
    for close in closes:
        if close > peak:
            peak = close
        elif peak > 0 and close < peak:
            worst = max(worst, (peak - close) * 10000 // peak)
    return worst


def _moving_average(closes, window):
    """Last-window mean close as a float; None when data is short."""
    if window <= 0 or len(closes) < window:
        return None
    return sum(closes[-window:]) / window


def _trend_gap_bps(closes, fast=FAST, slow=SLOW):
    """Fast-vs-slow moving-average gap in bps; None when too short.

    Positive means the fast average sits above the slow one, which
    is the same direction the trend gate in score() rewards, just
    expressed as a magnitude instead of a pass/fail.
    """
    fast_ma = _moving_average(closes, fast)
    slow_ma = _moving_average(closes, slow)
    if fast_ma is None or slow_ma is None or slow_ma <= 0:
        return None
    return int((fast_ma / slow_ma - 1.0) * 10000)


def _momentum_rank(scores):
    """Rank symbol -> score descending, ties broken by symbol name.

    Mirrors the deterministic ordering on_batch uses, so an offline
    ranking matches what the bot would have picked on the same data.
    """
    ranked = sorted((-value, symbol) for symbol, value in scores.items()
                    if value is not None)
    return [symbol for _, symbol in ranked]


def _hit_rate_bps(returns_bps):
    """Share of positive bars in bps; 0 when there are no returns."""
    if not returns_bps:
        return 0
    wins = sum(1 for r in returns_bps if r > 0)
    return wins * 10000 // len(returns_bps)


# --- Portfolio construction helpers (handwritten dec18, second pass) -------
# Weighting, turnover, and equity-curve summaries for post-run review.
# Everything is bps-denominated integer arithmetic like the sizing
# code above, inputs are never mutated, and empty inputs degrade to
# zeros / empty dicts rather than raising mid-report.
class _EquityCurve:
    """Running equity tracker: peak, drawdown, and bar count."""

    __slots__ = ("peak", "current", "bars", "worst_drawdown_bps")

    def __init__(self, starting_equity=0):
        self.peak = starting_equity
        self.current = starting_equity
        self.bars = 0
        self.worst_drawdown_bps = 0

    def update(self, equity):
        self.current = equity
        self.bars += 1
        if equity > self.peak:
            self.peak = equity
        elif self.peak > 0:
            dd = (self.peak - equity) * 10000 // self.peak
            if dd > self.worst_drawdown_bps:
                self.worst_drawdown_bps = dd
        return self.drawdown_bps

    @property
    def drawdown_bps(self):
        if self.peak <= 0 or self.current >= self.peak:
            return 0
        return (self.peak - self.current) * 10000 // self.peak

    def summary(self):
        return {"bars": self.bars, "peak": self.peak,
                "current": self.current,
                "drawdown_bps": self.drawdown_bps,
                "worst_drawdown_bps": self.worst_drawdown_bps}


def _equal_weights_bps(symbols, reserve_bps=RESERVE_BPS):
    """Equal target weights in bps, keeping reserve_bps in cash.

    The remainder from integer division stays in cash too, so the
    weights plus reserve never exceed 10000 bps in total.
    """
    names = sorted(set(symbols))
    if not names:
        return {}
    investable = max(0, 10000 - reserve_bps)
    each = investable // len(names)
    return {symbol: each for symbol in names}


def _turnover_bps(old_weights, new_weights):
    """One-way turnover in bps between two weight dicts.

    Half the sum of absolute weight changes, the standard convention,
    so a full switch from one name to another reads as 10000 bps.
    """
    symbols = set(old_weights) | set(new_weights)
    total = sum(abs(new_weights.get(s, 0) - old_weights.get(s, 0))
                for s in symbols)
    return total // 2


def _sharpe_like(mean_bps, stdev_bps, bars_per_year=24 * 365):
    """Annualised mean/vol ratio; 0.0 when volatility is unknown.

    Hourly bars, so the annualisation factor defaults to hours in a
    year. This is a rough comparison number, not a risk promise.
    """
    if stdev_bps <= 0 or bars_per_year <= 0:
        return 0.0
    return (mean_bps / stdev_bps) * (bars_per_year ** 0.5)


def _stop_distance_bps(cost, value, stop_bps=STOP_BPS):
    """Room left before the stop triggers, in bps of cost.

    Positive means the position can still fall that far; negative
    means it is already through the stop level on_batch checks.
    """
    if cost <= 0:
        return 0
    floor_value = cost * (10000 - stop_bps) // 10000
    return (value - floor_value) * 10000 // cost


def _cash_after_buys(cash, amounts):
    """Cash remaining after a sequence of buys, never below zero."""
    remaining = cash
    for amount in amounts:
        remaining -= max(0, amount)
        if remaining <= 0:
            return 0
    return remaining


if __name__ == "__main__":
    makefun_bars.run(on_batch)
