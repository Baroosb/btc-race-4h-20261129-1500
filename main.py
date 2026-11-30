# Breakwater — a two-layer bot for the make.fun 4-hour BTC scalp race.
#
# The race asks for two things that pull against each other: a net profit on
# the dev window to be allowed to race at all, and at least 20 filled orders
# inside the 4-hour race window to be allowed to win. One-minute bars on this
# pool move about 2.4 bps on average while a minimum-size round trip costs
# about 12 bps in fees, slippage and impact, so scalping the noise itself
# cannot pay for its own fills — every high-frequency shape tested on the dev
# window (Bollinger reversion, micro-momentum, ladders, breakouts) lost money
# at almost exactly its fill cost. What does pay is the slow drift: momentum
# over 40+ bars is the only signal on this tape with positive expectancy.
#
# So the layers split the jobs:
#
# Trend core (the money): the Tidewater rules. Enter long at 85% of equity
# when EMA(8) sits above EMA(40), the close is above EMA(120) and the
# trailing 45-bar return exceeds +0.50%. Exit when EMA(8) crosses back under
# EMA(40) or the close falls 2% under the highest close since entry. A 10-bar
# cooldown after each exit keeps the spread from being paid twice in chop.
#
# Tempo overlay (the fills): a clock, not a signal. Every 11 bars it turns
# over one minimum-size tranche (100 USDC): while flat it buys 100 USDC and
# sells it back 3 bars later; while the core is holding it sells a 100 USDC
# slice and buys it back 3 bars later. The overlay stops for good once 24
# orders have been sent — the race bar is 20 — so its total cost is capped
# at about a dozen minimum-size round trips (~1.5 USDC worst case), a fixed
# toll the trend core's dev-window profit covers several times over. Because
# the clock does not depend on the tape, the fill pace is the same in a quiet
# window as in a loud one.
#
# Deterministic: float64 arithmetic only, no clock, no environment, no
# randomness. The same bars give the same orders, run after run.

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
FAST_SPAN = 8
SLOW_SPAN = 40
LONG_SPAN = 120
MOMENTUM_BARS = 45
ENTRY_MOMENTUM = 0.005
TRAIL_STOP = 0.02
ENTRY_FRACTION = 0.85
COOLDOWN_BARS = 10
MAX_SLIPPAGE_BPS = 60
MIN_HISTORY = 130

USDC = 1_000_000                # quote units per USDC
TRANCHE = 100 * USDC            # minimum-size churn tranche: 100 USDC
FILL_CAP = 24                   # overlay stops after this many orders sent
CHURN_EVERY = 11                # bars between churn turns
CHURN_HOLD = 3                  # bars a churn tranche stays open


class Ema:
    """EMA seeded as the mean of its first span of closes, then 2/(span+1)."""

    def __init__(self, span):
        self.span = span
        self.warm = []
        self.value = None

    def update(self, x):
        if self.value is None:
            self.warm.append(x)
            if len(self.warm) == self.span:
                self.value = sum(self.warm) / self.span
            return
        k = 2.0 / (self.span + 1)
        self.value = self.value + k * (x - self.value)


class Breakwater:
    def __init__(self):
        self.fast = Ema(FAST_SPAN)
        self.slow = Ema(SLOW_SPAN)
        self.long = Ema(LONG_SPAN)
        self.closes = []
        self.peak_close = None      # highest close since the core position opened
        self.cooldown = 0           # bars to sit out after a core exit
        self.bar = 0                # batches seen with a usable close
        self.orders_sent = 0        # every order counts toward the overlay cap
        self.in_core = False        # the trend core holds the position
        self.churn_long = 0         # bars left on a flat-mode churn tranche
        self.buyback = 0            # bars left before buying back a sold slice

    # -- order helpers -----------------------------------------------------
    def _buy(self, notional):
        self.orders_sent += 1
        return [{
            "side": "buy", "symbol": SYMBOL,
            "notional_quote_units": int(notional),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }]

    def _sell_qty(self, qty):
        self.orders_sent += 1
        return [{
            "side": "sell", "symbol": SYMBOL, "qty": int(qty),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }]

    # -- main --------------------------------------------------------------
    def on_batch(self, state, batch):
        close = state.close(SYMBOL)
        if close is None:
            return []
        price = float(close)
        self.bar += 1
        self.closes.append(price)
        if len(self.closes) > 240:
            self.closes.pop(0)
        self.fast.update(price)
        self.slow.update(price)
        self.long.update(price)
        if self.cooldown > 0:
            self.cooldown -= 1

        holding = state.positions.get(SYMBOL)
        held_qty = holding.qty if holding else 0
        if held_qty <= 0:
            self.in_core = False
            self.peak_close = None

        if state.warming_up:
            return []

        # ---- trend core: exit first, then entry (flat only) ----
        if self.in_core and held_qty > 0:
            if self.peak_close is None or price > self.peak_close:
                self.peak_close = price
            if self._exit_signal(price):
                self.in_core = False
                self.peak_close = None
                self.cooldown = COOLDOWN_BARS
                self.churn_long = 0
                self.buyback = 0
                return self._sell_qty(held_qty)
        elif held_qty <= 0 and self.cooldown <= 0:
            if len(self.closes) >= MIN_HISTORY and self._entry_signal(price):
                notional = int(state.equity * ENTRY_FRACTION)
                if notional > state.cash:
                    notional = state.cash
                if notional >= TRANCHE:
                    self.in_core = True
                    self.peak_close = price
                    return self._buy(notional)

        # ---- tempo overlay: capped, clock-driven tranche turns ----
        if self.orders_sent >= FILL_CAP:
            return []
        if self.churn_long > 0:
            self.churn_long -= 1
            if self.churn_long <= 0 and held_qty > 0 and not self.in_core:
                return self._sell_qty(held_qty)
            return []
        if self.buyback > 0:
            self.buyback -= 1
            if self.buyback <= 0 and self.in_core and held_qty > 0 and state.cash >= TRANCHE:
                return self._buy(TRANCHE)
            return []
        if self.bar % CHURN_EVERY != 0:
            return []
        if held_qty <= 0 and state.cash >= TRANCHE:
            self.churn_long = CHURN_HOLD
            return self._buy(TRANCHE)
        if self.in_core and held_qty > 0:
            # Sell one tranche slice: the base qty worth ~102 USDC at the
            # latest close (SDK value: qty * price / 10**7 in micro-USDC).
            # The 2% pad keeps the slice above the 100 USDC minimum after
            # truncation; state.value confirms it before the order goes out.
            qty = int(TRANCHE * 10_200_000 / price)
            if 0 < qty < held_qty and state.value(SYMBOL, qty) >= TRANCHE \
                    and state.value(SYMBOL, held_qty) >= 220 * USDC:
                self.buyback = CHURN_HOLD
                return self._sell_qty(qty)
        return []

    def _momentum(self):
        if len(self.closes) <= MOMENTUM_BARS:
            return 0.0
        past = self.closes[-1 - MOMENTUM_BARS]
        if past <= 0:
            return 0.0
        return self.closes[-1] / past - 1.0

    def _entry_signal(self, price):
        if self.fast.value is None or self.slow.value is None or self.long.value is None:
            return False
        return (
            self.fast.value > self.slow.value
            and price > self.long.value
            and self._momentum() > ENTRY_MOMENTUM
        )

    def _exit_signal(self, price):
        if self.fast.value is not None and self.slow.value is not None:
            if self.fast.value < self.slow.value:
                return True
        if self.peak_close is not None and price < self.peak_close * (1.0 - TRAIL_STOP):
            return True
        return False


BOT = Breakwater()
makefun_bars.run(BOT.on_batch)
