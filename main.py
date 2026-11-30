"""BTC 24h scalp race bot: Two-Tier Barbell.

Tier 1 (core) spends 98% of cash on a genuine multi-bar momentum breakout:
a new 25-bar closing high, a rising trend, enough volatility to be real but
not so much the move is exhausted, and a directional-efficiency filter that
keeps chop out. Tier 2 (probes) is a small fixed $101 trade whose only job
is to guarantee the round-trip quota; it is paced so the quota is complete
by bar 236 and then switches off forever. Core round-trips count toward the
same quota, so once the quota is met the bot is a pure Tier 1 momentum
trader for the rest of a 24-hour window.

Follows the design spec exactly. Stdlib only, deterministic, no clock,
no network, no file access.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

# ------------------------------------------------------------------ constants

SYM = "CBBTC"

QUOTE = 1000000          # quote units per USDC
BPS = 10000

QUOTA = 3                # probe round-trips to complete
PROBE_NOTIONAL = 101 * QUOTE
MIN_NOTIONAL = 100 * QUOTE

HORIZON = 236            # pacing horizon; last fillable bar 238

BUY_SLIP = 100           # max buy slippage, bps
SELL_SLIP = 300          # max sell slippage, bps

T1_MIN_BAR = 25
T1_COOLDOWN = 10
T1_STOP_COOLDOWN = 25
T1_LATE_LO = 225
T1_LATE_HI = 239

T1_STOP = -30
T1_TP = 240
TRAIL1 = 45
TRAIL2 = 120
TRAIL_BACK = 30
T1_TIME_BARS = 45
T1_TIME_GAIN = 15

T2_MIN_BAR = 5
T2_TP = 20
T2_STOP = -15

EMA10_A = 2.0 / 11.0
EMA30_A = 2.0 / 31.0

NEG = -10 ** 9           # "very negative" init for last-exit bars

# ------------------------------------------------------------------ state

fsm = "FLAT"             # FLAT | PENDING_BUY | LONG_CORE | LONG_PROBE | PENDING_SELL
pend_tier = None         # "core" | "probe" while PENDING_BUY
close_tier = None        # "core" | "probe" while PENDING_SELL
close_stop = False       # whether the pending sell is a Tier 1 stop

entry_px = None          # fill price of the current position
entry_bar = None         # bar index the current position was confirmed
peak = 0.0               # peak gain since entry, bps

done_rt = 0              # completed round-trips
last_t1 = NEG            # bar of the last Tier 1 exit
last_t1_stop = False     # whether that exit was a stop
last_t2 = NEG            # bar of the last Tier 2 exit
streak = 0               # consecutive Tier 1 stops

t_live = -1              # live bar counter (real bars only)
opens = []               # open per real bar
closes = []              # close per real bar
rets = []                # 1-bar return in bps ending at each bar; first 0.0
ema10 = []               # EMA10 value per bar
ema30 = []               # EMA30 value per bar

qty_scale = None         # base-asset scale from hello (for qty conversion)
warmup_bars = None       # warmup length from hello

# ------------------------------------------------------------------ accessors

def _get(obj, *names, default=None):
    """Read an attribute (or dict key) by any of the given names."""
    if obj is None:
        return default
    for n in names:
        if isinstance(obj, dict):
            if n in obj:
                return obj[n]
        elif hasattr(obj, n):
            return getattr(obj, n)
    return default


def _as_float(x):
    if x is None:
        return None
    if isinstance(x, str):
        return float(x)
    return float(x)


def _to_quote(x):
    """Normalize a cash/equity value to integer quote units."""
    if x is None:
        return 0
    if isinstance(x, str):
        x = float(x) if "." in x else int(x)
    if isinstance(x, float):
        return int(round(x * QUOTE))
    return int(x)


def _bar_for(batch):
    bars = _get(batch, "bars")
    if bars is None:
        return None
    if isinstance(bars, dict):
        return bars.get(SYM)
    for b in bars:
        if _get(b, "symbol") == SYM:
            return b
    return None


def _bar_open(bar):
    return _as_float(_get(bar, "open", "o"))


def _bar_close(bar):
    return _as_float(_get(bar, "close", "c"))


def _position_for(account):
    if account is None:
        return None
    poss = _get(account, "positions")
    if poss is None:
        return None
    if isinstance(poss, dict):
        v = poss.get(SYM)
        if v is None:
            return None
        if isinstance(v, (int, float, str)):
            return {"qty": v}
        return v
    for p in poss:
        if isinstance(p, (int, float)):
            continue
        if _get(p, "symbol") == SYM:
            return p
    return None


def _held_qty(account):
    pos = _position_for(account)
    if pos is None:
        return 0
    q = _get(pos, "qty")
    if q is None:
        return 0
    if isinstance(q, str):
        return int(float(q)) if "." in q else int(q)
    if isinstance(q, float):
        if qty_scale is not None:
            return int(round(q * (10.0 ** qty_scale)))
        return int(q)
    return int(q)


def _cash(account):
    if account is None:
        return 0
    return _to_quote(_get(account, "cash", "cash_quote_units"))


def _equity(account):
    if account is None:
        return 0
    return _to_quote(_get(account, "equity", "equity_quote_units"))


def _position_value(account, close):
    """Position value in quote units (defensive-sync helper)."""
    pos = _position_for(account)
    if pos is None:
        return 0
    v = _get(pos, "value_quote_units", "value")
    if v is not None:
        return _to_quote(v)
    cost = _get(pos, "cost_quote_units")
    if cost is not None:
        return int(_as_float(cost))
    q = _get(pos, "qty")
    if q is None or close is None:
        return 0
    qf = _as_float(q)
    if isinstance(q, int) and qty_scale is not None:
        units = qf / (10.0 ** qty_scale)
    else:
        units = qf
    return int(units * close * QUOTE)

# ------------------------------------------------------------------ indicators

def _ret(k):
    """Return over the last k bars in bps; None when closes count <= k."""
    if len(closes) <= k:
        return None
    prev = closes[-1 - k]
    if prev == 0:
        return None
    return (closes[-1] - prev) / prev * BPS


def _highest25():
    """Highest close of the 25 bars before this one; None if < 26 closes."""
    if len(closes) < 26:
        return None
    return max(closes[-26:-1])


def _atr20():
    """Mean absolute 1-bar return over the last 20 bars, bps; None if < 20."""
    if len(rets) < 20:
        return None
    return sum(abs(r) for r in rets[-20:]) / 20.0


def _active20():
    """Non-flat bars (close != open) among the last 20; None if < 20 closes."""
    if len(closes) < 20:
        return None
    n = 0
    for o, c in zip(opens[-20:], closes[-20:]):
        if c != o:
            n += 1
    return n


def _ema30_ago(k):
    """EMA30 value k bars ago; None when history too short."""
    if len(ema30) <= k:
        return None
    return ema30[-1 - k]


def _gain(entry, close):
    """Gain in bps from an entry price to a close; None without entry."""
    if entry is None or entry <= 0:
        return None
    return (close - entry) / entry * BPS

# ------------------------------------------------------------------ strategy helpers

def _remaining():
    return QUOTA - done_rt


def _in_reserve(t):
    rem = _remaining()
    return rem > 0 and t >= HORIZON - 3 * rem


def _t1_entry_ok(t):
    """Tier 1 entry check; every step must pass, in this order."""
    # 1. minimum bar index
    if t < T1_MIN_BAR:
        return False
    # 2. late-race cutoff (final 15 bars of a 240-bar race)
    if T1_LATE_LO <= t <= T1_LATE_HI:
        return False
    # 3. cooldown since the last Tier 1 exit
    cool = T1_STOP_COOLDOWN if last_t1_stop else T1_COOLDOWN
    if t - last_t1 < cool:
        return False
    # 4. reserve-cliff buffer: no fresh 98% position near the reserve edge
    rem = _remaining()
    if rem > 0 and t >= HORIZON - 3 * rem - 15:
        return False
    # 5. 20-bar / 40-bar returns and ATR20 must exist
    r20 = _ret(20)
    r40 = _ret(40)
    atr = _atr20()
    if r20 is None or atr is None:
        return False
    # 6. momentum hurdle
    chop = streak >= 2
    if chop:
        if r20 < 50:
            return False
    else:
        if not (r20 >= 25 or (t >= 40 and r40 is not None and r40 >= 35)):
            return False
    # 7. volatility-scaled exhaustion caps
    if r20 > max(80.0, 10.0 * atr):
        return False
    if r40 is not None and r40 > max(50.0, 8.0 * atr):
        return False
    # 8. new 25-bar closing high
    hi25 = _highest25()
    if hi25 is None:
        return False
    if closes[-1] < hi25:
        return False
    # 9. 5-bar return >= 5; last 1-bar return in (0, 25]
    r5 = _ret(5)
    if r5 is None or r5 < 5:
        return False
    if not rets:
        return False
    r1 = rets[-1]
    if not (0 < r1 <= 25):
        return False
    # 10. trend + volatility + activity filters
    e30 = ema30[-1] if ema30 else None
    e30_5 = _ema30_ago(5)
    act = _active20()
    if e30 is None or e30_5 is None or act is None:
        return False
    if not (closes[-1] > e30 and e30 > e30_5 and atr >= 3.5 and act >= 11):
        return False
    # 11. directional efficiency
    if atr > 0:
        if r20 / (20.0 * atr) < 0.30:
            return False
    # 12. all pass
    return True

# ------------------------------------------------------------------ order builders

def _buy_order(notional_units):
    return {
        "side": "buy",
        "symbol": SYM,
        "notional_quote_units": int(notional_units),
        "max_slippage_bps": BUY_SLIP,
    }


def _sell_all(account):
    q = _held_qty(account)
    if q > 0:
        return [{
            "side": "sell",
            "symbol": SYM,
            "qty": int(q),
            "max_slippage_bps": SELL_SLIP,
        }]
    return []

# ------------------------------------------------------------------ decisions

def _flat_decision(t, account):
    global fsm, pend_tier
    cash = _cash(account)
    # Tier 1 first.
    if _t1_entry_ok(t):
        frac = 0.50 if streak >= 2 else 0.98
        notional = int(frac * cash)
        if notional >= MIN_NOTIONAL and notional <= cash:
            fsm = "PENDING_BUY"
            pend_tier = "core"
            return [_buy_order(notional)]
        return []
    # Tier 2 probes (only if Tier 1 did not trigger).
    rem = _remaining()
    if rem <= 0 or t < T2_MIN_BAR:
        return []
    bars_left = max(1, HORIZON - t)
    slack = bars_left - 3 * rem
    since_t2 = t - last_t2
    r1 = rets[-1] if rets else None
    r5 = _ret(5)
    enter = False
    if slack > 20:
        e10 = ema10[-1] if ema10 else None
        if (since_t2 >= 3 and r1 is not None and r1 > 0
                and r5 is not None and r5 >= 3
                and e10 is not None and closes[-1] >= e10):
            enter = True
    elif slack > 0:
        if since_t2 >= 1 and r1 is not None and r1 >= 0:
            enter = True
    else:
        enter = True
    if not enter:
        return []
    probe = min(PROBE_NOTIONAL, int(0.98 * cash))
    if probe < MIN_NOTIONAL or probe > cash:
        return []
    fsm = "PENDING_BUY"
    pend_tier = "probe"
    return [_buy_order(probe)]


def _core_decision(t, account):
    global fsm, close_tier, close_stop, peak
    close = closes[-1]
    gain = _gain(entry_px, close)
    if gain is None:
        return []
    if gain > peak:
        peak = gain
    held = t - entry_bar if entry_bar is not None else 0
    e30 = ema30[-1] if ema30 else None
    is_stop = False
    reason = None
    if gain <= T1_STOP:
        reason = "stop"
        is_stop = True
    elif gain >= T1_TP:
        reason = "tp"
    elif peak >= TRAIL2 and gain <= peak - TRAIL_BACK:
        reason = "trail2"
    elif peak >= TRAIL1 and gain <= peak - TRAIL_BACK:
        reason = "trail1"
    elif (held >= T1_TIME_BARS and gain < T1_TIME_GAIN
            and e30 is not None and close < e30):
        reason = "time"
    elif _in_reserve(t):
        reason = "reserve"
    if reason is None:
        return []
    orders = _sell_all(account)
    if not orders:
        return []
    fsm = "PENDING_SELL"
    close_tier = "core"
    close_stop = is_stop
    return orders


def _probe_decision(t, account):
    global fsm, close_tier, close_stop, peak
    # Tier 1 preemption first: a core entry frees the probe slot.
    if _t1_entry_ok(t):
        orders = _sell_all(account)
        if not orders:
            return []
        fsm = "PENDING_SELL"
        close_tier = "probe"
        close_stop = False
        return orders
    close = closes[-1]
    gain = _gain(entry_px, close)
    if gain is None:
        return []
    if gain > peak:
        peak = gain
    held = t - entry_bar if entry_bar is not None else 0
    rem = _remaining()
    bars_left = max(1, HORIZON - t)
    slack = bars_left - 3 * rem
    limit = 1 if slack <= 10 else 3
    reason = None
    if gain >= T2_TP:
        reason = "tp"
    elif gain <= T2_STOP:
        reason = "stop"
    elif held >= limit:
        reason = "time"
    if reason is None:
        return []
    orders = _sell_all(account)
    if not orders:
        return []
    fsm = "PENDING_SELL"
    close_tier = "probe"
    close_stop = False
    return orders

# ------------------------------------------------------------------ batch / hello

def on_batch(state, batch=None):
    global fsm, pend_tier, close_tier, close_stop
    global entry_px, entry_bar, peak
    global done_rt, last_t1, last_t1_stop, last_t2, streak
    global t_live
    if batch is None:
        batch = state
    # Warmup bars carry no decisions and do not count as real bars.
    warming = _get(batch, "warming_up")
    if warming is None:
        bt = _get(batch, "t")
        if bt is not None and warmup_bars is not None:
            warming = bt < warmup_bars
        else:
            warming = False
    if warming:
        return []
    # Find this batch's bar for the symbol.
    bar = _bar_for(batch)
    if bar is None:
        return []
    # A real bar: advance the live-bar counter.
    t_live += 1
    t = t_live
    # Sync the FSM with this batch's fills and the harness account.
    account = _get(batch, "account")
    fills = _get(batch, "fills") or []
    buy_fill = None
    for f in fills:
        if (_get(f, "symbol") == SYM and _get(f, "side") == "buy"
                and _get(f, "status") == "filled"):
            buy_fill = f
            break
    held = _held_qty(account) > 0
    if fsm == "PENDING_BUY":
        if held:
            fsm = "LONG_CORE" if pend_tier == "core" else "LONG_PROBE"
            price = _get(buy_fill, "price") if buy_fill is not None else None
            if price is None:
                price = closes[-1] if closes else None
            entry_px = _as_float(price)
            entry_bar = t
            peak = 0.0
            pend_tier = None
        else:
            fsm = "FLAT"
            pend_tier = None
    elif fsm == "PENDING_SELL":
        if not held:
            fsm = "FLAT"
            if close_tier == "probe":
                done_rt += 1
                last_t2 = t
            elif close_tier == "core":
                done_rt += 1
                last_t1 = t
                last_t1_stop = close_stop
                if close_stop:
                    streak += 1
                else:
                    streak = 0
            close_tier = None
            close_stop = False
            entry_px = None
            entry_bar = None
            peak = 0.0
        else:
            fsm = "LONG_CORE" if close_tier == "core" else "LONG_PROBE"
            close_tier = None
            close_stop = False
    elif fsm in ("LONG_CORE", "LONG_PROBE"):
        if not held:
            # Harness flattened at the end of the window.
            fsm = "FLAT"
            entry_px = None
            entry_bar = None
            peak = 0.0
    elif fsm == "FLAT":
        if held:
            # Defensive sync: a position appeared without a pending buy.
            close = _bar_close(bar)
            val = _position_value(account, close)
            eq = _equity(account)
            fsm = "LONG_CORE" if val >= eq / 2.0 else "LONG_PROBE"
            entry_px = _as_float(closes[-1]) if closes else None
            entry_bar = t
            peak = 0.0
    # Update indicators with this batch's bar.
    o = _bar_open(bar)
    c = _bar_close(bar)
    opens.append(o)
    closes.append(c)
    if len(closes) >= 2:
        prev = closes[-2]
        r = (c - prev) / prev * BPS if prev != 0 else 0.0
    else:
        r = 0.0
    rets.append(r)
    if not ema10:
        ema10.append(c)
        ema30.append(c)
    else:
        ema10.append(c * EMA10_A + ema10[-1] * (1.0 - EMA10_A))
        ema30.append(c * EMA30_A + ema30[-1] * (1.0 - EMA30_A))
    # Waiting for a fill to confirm: no orders.
    if fsm in ("PENDING_BUY", "PENDING_SELL"):
        return []
    # Dispatch by FSM state.
    if fsm == "FLAT":
        return _flat_decision(t, account)
    if fsm == "LONG_CORE":
        return _core_decision(t, account)
    if fsm == "LONG_PROBE":
        return _probe_decision(t, account)
    return []


def on_hello(*args):
    global SYM, qty_scale, warmup_bars
    hello = None
    for a in args:
        if a is None:
            continue
        if _get(a, "symbols"):
            hello = a
            break
    if hello is None:
        return
    syms = _get(hello, "symbols")
    if not syms:
        return
    if isinstance(syms, dict):
        # Keyed by symbol, e.g. {"CBBTC": {"qty_scale": ...}}.
        name = next(iter(syms))
        info = syms[name]
        SYM = name
        qs = _get(info, "qty_scale")
        if qs is not None:
            qty_scale = int(qs)
    else:
        first = syms[0]
        s = _get(first, "symbol")
        if s:
            SYM = s
        qs = _get(first, "qty_scale")
        if qs is not None:
            qty_scale = int(qs)
    wb = _get(hello, "warmup_bars")
    if wb is not None:
        warmup_bars = int(wb)


if __name__ == "__main__":
    makefun_bars.run(on_batch, on_hello=on_hello)
