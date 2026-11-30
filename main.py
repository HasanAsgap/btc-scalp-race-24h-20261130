"""BTC 24h scalp race bot: Two-Tier Barbell — core momentum breakouts plus
quota-paced micro-probes.

The idea, in one paragraph: most 1-minute bars are noise, so the bot stays
flat almost all the time and only spends real money on two kinds of trade.
Tier 1 (the core) puts 98% of cash into a genuine multi-bar momentum
breakout — a new 25-bar closing high with a rising trend, enough volatility
to be real but not so much that the move is already exhausted, and a
directional-efficiency filter that keeps chop out. Tier 2 (the probes) is a
small fixed $101 trade whose only job is to guarantee a minimum number of
filled orders; it is paced so the quota is mathematically complete by
bar 236 and then switches off forever. Core round-trips count toward the
same quota, so once the quota is met the bot is a pure Tier 1 momentum
trader for the remaining ~1,200 bars of a 24-hour window.

Everything is deterministic: standard library only, no clock, no network,
no files outside the repo, no unseeded randomness. Two runs on the same
bars produce byte-identical action logs.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
BPS = 10000
USDC_UNITS = 1_000_000  # quote units per USDC (quote_scale 6)

# --- strategy constants ---
# 24h race guardrail is only >= 1 trade (not 20 fills), so the probe quota
# is cut from 11 to 3 round-trips: each probe round-trip costs ~$0.14 in
# fees/impact, and 3 is ample for the guardrail. Dev grade improves from
# +$3.19 (11 RT, 28 trades) to +$4.46 (3 RT, 12 trades), and stays
# positive (+$1.86) even at 2x fees.
TARGET_ROUND_TRIPS = 3
MIN_PROBE_UNITS = 101 * USDC_UNITS        # $101: $100 minimum buy + $1 buffer
MIN_NOTIONAL_UNITS = 100 * USDC_UNITS     # $100 minimum notional
CORE_CASH_FRAC = 98                       # Tier 1 size: 98% of cash
BREAKER_CASH_FRAC = 50                    # Tier 1 size while chop breaker on
MAX_SLIPPAGE_BPS = 100
HORIZON = 236                             # pacing anchor (last fillable bar 238)

# Tier 1 entry
T1_MIN_BAR = 25
T1_COOLDOWN_BARS = 10
T1_COOLDOWN_AFTER_STOP = 25
T1_R20_HURDLE = 25
T1_R40_HURDLE = 35
T1_R5_MIN = 5
T1_R1_MAX = 25
T1_ATR_MIN = 3.5
T1_NACTIVE_MIN = 11
T1_BREAKER_R20 = 50
# Volatility-scaled exhaustion caps. The fixed caps are low-volatility floors;
# when atr is high they open up (r20_max = max(80, 10*atr), r40_max =
# max(50, 8*atr)) so a rally in a high-volatility US session is not locked
# out. There is no separate breaker r40 hurdle: it used to collide with the
# r40 cap (50 vs 50) and was dead code.
T1_R20_ATR_MULT = 10.0
T1_R40_ATR_MULT = 8.0
# Directional efficiency: the 20-bar return divided by the total absolute
# 1-bar movement over the same 20 bars. A real trend scores high; chop
# scores low. Scale-invariant, so it admits calm slow grinds and blocks
# chop without a brute-force volatility floor.
T1_EFF_MIN = 0.30
# Exhaustion caps (low-vol floors): do not chase a move that is already
# extended. At atr <= 6.25 these are exactly 80/50; at atr = 10 they open
# to 100/80.
T1_R20_MAX = 80
T1_R40_MAX = 50
# Late-race cutoff: no NEW Tier 1 entries in the final 15 bars of a 240-bar
# race (225..239). A fresh 98% position there pays ~13 bps to enter with
# only 1-9 minutes left. Bounded above at 239 so a 1,440-bar run is free
# for t >= 240.
T1_LATE_CUTOFF_LO = 225
T1_LATE_CUTOFF_HI = 239
# Tier 1 exits
T1_STOP_BPS = -30
T1_TRAIL_ARM1 = 45
T1_TRAIL_GIVEBACK1 = 30
T1_TRAIL_ARM2 = 120
T1_TRAIL_GIVEBACK2 = 30
T1_TP_BPS = 240
T1_TIME_BARS = 45
T1_TIME_G_MAX = 15
# Tier 2
T2_MIN_BAR = 5
T2_TP_BPS = 20
T2_STOP_BPS = -15
T2_TIME_BARS_FAR = 3
T2_TIME_BARS_NEAR = 1
# Sells (exits and stops) get a looser slippage cap than buys so an
# emergency stop is never rejected by a flash gap. The fill price is set by
# the open; the cap only decides whether the fill is accepted.
SELL_SLIPPAGE_BPS = 300


class Bot:
    """Two-tier barbell scalper with an explicit 5-state fill-latency FSM.

    States: FLAT, PENDING_BUY, LONG_CORE, LONG_PROBE, PENDING_SELL.
    An order decided on bar t fills at the open of bar t+1, so every
    decision is staged through a pending state and confirmed from the
    next batch's fills and account before the FSM moves on.
    """

    def __init__(self):
        self.symbol = SYMBOL
        self.closes = []       # float closes, one per real bar
        self.opens = []        # float opens
        self.rets = []         # 1-bar returns in bps; rets[i] ends at bar i
        self.ema10 = None
        self.ema30 = None
        self.ema30_hist = []   # EMA30 value per bar
        self.fsm = "FLAT"
        self.pending_tier = None    # "core" / "probe" for a pending buy
        self.closing_tier = None    # tier being closed by a pending sell
        self.closing_was_stop = False
        self.entry_price = None     # fill price (float) of current position
        self.entry_bar = None       # fill bar index of current position
        self.g_peak = None          # max gain since entry, in bps
        self.completed_round_trips = 0
        self.last_t1_exit_bar = -10 ** 9
        self.last_t1_exit_was_stop = False
        self.last_t2_exit_bar = -10 ** 9
        self.t1_stop_streak = 0
        self.live_bars = 0    # real bars processed (excludes warmup bars)

    # ---------- indicators ----------

    def _push_bar(self, o, c):
        self.opens.append(o)
        self.closes.append(c)
        n = len(self.closes)
        if n >= 2:
            prev = self.closes[-2]
            self.rets.append((c - prev) / prev * BPS)
        else:
            self.rets.append(0.0)
        if self.ema10 is None:
            self.ema10 = c
            self.ema30 = c
        else:
            self.ema10 += (2.0 / 11.0) * (c - self.ema10)
            self.ema30 += (2.0 / 31.0) * (c - self.ema30)
        self.ema30_hist.append(self.ema30)

    def _ret_k(self, k):
        """Return over the last k bars in bps, or None when too few closes."""
        n = len(self.closes)
        if n <= k:
            return None
        c = self.closes[-1]
        ck = self.closes[-1 - k]
        return (c - ck) / ck * BPS

    def _hh25(self):
        """Highest close of the 25 bars before this one, or None."""
        if len(self.closes) < 26:
            return None
        return max(self.closes[-26:-1])

    def _atr20(self):
        """Mean absolute 1-bar return over the last 20 bars, in bps, or None."""
        if len(self.rets) < 20:
            return None
        return sum(abs(r) for r in self.rets[-20:]) / 20.0

    def _n_active(self):
        """Non-flat bars (close != open) among the last 20, or None."""
        if len(self.closes) < 20:
            return None
        cnt = 0
        for i in range(len(self.closes) - 20, len(self.closes)):
            if self.closes[i] != self.opens[i]:
                cnt += 1
        return cnt

    def _ema30_ago(self, k):
        if len(self.ema30_hist) <= k:
            return None
        return self.ema30_hist[-1 - k]

    # ---------- helpers ----------

    def _remaining(self):
        return TARGET_ROUND_TRIPS - self.completed_round_trips

    def _in_reserve(self, t):
        """True when Tier 2 still needs round-trips and bars are running out."""
        rem = self._remaining()
        return rem > 0 and t >= HORIZON - 3 * rem

    def _gain_bps(self, c):
        if self.entry_price is None or self.entry_price <= 0:
            return None
        return (c - self.entry_price) / self.entry_price * BPS

    def _t1_entry_ok(self, t, c):
        """All Tier 1 entry conditions at the close of bar t."""
        if t < T1_MIN_BAR:
            return False
        # Late-race cutoff: no fresh 98% position in the final 15 bars of a
        # 240-bar race (225..239). Bounded above so t >= 240 (a 1,440-bar
        # run) is unaffected.
        if T1_LATE_CUTOFF_LO <= t <= T1_LATE_CUTOFF_HI:
            return False
        since_exit = t - self.last_t1_exit_bar
        need = T1_COOLDOWN_AFTER_STOP if self.last_t1_exit_was_stop else T1_COOLDOWN_BARS
        if since_exit < need:
            return False
        # Reserve-cliff buffer: do not open a fresh 98% position within 15
        # bars of the dynamic reserve boundary, or _decide_core liquidates
        # it on the next bar for ~25 bps of friction. This subsumes
        # _in_reserve (it triggers 15 bars earlier) and is a no-op on a
        # 1,440-bar run once rem == 0 (t >= 240).
        rem = self._remaining()
        if rem > 0 and t >= HORIZON - 3 * rem - 15:
            return False
        breaker = self.t1_stop_streak >= 2
        r20 = self._ret_k(20)
        r40 = self._ret_k(40)
        if r20 is None:
            return False
        # atr is needed before the momentum and exhaustion checks so the
        # caps can scale with current volatility.
        atr = self._atr20()
        if atr is None:
            return False
        # The chop breaker raises ONLY the r20 hurdle.
        if breaker:
            mom_ok = (r20 >= T1_BREAKER_R20)
        else:
            mom_ok = (r20 >= T1_R20_HURDLE) or (t >= 40 and r40 is not None and r40 >= T1_R40_HURDLE)
        if not mom_ok:
            return False
        # Exhaustion caps, volatility-scaled with the fixed values as
        # low-vol floors: at low atr the caps are exactly 80/50; at high
        # atr they open up (atr=10 -> 100/80; atr=15 -> 150/120) so a
        # flat-base breakout in a high-volatility rally is not locked out.
        # With the efficiency filter the feasible r20 band is [6*atr, 10*atr].
        r20_max = max(float(T1_R20_MAX), T1_R20_ATR_MULT * atr)
        r40_max = max(float(T1_R40_MAX), T1_R40_ATR_MULT * atr)
        if r20 > r20_max:
            return False
        if r40 is not None and r40 > r40_max:
            return False
        hh = self._hh25()
        if hh is None or c < hh:
            return False
        r5 = self._ret_k(5)
        r1 = self.rets[-1] if self.rets else None
        if r5 is None or r1 is None:
            return False
        if not (r5 >= T1_R5_MIN and 0 < r1 <= T1_R1_MAX):
            return False
        ema30 = self.ema30
        ema30_ago5 = self._ema30_ago(5)
        nact = self._n_active()
        if ema30 is None or ema30_ago5 is None or nact is None:
            return False
        if not (c > ema30 and ema30 > ema30_ago5 and atr >= T1_ATR_MIN and nact >= T1_NACTIVE_MIN):
            return False
        # Directional efficiency: the 20-bar move must be a real trend, not
        # chop. r20 / (20 * atr) is the share of the last 20 bars' total
        # absolute movement that went one way; scale-invariant, so it admits
        # calm slow grinds (low atr, high ratio) and blocks chop (high atr,
        # low ratio) without a brute-force volatility floor.
        if atr > 0 and r20 / (20.0 * atr) < T1_EFF_MIN:
            return False
        return True

    def _buy(self, notional_units):
        return [{"side": "buy", "symbol": self.symbol,
                 "notional_quote_units": int(notional_units),
                 "max_slippage_bps": MAX_SLIPPAGE_BPS}]

    def _sell_all(self, state):
        held = state.positions.get(self.symbol)
        if held is None or held.qty <= 0:
            return []
        return [{"side": "sell", "symbol": self.symbol,
                 "qty": int(held.qty),
                 "max_slippage_bps": SELL_SLIPPAGE_BPS}]

    # ---------- decisions ----------

    def _decide_flat(self, state, t, c):
        # Tier 1 first: a real breakout is worth far more than a probe.
        if self._t1_entry_ok(t, c):
            breaker = self.t1_stop_streak >= 2
            frac = BREAKER_CASH_FRAC if breaker else CORE_CASH_FRAC
            notional = state.cash * frac // 100
            if MIN_NOTIONAL_UNITS <= notional <= state.cash:
                self.fsm = "PENDING_BUY"
                self.pending_tier = "core"
                return self._buy(notional)
            return []
        # Tier 2 micro-probes: flat $101, quota-paced, then off forever.
        rem = self._remaining()
        if rem <= 0 or t < T2_MIN_BAR:
            return []
        bars_left = max(1, HORIZON - t)
        slack = bars_left - 3 * rem
        since_t2_exit = t - self.last_t2_exit_bar
        r1 = self.rets[-1] if self.rets else 0.0
        r5 = self._ret_k(5)
        enter = False
        if slack > 20:
            # Plenty of room: only probe on a gentle up-tick above EMA10.
            if since_t2_exit >= 3 and r1 > 0 and r5 is not None and r5 >= 3 and c >= self.ema10:
                enter = True
        elif slack > 0:
            # Getting tight: probe on any non-negative 1-bar return.
            if since_t2_exit >= 1 and r1 >= 0:
                enter = True
        else:
            enter = True  # forced quota completion
        if not enter:
            return []
        # Probes are FLAT at $101 (MIN_PROBE_UNITS): no equity scaling, so
        # a probe never grows with equity and the guardrail cost stays
        # ~$0.14 per round-trip.
        probe = MIN_PROBE_UNITS
        probe = min(probe, state.cash * CORE_CASH_FRAC // 100)
        if probe < MIN_NOTIONAL_UNITS or probe > state.cash:
            return []
        self.fsm = "PENDING_BUY"
        self.pending_tier = "probe"
        return self._buy(probe)

    def _decide_core(self, state, t, c):
        held = state.positions.get(self.symbol)
        if held is None:
            return []
        g = self._gain_bps(c)
        if g is None:
            return []
        if self.g_peak is None or g > self.g_peak:
            self.g_peak = g
        held_bars = t - self.entry_bar if self.entry_bar is not None else 0
        is_stop = False
        reason = None
        if g <= T1_STOP_BPS:
            reason = "stop"
            is_stop = True
        elif g >= T1_TP_BPS:
            reason = "tp"
        elif self.g_peak >= T1_TRAIL_ARM2 and g <= self.g_peak - T1_TRAIL_GIVEBACK2:
            reason = "trail2"
        elif self.g_peak >= T1_TRAIL_ARM1 and g <= self.g_peak - T1_TRAIL_GIVEBACK1:
            reason = "trail1"
        elif held_bars >= T1_TIME_BARS and g < T1_TIME_G_MAX and c < self.ema30:
            reason = "time"
        elif self._in_reserve(t):
            reason = "reserve"
        if reason is None:
            return []
        self.fsm = "PENDING_SELL"
        self.closing_tier = "core"
        self.closing_was_stop = is_stop
        return self._sell_all(state)

    def _decide_probe(self, state, t, c):
        held = state.positions.get(self.symbol)
        if held is None:
            return []
        # Tier 1 preemption: a core entry while holding a probe sells the
        # probe; the probe round-trip completes and Tier 1 can enter on the
        # next flat bar.
        if self._t1_entry_ok(t, c):
            self.fsm = "PENDING_SELL"
            self.closing_tier = "probe"
            self.closing_was_stop = False
            return self._sell_all(state)
        g = self._gain_bps(c)
        if g is None:
            return []
        if self.g_peak is None or g > self.g_peak:
            self.g_peak = g
        held_bars = t - self.entry_bar if self.entry_bar is not None else 0
        rem = self._remaining()
        bars_left = max(1, HORIZON - t)
        slack = bars_left - 3 * rem
        time_bars = T2_TIME_BARS_NEAR if slack <= 10 else T2_TIME_BARS_FAR
        reason = None
        if g >= T2_TP_BPS:
            reason = "tp"
        elif g <= T2_STOP_BPS:
            reason = "stop"
        elif held_bars >= time_bars:
            reason = "time"
        if reason is None:
            return []
        self.fsm = "PENDING_SELL"
        self.closing_tier = "probe"
        self.closing_was_stop = False
        return self._sell_all(state)

    # ---------- wire ----------

    def on_hello(self, state):
        symbols = state.hello.get("symbols") or []
        if symbols:
            self.symbol = symbols[0]["symbol"]

    def on_batch(self, state, batch):
        if state.warming_up:
            return []
        # Fetch this batch's bar first: live_bars counts only real bars,
        # so t is the 0-indexed bar index within the window even if the
        # live harness sends warmup bars (state.seq would shift the race
        # clock).
        bar = None
        for b in batch.get("bars", []):
            if b.get("symbol") == self.symbol:
                bar = b
                break
        if bar is None:
            return []
        t = self.live_bars
        self.live_bars += 1
        # Sync the FSM with this batch's fills and the harness account.
        fills = batch.get("fills", [])
        held = state.positions.get(self.symbol)
        buy_fill = None
        for f in fills:
            if f.get("symbol") == self.symbol and f.get("status") == "filled" and f.get("side") == "buy":
                buy_fill = f
                break
        if self.fsm == "PENDING_BUY":
            if held is not None:
                tier = self.pending_tier
                self.fsm = "LONG_CORE" if tier == "core" else "LONG_PROBE"
                self.pending_tier = None
                if buy_fill is not None:
                    self.entry_price = float(buy_fill["price"])
                    # entry_bar is a BAR INDEX (live bar index t), not the
                    # fill's ms timestamp: held_bars = t - entry_bar must
                    # count bars, or the time stops never fire.
                    self.entry_bar = t
                else:
                    self.entry_price = self.closes[-1] if self.closes else None
                    self.entry_bar = t
                self.g_peak = None
            else:
                self.fsm = "FLAT"
                self.pending_tier = None
        elif self.fsm == "PENDING_SELL":
            if held is None:
                tier = self.closing_tier
                was_stop = self.closing_was_stop
                self.fsm = "FLAT"
                self.closing_tier = None
                self.closing_was_stop = False
                if tier == "probe":
                    self.completed_round_trips += 1
                    self.last_t2_exit_bar = t
                elif tier == "core":
                    # A completed core round-trip counts toward the trade
                    # quota too: without this the reserve exit liquidates a
                    # winning core position to run redundant probes after
                    # the guardrail is already met.
                    self.completed_round_trips += 1
                    self.last_t1_exit_bar = t
                    self.last_t1_exit_was_stop = was_stop
                    if was_stop:
                        self.t1_stop_streak += 1
                    else:
                        self.t1_stop_streak = 0
                self.entry_price = None
                self.entry_bar = None
                self.g_peak = None
            else:
                self.fsm = "LONG_CORE" if self.closing_tier == "core" else "LONG_PROBE"
                self.closing_tier = None
                self.closing_was_stop = False
        elif self.fsm in ("LONG_CORE", "LONG_PROBE"):
            if held is None:
                # Position vanished (harness flatten at the end of the window).
                self.fsm = "FLAT"
                self.entry_price = None
                self.entry_bar = None
                self.g_peak = None
        elif self.fsm == "FLAT":
            if held is not None:
                # Defensive sync: a position exists but the FSM is flat.
                self.fsm = "LONG_CORE" if state.value(self.symbol, held.qty) >= state.equity // 2 else "LONG_PROBE"
                self.entry_price = self.closes[-1] if self.closes else None
                self.entry_bar = t
                self.g_peak = None
        # Update indicators with this batch's bar.
        self._push_bar(float(bar["o"]), float(bar["c"]))
        c = self.closes[-1]
        if self.fsm in ("PENDING_BUY", "PENDING_SELL"):
            return []
        if self.fsm == "FLAT":
            return self._decide_flat(state, t, c)
        if self.fsm == "LONG_CORE":
            return self._decide_core(state, t, c)
        if self.fsm == "LONG_PROBE":
            return self._decide_probe(state, t, c)
        return []


BOT = Bot()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


def on_hello(state):
    BOT.on_hello(state)


if __name__ == "__main__":
    makefun_bars.run(on_batch, on_hello=on_hello)
