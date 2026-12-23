#!/usr/bin/env python3
"""Clean hourly Solana paper-trading bot (bars-replay/v1).

Strategy, in one paragraph: a long-only, cash-aware trend allocator
for hourly bars, built to beat buy-and-hold mainly by not riding
broad downtrends.  Each symbol is judged on a slow trend (12h EMA
against 36h EMA, price against the 36h EMA, 24h/48h momentum), and
the universe as a whole sets gross exposure through its median trend:
a falling median symbol means new money stays in USDC, a rising one
means most of the account is invested across the strongest qualifying
symbols with volatility-damped weights and per-symbol caps.  The
bot is deliberately sticky -- entries need a clear trend, exits need
a confirmed trend break (three consecutive bars, after a minimum
holding period), and small target drifts are ignored -- because on
hourly bars the fee/slippage cost of churn eats a naive crossover
system alive.  A stop cuts positions far below cost in a negative
trend, and a drawdown guard scales exposure down as the equity curve
falls from its peak.  Fully deterministic: no randomness, no clock,
sorted iteration everywhere.  Paper trading only; the bot only ever
emits protocol orders on stdout.
"""

import json
import math
import sys

# --- Strategy parameters (round numbers, chosen a priori) -----------------
FAST_EMA = 12           # hours
SLOW_EMA = 36           # hours; a day and a half of hourly bars
MOMENTUM_BARS = 24      # short momentum lookback
LONG_MOMENTUM_BARS = 48  # long momentum lookback
VOL_BARS = 48           # volatility lookback
MIN_HISTORY = 38        # closes needed before any buy is considered
BUY_EVERY = 6           # consider new buys at most every 6th bar
MIN_HOLD_BARS = 12      # minimum holding period before a trend exit
EXIT_CONFIRM_BARS = 3   # consecutive exit-signal bars required to sell
MAX_POSITIONS_OWN = 7   # own cap, further limited by harness caps
MAX_WEIGHT_OWN = 0.30   # own per-symbol cap (fraction of equity)
GROUP_CAP = 0.35        # combined cap for near-duplicate exposures
GROUPS = (frozenset(("SOL", "JITOSOL")),)  # same underlying, two wrappers
CASH_RESERVE = 0.02     # keep 2% of equity in cash for fees/slippage
BUY_BAND = 0.08         # only buy if underweight by 8%+ of equity
TRIM_BAND = 0.12        # only trim if overweight by 12%+ of equity
STOP_LOSS = 0.10        # cut a position 10% below cost if trend is negative
DD_FULL_STOP = 0.15     # drawdown at which gross exposure scales to zero
MAX_SLIPPAGE_BPS = 150  # refuse fills worse than 1.5% vs decision price
REJECT_COOLDOWN = 12    # bars to leave a symbol alone after a rejection


def ema_last(values, span):
    """Exponential moving average (seeded with first value), last point."""
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out += k * (v - out)
    return out


def stdev(values):
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / (len(values) - 1))


def median(values):
    if not values:
        return 0.0
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return 0.5 * (ordered[mid - 1] + ordered[mid])


class SymbolState:
    __slots__ = ("price_scale", "qty_scale", "closes", "last_price",
                 "cooldown_until", "held_since", "exit_streak")

    def __init__(self, price_scale, qty_scale):
        self.price_scale = price_scale
        self.qty_scale = qty_scale
        self.closes = []
        self.last_price = 0.0
        self.cooldown_until = -1
        self.held_since = None   # seq of the buy fill that opened the position
        self.exit_streak = 0     # consecutive bars with an exit signal


class Bot:
    def __init__(self):
        self.symbols = {}          # symbol -> SymbolState
        self.quote_scale = 6
        self.max_open = MAX_POSITIONS_OWN
        self.max_orders = 8
        self.max_weight = MAX_WEIGHT_OWN
        self.min_notional_units = 0
        self.warmup_bars = 0
        self.batches_seen = 0
        self.peak_equity = 0.0
        self.order_counter = 0

    # -- protocol setup -----------------------------------------------------
    def on_hello(self, msg):
        capital = msg.get("capital") or {}
        self.quote_scale = int(capital.get("quote_scale", 6))
        caps = msg.get("caps") or {}
        self.max_open = max(1, min(MAX_POSITIONS_OWN,
                                   int(caps.get("max_open_positions",
                                                MAX_POSITIONS_OWN))))
        self.max_orders = max(1, int(caps.get("max_orders_per_bar", 8)))
        cap_weight = int(caps.get("max_weight_bps", 10000)) / 10000.0
        self.max_weight = min(MAX_WEIGHT_OWN, cap_weight)
        fees = msg.get("fees") or {}
        self.min_notional_units = int(fees.get("min_notional_quote_units", 0))
        self.warmup_bars = int(msg.get("warmup_bars", 0) or 0)
        for entry in msg.get("symbols") or []:
            symbol = entry.get("symbol")
            if symbol:
                self.symbols[symbol] = SymbolState(
                    int(entry.get("price_scale", 0)),
                    int(entry.get("qty_scale", 0)))

    # -- feature extraction -------------------------------------------------
    def features(self, state):
        closes = state.closes
        if len(closes) < MIN_HISTORY or closes[-1] <= 0:
            return None
        fast = ema_last(closes, FAST_EMA)
        slow = ema_last(closes, SLOW_EMA)
        price = closes[-1]
        returns = [math.log(closes[i] / closes[i - 1])
                   for i in range(len(closes) - min(VOL_BARS, len(closes) - 1),
                       len(closes))
                   if closes[i - 1] > 0 and closes[i] > 0]
        return {
            "price": price,
            "trend_gap": fast / slow - 1.0 if slow > 0 else 0.0,
            "above_slow": price / slow - 1.0 if slow > 0 else 0.0,
            "momentum": price / closes[-1 - MOMENTUM_BARS] - 1.0,
            "long_momentum": price / closes[-1 - min(LONG_MOMENTUM_BARS,
                                                    len(closes) - 1)] - 1.0,
            "daily_vol": stdev(returns) * math.sqrt(24.0),
        }

    def qualifies(self, feat):
        """Entry needs a clear, not merely positive, trend."""
        return (feat["trend_gap"] > 0.004
                and feat["above_slow"] > 0.0
                and feat["momentum"] > 0.0
                and feat["long_momentum"] > 0.0)

    def exit_signal(self, feat):
        """Exit needs a real break: price well under the slow EMA with
        the fast EMA below it, or a deep 48h slide.  Single noisy bars
        and small dips below the EMA are ignored (hysteresis)."""
        return ((feat["above_slow"] < -0.01 and feat["trend_gap"] < 0.0)
                or feat["long_momentum"] < -0.06)

    # -- target portfolio (for buys only; sells use exit rules) -------------
    def gross_exposure(self, feats):
        """Fraction of equity to aim to have invested, from the median
        symbol's trend.  Broad downtrend -> 0 (sit in cash)."""
        gaps = [f["trend_gap"] for f in feats.values()]
        aboves = [f["above_slow"] for f in feats.values()]
        long_moms = [f["long_momentum"] for f in feats.values()]
        votes = 0
        if median(gaps) > 0.0:
            votes += 1
        if median(aboves) > 0.0:
            votes += 1
        if median(long_moms) > 0.0:
            votes += 1
        if votes == 3:
            return 1.0 - CASH_RESERVE
        if votes == 2:
            return 0.85
        if votes == 1:
            return 0.45
        return 0.0

    def target_weights(self, feats, held, gross, seq):
        if gross <= 0.0:
            return {}
        candidates = []
        for symbol in sorted(feats):
            feat = feats[symbol]
            if seq < self.symbols[symbol].cooldown_until:
                continue
            if symbol in held:
                # Keep existing positions in the target set while their
                # trend is not broken; do not rotate out on rank alone.
                if self.exit_signal(feat):
                    continue
            elif not self.qualifies(feat):
                continue
            vol = max(feat["daily_vol"], 0.01)
            score = (0.5 * feat["long_momentum"]
                     + 0.5 * feat["momentum"]) / vol
            candidates.append((score, symbol, vol))
        candidates.sort(key=lambda item: (-item[0], item[1]))
        chosen = candidates[:self.max_open]
        # A held symbol pushed out of the top set by newcomers is kept
        # if there is a free slot, to avoid pointless rotation.
        if len(chosen) < self.max_open:
            chosen_symbols = {s for _, s, _ in chosen}
            for score, symbol, vol in candidates:
                if symbol in held and symbol not in chosen_symbols:
                    chosen.append((score, symbol, vol))
                    if len(chosen) >= self.max_open:
                        break
        if not chosen:
            return {}
        # Volatility-damped weights: 1/sqrt(vol) gives calmer symbols
        # more without starving high-beta names entirely.
        weights = {}
        inv_total = sum(1.0 / math.sqrt(vol) for _, _, vol in chosen)
        for _, symbol, vol in chosen:
            weights[symbol] = gross * (1.0 / math.sqrt(vol)) / inv_total
        for _ in range(8):
            excess = 0.0
            for symbol in sorted(weights):
                if weights[symbol] > self.max_weight:
                    excess += weights[symbol] - self.max_weight
                    weights[symbol] = self.max_weight
            for group in GROUPS:
                members = [s for s in sorted(weights) if s in group]
                total = sum(weights[s] for s in members)
                if total > GROUP_CAP and total > 0:
                    for s in members:
                        weights[s] *= GROUP_CAP / total
            if excess <= 1e-9:
                break
            room = [s for s in sorted(weights)
                    if weights[s] < self.max_weight - 1e-9]
            if not room:
                break
            share = excess / len(room)
            for s in room:
                weights[s] += share
        return {s: w for s, w in weights.items() if w > 0.005}

    # -- order construction -------------------------------------------------
    def next_client_id(self, seq):
        self.order_counter += 1
        return "b%d-%d" % (seq, self.order_counter)

    def on_batch(self, msg):
        seq = int(msg.get("seq", 0))
        self.batches_seen += 1
        for bar in msg.get("bars") or []:
            state = self.symbols.get(bar.get("symbol"))
            if state is None:
                continue
            try:
                close = int(bar.get("c", 0)) / (10 ** state.price_scale)
            except (TypeError, ValueError):
                continue
            if close > 0:
                state.closes.append(close)
                state.last_price = close
        for fill in msg.get("fills") or []:
            state = self.symbols.get(fill.get("symbol"))
            if state is None:
                continue
            if fill.get("status") == "rejected":
                state.cooldown_until = seq + REJECT_COOLDOWN
            elif fill.get("side") == "buy" and state.held_since is None:
                state.held_since = seq

        account = msg.get("account") or {}
        quote_unit = 10 ** self.quote_scale
        cash = int(account.get("cash_quote_units", 0)) / quote_unit
        equity = int(account.get("equity_quote_units", 0)) / quote_unit
        positions = {}
        for pos in account.get("positions") or []:
            symbol = pos.get("symbol")
            state = self.symbols.get(symbol)
            if state is None:
                continue
            qty = int(pos.get("qty", 0)) / (10 ** state.qty_scale)
            cost = int(pos.get("cost_quote_units", 0)) / quote_unit
            if qty > 0:
                positions[symbol] = {"qty": qty, "cost": cost,
                                     "qty_units": int(pos.get("qty", 0))}
        for symbol, state in self.symbols.items():
            if symbol not in positions:
                state.held_since = None
                state.exit_streak = 0

        # Warmup: the harness rejects orders here, so never send any.
        # batches_seen counts this batch, so trading starts strictly
        # after `warmup_bars` batches have been observed.
        if self.batches_seen <= self.warmup_bars or equity <= 0:
            return []

        # Drawdown guard: scale gross exposure down linearly as equity
        # falls from its peak; at DD_FULL_STOP no new buys at all.
        if equity > self.peak_equity:
            self.peak_equity = equity
        drawdown = 0.0
        if self.peak_equity > 0:
            drawdown = 1.0 - equity / self.peak_equity
        dd_scale = max(0.0, 1.0 - drawdown / DD_FULL_STOP)

        feats = {}
        for symbol in sorted(self.symbols):
            feat = self.features(self.symbols[symbol])
            if feat is not None:
                feats[symbol] = feat

        gross = self.gross_exposure(feats) * dd_scale
        targets = self.target_weights(feats, set(positions), gross, seq)

        current_value = {}
        for symbol, pos in positions.items():
            current_value[symbol] = pos["qty"] * self.symbols[symbol].last_price

        sells = []   # (priority, symbol, fraction_of_position)
        for symbol in sorted(positions):
            pos = positions[symbol]
            state = self.symbols[symbol]
            feat = feats.get(symbol)
            price = state.last_price
            avg_cost = pos["cost"] / pos["qty"] if pos["qty"] > 0 else 0.0
            stopped = (avg_cost > 0 and price < avg_cost * (1.0 - STOP_LOSS)
                       and feat is not None and feat["trend_gap"] < 0.0)
            if stopped:
                sells.append((0, symbol, 1.0))
                continue
            if feat is not None and self.exit_signal(feat):
                state.exit_streak += 1
            else:
                state.exit_streak = 0
            held_long_enough = (state.held_since is None
                                or seq - state.held_since >= MIN_HOLD_BARS)
            if state.exit_streak >= EXIT_CONFIRM_BARS and held_long_enough:
                sells.append((1, symbol, 1.0))
                continue
            # Trim only a gross overweight; never sell merely because a
            # symbol dropped out of the target set or gross fell.
            target_value = targets.get(symbol, 0.0) * equity
            excess = current_value[symbol] - target_value
            if (symbol in targets and excess > TRIM_BAND * equity
                    and current_value[symbol] > 0):
                sells.append((2, symbol,
                              min(1.0, excess / current_value[symbol])))

        buys = []    # (symbol, notional_dollars)
        if seq % BUY_EVERY == 0 and gross > 0.0:
            selling_out = {sym for _, sym, frac in sells if frac >= 1.0}
            open_after = len([s for s in positions if s not in selling_out])
            spendable = max(0.0, cash - CASH_RESERVE * equity)
            ranked = sorted(targets.items(), key=lambda kv: (-kv[1], kv[0]))
            for symbol, weight in ranked:
                if spendable <= 0:
                    break
                if symbol in selling_out:
                    continue
                want = weight * equity - current_value.get(symbol, 0.0)
                if want <= BUY_BAND * equity:
                    continue
                if symbol not in positions and open_after >= self.max_open:
                    continue
                notional = min(want, spendable)
                if notional * quote_unit < self.min_notional_units:
                    continue
                buys.append((symbol, notional))
                spendable -= notional
                if symbol not in positions:
                    open_after += 1

        orders = []
        sells.sort(key=lambda item: (item[0], item[1]))
        for _, symbol, fraction in sells:
            if len(orders) >= self.max_orders:
                break
            pos = positions[symbol]
            qty_units = pos["qty_units"] if fraction >= 1.0 \
                else int(pos["qty_units"] * fraction)
            if qty_units <= 0:
                continue
            state = self.symbols[symbol]
            notional_units = (qty_units / (10 ** state.qty_scale)) \
                * state.last_price * quote_unit
            if notional_units < self.min_notional_units and fraction < 1.0:
                continue  # dust trim; leave it rather than be rejected
            orders.append({
                "side": "sell",
                "client_id": self.next_client_id(seq),
                "symbol": symbol,
                "qty": str(qty_units),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
        for symbol, notional in buys:
            if len(orders) >= self.max_orders:
                break
            orders.append({
                "side": "buy",
                "client_id": self.next_client_id(seq),
                "symbol": symbol,
                "notional_quote_units": str(int(notional * quote_unit)),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
        return orders


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": int(msg.get("seq", 0)),
                     "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
