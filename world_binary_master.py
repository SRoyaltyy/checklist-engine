"""Kimi batch-1 candle facet binders for the canonical binary master.

Strict YES/NO definitions only. Families without an explicit binder here fall
through to world_binary_price.bind_price_question, which raises
NotImplementedError; the emitter counts those, never silently skips them.

Bar model: native multi-day candles are fixed groups of `candle_days`
consecutive shared-calendar slots (slot // candle_days). Every native slot in
the required span must be present with a canonical availability date; the
aggregation is O=first open, H=max high, L=min low, C=last close. This module
derives definitions and evaluates predicates over supplied bars only; it does
not compute features from raw data, join sources, or authorize mining.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, getcontext
from numbers import Integral, Real
import math
import numpy as np

from world_binary_questions import BinaryAnswer, evaluate_binary
from world_question_grid import canonical_number, identity
from world_binary_price import bind_price_question as _bind_gpt_price
from world_binary_price import evaluate_price as _eval_gpt_price

# Exact decimal mirror 1/v for ratio-band buckets (README: lower side = 1/hi).
getcontext().prec = 28
MIRROR_PRECISION = 28

BAR_DEFINITION = 'FIXED_SHARED_SESSION_CALENDAR_V1'
PRICE_BASIS = 'PIT_SPLIT_ADJUSTED_OHLC'
CONTRACT = 'FLOAT64_NO_EPSILON_V1'
KNOWN = 'known_ratio_infinite_on_zero_denominator_v1'


@dataclass(frozen=True)
class NativeBar:
    end: date
    available_from: date | None
    open: float | None
    high: float | None
    low: float | None
    close: float | None
    volume: float | None = None      # shares traded; None = not supplied
    dollar: float | None = None      # sum(close*volume) over the candle's sessions (tf aggregates)


def _strict_positive(values, name):
    # GPT integration fix (PR #179, ported): an unavailable daily price
    # (None/NaN/inf/non-positive) makes the window NOT_EVALUABLE; it must not
    # be hidden by native aggregation or crash the evaluator.
    if any(v is not None and (isinstance(v, bool) or not isinstance(v, Real)) for v in values):
        raise TypeError(name + ' must be numeric scalars')
    if any(v is None for v in values):
        return None
    arr = np.asarray(values, dtype=np.float64)
    if not np.isfinite(arr).all() or not (arr > 0).all():
        return None
    return arr


def _tf_window(bars, setup_date, expected_slot, lookback, candle_days):
    """Aggregate `lookback` native candles of `candle_days` sessions each.

    bars: {shared_calendar_slot: NativeBar}. All lookback*candle_days slots
    must be present and point-in-time knowable at setup_date.
    """
    if type(setup_date) is not date or type(expected_slot) is not int or expected_slot < 0:
        raise ValueError('canonical setup date and shared-calendar slot required')
    if type(lookback) is not int or lookback < 1 or type(candle_days) is not int or candle_days < 1:
        raise ValueError('positive integer lookback and candle_days required')
    # GPT integration fix (PR #179, ported): expected_slot is the last DAILY
    # shared-calendar slot visible at D; a partially observed bucket must not
    # shift the fixed slot//k groups. Align down to the last completed group.
    last = ((expected_slot + 1) // candle_days) * candle_days - 1
    span = lookback * candle_days
    first = last - span + 1
    if first < 0:
        return None
    selected = []
    for slot in range(first, last + 1):
        bar = bars.get(slot)
        if bar is None:
            return None
        if type(bar.end) is not date or (bar.available_from is not None and type(bar.available_from) is not date):
            raise ValueError('native end/availability must be canonical dates')
        if bar.available_from is None or bar.end >= setup_date or bar.available_from > setup_date:
            return None
        if bar.available_from <= bar.end:
            raise ValueError('native candle cannot be available before the next session')
        if selected and bar.end <= selected[-1].end:
            raise ValueError('native candle ends must increase strictly with shared slot')
        selected.append(bar)
    # GPT integration fix (PR #179, ported): reject daily bars whose OHLC is
    # internally inconsistent; they cannot become a known native ratio.
    inputs = [_strict_positive([getattr(bar, field) for bar in selected], 'daily ' + field)
              for field in ('open', 'high', 'low', 'close')]
    if any(values is None for values in inputs):
        return None
    opened_v, high_v, low_v, close_v = inputs
    if ((high_v < np.maximum(opened_v, close_v)) | (low_v > np.minimum(opened_v, close_v))
            | (high_v < low_v)).any():
        return None
    candles = []
    for i in range(lookback):
        group = selected[i * candle_days:(i + 1) * candle_days]
        vols = [b.volume for b in group]
        known_volume = _nonnegative(vols, 'daily volume') is not None
        volume = float(sum(vols)) if known_volume else None
        dollar = float(sum(b.close * b.volume for b in group)) if known_volume else None
        candles.append(NativeBar(end=group[-1].end, available_from=group[-1].available_from,
                                 open=group[0].open, high=max(b.high for b in group),
                                 low=min(b.low for b in group), close=group[-1].close,
                                 volume=volume, dollar=dollar))
    return candles


def _nonnegative(values, name):
    """Volume/dollar path: None or a bad value means NOT_EVALUABLE, never a crash."""
    if any(v is None for v in values):
        return None
    if any(isinstance(v, bool) or not isinstance(v, Real) for v in values):
        raise TypeError(name + ' must be numeric scalars')
    arr = np.asarray(values, dtype=np.float64)
    if not np.isfinite(arr).all() or (arr < 0).any():
        return None
    return arr


def _ma_series(feature, close):
    """Registered native TA-Lib SMA/EMA over the supplied source history.

    Match world_timeframes.parameter_variants, including initialization and
    float64 operation order. Entry k corresponds to candle index p-1+k.
    The facet window is selected only after calculating the native series.
    """
    import talib
    period = int(feature['ma_period'])
    if len(close) < period:
        return None
    kind = feature['ma_kind']
    if kind not in ('SMA', 'EMA'):
        raise NotImplementedError('unregistered moving average: ' + kind)
    return getattr(talib, kind)(np.asarray(close, dtype=np.float64), timeperiod=period)[period - 1:]


def _native_indicator_history(bars, setup_date, expected_slot, candle_days):
    """Complete native groups from supplied history, aligned to shared slots.

    As in frozen world_timeframes.completed_candles, omit partial IPO/halt
    groups. A present but unavailable/invalid history bar cannot become known
    indicator state. Nothing after the requested completed group is read.
    """
    last = ((expected_slot + 1) // candle_days) * candle_days - 1
    groups = sorted({int(slot) // candle_days for slot in bars
                     if isinstance(slot, Integral) and not isinstance(slot, (bool, np.bool_))
                     and 0 <= slot <= last})
    complete = [g for g in groups if all(slot in bars for slot in
                range(g * candle_days, (g + 1) * candle_days))]
    # Validate/aggregate contiguous runs in bulk, preserving the existing raw
    # bar checks without a separate NumPy allocation for every daily candle.
    runs = []
    for group in complete:
        if runs and group == runs[-1][1] + 1:
            runs[-1][1] = group
        else:
            runs.append([group, group])
    history = []
    for first, end in runs:
        candles = _tf_window(bars, setup_date, (end + 1) * candle_days - 1,
                             end - first + 1, candle_days)
        if candles is None:
            return None
        if history and candles[0].end <= history[-1].end:
            raise ValueError('native history ends must increase with shared slot')
        history.extend(candles)
    return history or None


def _native_atr_series(high, low, close):
    """Unchanged registered ATR14 values over the supplied native prefix."""
    import talib
    return talib.ATR(np.asarray(high, dtype=np.float64),
                     np.asarray(low, dtype=np.float64),
                     np.asarray(close, dtype=np.float64), timeperiod=14)


def _native_rsi_series(close, period):
    """Registered RSI values plus the definition's exact 0/0 known mask.

    Never rewrite the native field values. The nonnegative Wilder states are
    tracked only to distinguish a genuine zero RSI from an undefined flat
    state; no epsilon or handwritten RSI value is used.
    """
    import talib
    close = np.asarray(close, dtype=np.float64)
    values = talib.RSI(close, timeperiod=period)
    known = ~np.isnan(values)
    if len(close) <= period:
        return values, known
    gain = loss = 0.0
    for i in range(1, period + 1):
        change = float(close[i] - close[i - 1])
        if change < 0:
            loss -= change
        else:
            gain += change
    gain /= period
    loss /= period
    known[period] &= gain != 0 or loss != 0
    for i in range(period + 1, len(close)):
        gain *= period - 1
        loss *= period - 1
        change = float(close[i] - close[i - 1])
        if change < 0:
            loss -= change
        else:
            gain += change
        gain /= period
        loss /= period
        known[i] &= gain != 0 or loss != 0
    return values, known


def _native_williams_r_series(high, low, close, period):
    """Native values with zero-range missingness scoped to each output bar."""
    import talib
    if len(close) < period:
        return None
    t0 = period - 1
    range_known = np.ones(len(close) - t0, dtype=bool)
    for t in range(t0, len(close)):
        hh = float(high[t - period + 1:t + 1].max())
        ll = float(low[t - period + 1:t + 1].min())
        range_known[t - t0] = hh != ll
    values = talib.WILLR(np.asarray(high, dtype=np.float64),
                         np.asarray(low, dtype=np.float64),
                         np.asarray(close, dtype=np.float64), timeperiod=period)[t0:]
    return values, range_known & ~np.isnan(values)


def _osc_series(feature, close, high, low):
    """Oscillator series per the L3 derivative (documented seeding per kind)
    and its comparison line, as equal-length float arrays covering the LAST
    len(series) fetched bars. The line is the definitional constant
    (midline for RSI/Stoch/WillR/ROC) or the MACD signal series.
    Returns values, comparison line, and a separate per-bar known mask.
    Undefined RSI 0/0 is masked without editing native numeric values.
    """
    kind = feature['osc_kind']
    known = None
    if kind == 'RSI':
        period = int(feature['osc_period'])
        series, known = _native_rsi_series(close, period)
        line = np.full(series.shape, float(feature['cross_line']))
    elif kind == 'STOCH':
        import talib
        period = int(feature['osc_period'])
        slow = int(feature['osc_slow'])
        if len(close) < period:
            return None
        # Registered STOCH14_3_3_k / I028_default_k includes the native
        # slow-D warmup even though this facet reads K against a constant.
        series, _ = talib.STOCH(np.asarray(high, dtype=np.float64),
                               np.asarray(low, dtype=np.float64),
                               np.asarray(close, dtype=np.float64),
                               fastk_period=period, slowk_period=slow,
                               slowk_matype=0, slowd_period=3, slowd_matype=0)
        known = ~np.isnan(series)
        for t in range(period - 1, len(close)):
            hh = float(high[t - period + 1:t + 1].max())
            ll = float(low[t - period + 1:t + 1].min())
            if hh == ll:
                # Preserve undefined raw %K as a separate mask across each
                # slow-K value that consumes it; do not edit native zeros.
                known[t:min(t + slow, len(close))] = False
        line = np.full(series.shape, float(feature['cross_line']))
    elif kind == 'WILLR':
        native = _native_williams_r_series(high, low, close, int(feature['osc_period']))
        if native is None:
            return None
        series, known = native
        line = np.full(series.shape, float(feature['cross_line']))
    elif kind == 'ROC':
        period = int(feature['osc_period'])
        if len(close) <= period:
            return None
        base = close[:-period]
        if (base <= 0).any():
            return None
        series = (close[period:] / base - 1.0) * 100.0
        line = np.full(series.shape, float(feature['cross_line']))
    elif kind == 'MACD':
        import talib
        series, line, _ = talib.MACD(np.asarray(close, dtype=np.float64),
                                    fastperiod=int(feature['osc_fast']),
                                    slowperiod=int(feature['osc_slow']),
                                    signalperiod=int(feature['osc_signal']))
    else:
        raise NotImplementedError('unregistered oscillator kind: ' + kind)
    if known is None:
        known = ~np.isnan(series)
    known = known & ~np.isnan(line)
    return series, line, known


def _path_series(feature, candles, high, low, close):
    """Per-bar oscillator/money-path series for the OLS slope t-stat facet
    (path_dir). Same seeding and known-mask policy as _osc_series, but the
    MACD branch reads the HISTOGRAM (the question's "MACD path"), and the
    volume-branch kinds (AD/OBV/MFI) read the registered share volume.
    Returns the series and its per-bar known mask; series length may be
    shorter than len(close) (ROC/WILLR slices), as in _osc_series.
    """
    kind = feature['path_kind']
    known = None
    if kind == 'MACD_HIST':
        import talib
        _macd, _signal, series = talib.MACD(
            np.asarray(close, dtype=np.float64),
            fastperiod=int(feature['osc_fast']),
            slowperiod=int(feature['osc_slow']),
            signalperiod=int(feature['osc_signal']))
    elif kind == 'RSI':
        series, known = _native_rsi_series(close, int(feature['osc_period']))
    elif kind == 'STOCH':
        import talib
        period = int(feature['osc_period'])
        slow = int(feature['osc_slow'])
        if len(close) < period:
            return None
        # Registered STOCH14_3_3_k seeding, mirrored from _osc_series.
        series, _ = talib.STOCH(np.asarray(high, dtype=np.float64),
                                np.asarray(low, dtype=np.float64),
                                np.asarray(close, dtype=np.float64),
                                fastk_period=period, slowk_period=slow,
                                slowk_matype=0, slowd_period=3, slowd_matype=0)
        known = ~np.isnan(series)
        for t in range(period - 1, len(close)):
            hh = float(high[t - period + 1:t + 1].max())
            ll = float(low[t - period + 1:t + 1].min())
            if hh == ll:
                # Preserve undefined raw %K as a separate mask across each
                # slow-K value that consumes it; do not edit native zeros.
                known[t:min(t + slow, len(close))] = False
    elif kind == 'WILLR':
        native = _native_williams_r_series(high, low, close, int(feature['osc_period']))
        if native is None:
            return None
        series, known = native
    elif kind == 'ROC':
        period = int(feature['osc_period'])
        if len(close) <= period:
            return None
        base = close[:-period]
        if (base <= 0).any():
            return None
        series = (close[period:] / base - 1.0) * 100.0
    elif kind in ('AD', 'OBV', 'MFI'):
        import talib
        vol = _nonnegative([b.volume for b in candles], 'native volume')
        if vol is None:
            return None
        h = np.asarray(high, dtype=np.float64)
        l = np.asarray(low, dtype=np.float64)
        c = np.asarray(close, dtype=np.float64)
        v = np.asarray(vol, dtype=np.float64)
        if kind == 'AD':
            series = talib.AD(h, l, c, v)
        elif kind == 'OBV':
            series = talib.OBV(c, v)
        else:
            series = talib.MFI(h, l, c, v, timeperiod=int(feature['osc_period']))
    else:
        raise NotImplementedError('unregistered path kind: ' + kind)
    if known is None:
        known = ~np.isnan(series)
    return series, known


def _generic_series(feature, candles, high, low, close):
    """Per-bar L3 series for the approved cross-L3 template facets (ruling
    parts 6-8, James/Cyrus 2026-11-01). One resolver so speed / vs_own_past /
    later route-stage-shock blocks read the same registered series.

    series_kind (l3_map, per L3):
      CLOSE      closes
      DAILY_RET  per-bar close-to-close return (length len(close)-1)
      MA         registered _ma_series (ma_kind/ma_period)
      ATR14      registered _native_atr_series
      DOLLAR     close * share volume
      ADX14      talib.ADX(14) registered values
      path kinds RSI/STOCH/WILLR/ROC/MACD_HIST/AD/OBV/MFI via _path_series
                 (path_kind + osc_* params; cumulative AD/OBV read through the
                 same registered values as path_dir)
    Returns (series, known mask); None when the registered inputs are
    unusable. Series length may be shorter than len(close) (DAILY_RET,
    MA, ROC, WILLR); the last-N-values window discipline of path_dir
    applies: the window is the LAST lookback KNOWN series values.
    """
    kind = feature['series_kind']
    if kind == 'CLOSE':
        return close, np.ones(len(close), dtype=bool)
    if kind == 'DAILY_RET':
        base = close[:-1]
        if (base <= 0).any():
            return None
        return close[1:] / base - 1.0, np.ones(len(close) - 1, dtype=bool)
    if kind == 'MA':
        ma = _ma_series(feature, close)
        if ma is None:
            return None
        return ma, np.ones(len(ma), dtype=bool)
    if kind == 'ATR14':
        series = _native_atr_series(high, low, close)
        return series, ~np.isnan(series)
    if kind == 'DOLLAR':
        vols = _nonnegative([b.volume for b in candles], 'native volume')
        if vols is None:
            return None
        return close * vols, np.ones(len(close), dtype=bool)
    if kind == 'ADX14':
        import talib
        series = talib.ADX(np.asarray(high, dtype=np.float64),
                           np.asarray(low, dtype=np.float64),
                           np.asarray(close, dtype=np.float64),
                           timeperiod=14)
        return series, ~np.isnan(series)
    feature = dict(feature, path_kind=kind)
    return _path_series(feature, candles, high, low, close)


def _split_segments(close):
    """Split a window at its FIRST lowest close (argmin; on a plateau the
    earliest lowest bar). The pivot bar belongs to BOTH legs: the decline
    into it and the rally out of it. Returns (decline_slice, rally_slice)."""
    k = int(np.argmin(close))
    return slice(0, k + 1), slice(k, len(close))


def _rsi_at(close, period, idx):
    """Registered native RSI at idx; the exact undefined state stays unknown."""
    if idx < period:
        return None
    values, known = _native_rsi_series(close[:idx + 1], period)
    return float(values[idx]) if known[idx] else None


def _legs_3atr(close_w, atr_w, leg_atr, leg_min_bars, base_min_bars,
               retest_tol, break_atr, shock_max_bars):
    """Ruling part 1 (approved 2026-11-01): close-based zigzag leg partition
    on the WINDOW closes with per-bar ATR14 (Wilder, seeded on the full
    fetched prefix). A leg closes at the running-extreme bar when a close
    reverses from that extreme by >= leg_atr x ATR14 at the reversal bar;
    the new leg starts at the extreme bar in the reversal direction. The
    first reversal fixes the initial drift as the first leg.

    Labels, priority order, first match wins:
      shock_up/shock_down - leg with <= shock_max_bars bars (registered
        dial extends the ruling's single bar; documented) whose net move
        is >= leg_atr x ATR14 at the extreme bar;
      base - net |move| < break_atr x ATR14 at the extreme bar AND bar
        count >= base_min_bars (the registered 1-ATR dial doubles as the
        base move cap; the registered base-min dial supersedes the
        ruling's 5-bar parenthetical);
      retest_high/retest_low - a leg that comes back to within
        +/- retest_tol x ATR14 of the prior opposite-direction leg's
        extreme without closing beyond it (up leg: no close below the
        reference low; down leg: no close above the reference high);
      break_up/break_down - a leg whose extreme close closes beyond the
        prior same-direction leg's extreme by > break_atr x ATR14
        (registered dial supersedes the ruling's 0.5-ATR parenthetical);
      up_run/down_run - any remaining leg.

    A completed leg shorter than leg_min_bars that is not a shock is
    merged into the FOLLOWING leg (single deterministic left-to-right
    pass; the reversal is treated as not matured). The leg in progress
    at D-1 is included as the last leg.

    Returns a list of leg dicts (keys: start, end, direction, n, size
    (ATRs at the extreme bar), extreme, label) or None when a window
    ATR is unknown/non-positive (never divide by a zero ATR).
    """
    m = len(close_w)
    if m < 2:
        return None
    atr_w = np.asarray(atr_w, dtype=np.float64)
    if not np.isfinite(atr_w).all() or (atr_w <= 0).any():
        return None
    thr = leg_atr * atr_w
    raw = []  # (start, end, direction) completed legs, in order
    start = 0
    hi = lo = 0
    direction = 0
    for i in range(1, m):
        if direction == 0:
            if close_w[i] - close_w[lo] >= thr[i]:
                if lo > start:
                    raw.append((start, lo, -1))
                direction = 1
                start = lo
                hi = i
            elif close_w[hi] - close_w[i] >= thr[i]:
                if hi > start:
                    raw.append((start, hi, 1))
                direction = -1
                start = hi
                lo = i
            else:
                if close_w[i] >= close_w[hi]:
                    hi = i
                if close_w[i] <= close_w[lo]:
                    lo = i
        elif direction == 1:
            if close_w[i] >= close_w[hi]:
                hi = i
            elif close_w[hi] - close_w[i] >= thr[i]:
                raw.append((start, hi, 1))
                direction = -1
                start = hi
                lo = i
        else:
            if close_w[i] <= close_w[lo]:
                lo = i
            elif close_w[i] - close_w[lo] >= thr[i]:
                raw.append((start, lo, -1))
                direction = 1
                start = lo
                hi = i
    raw.append((start, m - 1, direction if direction != 0 else 0))

    def _mk(start, end, direction):
        if direction >= 0:
            e = int(np.argmax(close_w[start:end + 1])) + start
        else:
            e = int(np.argmin(close_w[start:end + 1])) + start
        size = abs(float(close_w[e]) - float(close_w[start])) / float(atr_w[e])
        return dict(start=start, end=end, direction=direction, n=end - start + 1,
                    size=size, extreme=float(close_w[e]))

    legs = [_mk(s, e, d) for s, e, d in raw]

    def _label(leg, prev):
        d = leg['direction']
        seg = close_w[leg['start']:leg['end'] + 1]
        if leg['n'] <= shock_max_bars and leg['size'] >= leg_atr:
            return ('shock_up' if d >= 0 else 'shock_down')
        if (abs(float(close_w[leg['end']]) - float(close_w[leg['start']]))
                < break_atr * float(atr_w[leg['end']])
                and leg['n'] >= base_min_bars):
            return 'base'
        opp = [l for l in prev if l['direction'] == -d]
        if opp:
            ref = opp[-1]['extreme']
            tol = retest_tol * float(atr_w[leg['end']])
            if d >= 0:
                if float(seg.min()) >= ref and float(seg.min()) <= ref + tol:
                    return 'retest_high'
            else:
                if float(seg.max()) <= ref and float(seg.max()) >= ref - tol:
                    return 'retest_low'
        same = [l for l in prev if l['direction'] == d]
        if same:
            ref = same[-1]['extreme']
            if d >= 0 and float(seg.max()) > ref + break_atr * float(atr_w[leg['end']]):
                return 'break_up'
            if d < 0 and float(seg.min()) < ref - break_atr * float(atr_w[leg['end']]):
                return 'break_down'
        return 'up_run' if d >= 0 else 'down_run'

    labeled = []
    for leg in legs:
        leg['label'] = _label(leg, labeled)
        labeled.append(leg)
    # merge short non-shock completed legs into the following leg
    merged = []
    pending_start = None
    for idx, leg in enumerate(labeled):
        is_last = (idx == len(labeled) - 1)
        cur = leg
        if pending_start is not None:
            cur = _mk(pending_start, leg['end'], leg['direction'])
            cur['label'] = _label(cur, merged)
            pending_start = None
        if (not is_last and cur['n'] < leg_min_bars
                and not cur['label'].startswith('shock')):
            pending_start = cur['start']
        else:
            merged.append(cur)
    return merged


def _bollinger20_2(close):
    """Ruling part 3 constants: SMA20 +/- 2 x population-sigma20 of closes
    (TA-Lib STDDEV is the population std). Returns (mid, upper, lower,
    pctB) full-length arrays; known only from bar 19 (bandwidth exactly
    zero -> %B undefined -> masked unknown)."""
    import talib
    close = np.asarray(close, dtype=np.float64)
    mid = talib.SMA(close, timeperiod=20)
    sd2 = talib.STDDEV(close, timeperiod=20, nbdev=2)
    upper = mid + sd2
    lower = mid - sd2
    width = upper - lower
    pctb = (close - lower) / width
    known = ~np.isnan(mid) & (width > 0)
    return mid, upper, lower, pctb, known


def _adx_di14(high, low, close):
    """Ruling part 3 constants: ADX14 / +DI14 / -DI14 (Wilder, talib).
    Returns full-length arrays; NaN during the seed warmup."""
    import talib
    h = np.asarray(high, dtype=np.float64)
    l = np.asarray(low, dtype=np.float64)
    c = np.asarray(close, dtype=np.float64)
    return (talib.ADX(h, l, c, timeperiod=14),
            talib.PLUS_DI(h, l, c, timeperiod=14),
            talib.MINUS_DI(h, l, c, timeperiod=14))


_ICHIMOKU_OFFSET = 26  # senkou/chikou projection offset (documented constant)


def _ichimoku(high, low, close):
    """Ruling part 3 constants: tenkan 9 / kijun 26 / senkou A,B 52 on the
    full prefix (HH+LL)/2 midlines. Returns (tenkan, kijun, senkouA,
    senkouB) full-length arrays; NaN during the seed warmup (tenkan from
    bar 8, kijun/senkouA from bar 25, senkouB from bar 51)."""
    n = len(close)
    tenkan = np.full(n, np.nan)
    kijun = np.full(n, np.nan)
    s_a = np.full(n, np.nan)
    s_b = np.full(n, np.nan)
    high = np.asarray(high, dtype=np.float64)
    low = np.asarray(low, dtype=np.float64)
    for t in range(n):
        if t >= 8:
            tenkan[t] = (high[t - 8:t + 1].max() + low[t - 8:t + 1].min()) / 2.0
        if t >= 25:
            kijun[t] = (high[t - 25:t + 1].max() + low[t - 25:t + 1].min()) / 2.0
            s_a[t] = (tenkan[t] + kijun[t]) / 2.0
        if t >= 51:
            s_b[t] = (high[t - 51:t + 1].max() + low[t - 51:t + 1].min()) / 2.0
    return tenkan, kijun, s_a, s_b


def _donchian20_channel(high, low):
    """Ruling part 4 constants: channel at bar t = highest high / lowest low
    of the PRIOR 20 bars, current bar excluded (identical to fail_shape
    #13). Returns (upper, lower) full-length arrays; NaN for bars 0..19."""
    n = len(low)
    upper = np.full(n, np.nan)
    lower = np.full(n, np.nan)
    high = np.asarray(high, dtype=np.float64)
    low = np.asarray(low, dtype=np.float64)
    for t in range(20, n):
        upper[t] = high[t - 20:t].max()
        lower[t] = low[t - 20:t].min()
    return upper, lower


def _legs_window(feature, candles, high, low, close):
    """Window slice + ATR for the 3ATR_legs block. The facet window is the
    LAST lookback candles of the full fetched prefix; ATR14 is the
    registered Wilder series over the whole prefix. Returns (legs, win
    slice indices) or (None, None) when the window ATR is unusable."""
    lb = int(feature['lookback'])
    if len(candles) < lb + 16:
        # 15 aggregated bars seed ATR14 on the recipe's own stream + 1
        # prior aggregated close (first window bar's shock move).
        return None, None
    atr = _native_atr_series(high, low, close)
    if not np.isfinite(atr[-lb:]).all():
        return None, None
    legs = _legs_3atr(close[-lb:], atr[-lb:],
                      float(feature['leg_atr']), int(feature['leg_min_bars']),
                      int(feature['base_min_bars']), float(feature['retest_tol_atr']),
                      float(feature['break_atr']), int(feature['shock_max_bars']))
    if legs is None:
        return None, None
    return legs, slice(len(candles) - lb, len(candles))



def _measure(recipe, candles, feature=None):
    """Return the binary64 measurement or None (NOT_EVALUABLE)."""
    opened = _strict_positive([b.open for b in candles], 'native open')
    high = _strict_positive([b.high for b in candles], 'native high')
    low = _strict_positive([b.low for b in candles], 'native low')
    close = _strict_positive([b.close for b in candles], 'native close')
    if opened is None or high is None or low is None or close is None:
        return None
    with np.errstate(all='ignore'):
        body = close - opened
        if recipe == 'native_body_colour_balance_v1':
            green = body[body > 0].sum(dtype=np.float64)
            red = -body[body < 0].sum(dtype=np.float64)
            if green == 0 and red == 0:
                return None
            if red == 0:
                return math.inf  # KNOWN signed infinity per ratio rule
            return float(green / red)
        if recipe == 'native_last_green_vs_red_v1':
            greens = body[body > 0]
            reds = body[body < 0]
            if greens.size == 0 or reds.size == 0:
                return None
            ratio = float(greens[-1] / -reds[-1])
            return ratio
        if recipe == 'native_down_up_body_ratio_v1':
            downs = -body[body < 0]
            ups = body[body > 0]
            if downs.size == 0 or ups.size == 0:
                return None
            return float(downs.mean(dtype=np.float64) / ups.mean(dtype=np.float64))
        if recipe == 'native_wick_balance_v1':
            span = high - low
            valid = span > 0
            if not valid.any():
                return None
            upper = high - np.maximum(opened, close)
            lower = np.minimum(opened, close) - low
            score = (upper - lower)[valid] / span[valid]
            return float(score.mean(dtype=np.float64))
        if recipe in ('native_gap_up_fate_v1', 'native_gap_down_fate_v1'):
            # candles[0] is the prior candle (evaluate_master requests lookback+1).
            up = recipe == 'native_gap_up_fate_v1'
            fate = {'filled': False, 'open': False, 'none': False}
            if up:
                gaps = [i for i in range(1, len(candles)) if opened[i] > high[i - 1]]
            else:
                gaps = [i for i in range(1, len(candles)) if opened[i] < low[i - 1]]
            if not gaps:
                fate['none'] = True
                return fate
            latest = gaps[-1]
            if up:
                filled = bool(low[latest:].min() <= high[latest - 1])
            else:
                filled = bool(high[latest:].max() >= low[latest - 1])
            fate['filled'] = filled
            fate['open'] = not filled
            return fate
        if recipe == 'native_inside_outside_seq_v1':
            # candles[0] is the prior candle; window = candles[1..N].
            n = len(candles) - 1
            inside = np.zeros(n, dtype=bool)
            outside = np.zeros(n, dtype=bool)
            for i in range(1, n + 1):
                inside[i - 1] = high[i] <= high[i - 1] and low[i] >= low[i - 1]
                outside[i - 1] = high[i] > high[i - 1] and low[i] < low[i - 1]
            run = best = 0
            for flag in inside:
                run = run + 1 if flag else 0
                best = max(best, run)
            after = any(inside[i] and outside[i + 1] for i in range(n - 1))
            return {'inside_max_run': best,
                    'outside_after_inside': bool(after),
                    'mostly_outside': bool(2 * int(outside.sum()) > n),
                    'none': bool(not inside.any() and not outside.any())}
        if recipe == 'native_run_biggest_move_ratio_v1':
            # Native ATR14 uses the complete supplied prefix; the longest
            # body run is selected only inside the last N facet candles.
            n = int(feature['lookback'])
            if len(candles) < n:
                return None
            atr14 = float(_native_atr_series(high, low, close)[-1])
            if np.isnan(atr14):
                return None
            win_body = close[-n:] - opened[-n:]
            sign = np.sign(win_body)
            best_run = None      # (length, biggest_body, most_recent_end)
            i = 0
            while i < n:
                if sign[i] == 0:
                    i += 1
                    continue
                j = i
                while j + 1 < n and sign[j + 1] == sign[i]:
                    j += 1
                seg = np.abs(win_body[i:j + 1])
                cand = (j - i + 1, float(np.max(seg)), j)
                if best_run is None or cand[0] > best_run[0] or (
                        cand[0] == best_run[0] and (
                            cand[1] > best_run[1] or (
                                cand[1] == best_run[1] and cand[2] > best_run[2]))):
                    best_run = cand
                i = j + 1
            if best_run is None:
                return None
            biggest = best_run[1]
            if atr14 == 0:
                if biggest == 0:
                    return None      # 0/0 is unavailable, never invented
                return math.inf      # KNOWN signed infinity per ratio rule
            return float(biggest / atr14)
        if recipe == 'native_up_down_volume_dominance_v1':
            vol = _nonnegative([b.volume for b in candles], 'native volume')
            if vol is None:
                return None
            up = float(vol[body > 0].sum(dtype=np.float64))
            down = float(vol[body < 0].sum(dtype=np.float64))
            if up == 0 and down == 0:
                return None
            if down == 0:
                return math.inf      # all volume on up bars, KNOWN infinity
            if up == 0:
                return 0.0
            return up / down
        if recipe == 'native_volume_dry_up_at_low_v1':
            # candles[0..48] are the 49 prior bars backing the 50-bar median
            # (med50 = median of the 50 bars ending at the reference bar,
            # all strictly before D). Window = candles[49:].
            vol = _nonnegative([b.volume for b in candles], 'native volume')
            if vol is None:
                return None
            n = len(candles) - 49
            if n < 1:
                return None
            win_vol = vol[-n:]
            win_close = close[-n:]
            mult = float(feature['dry_up_mult'])

            def dry(j):
                abs_i = len(candles) - n + j
                med = float(np.median(vol[abs_i - 49:abs_i + 1]))
                if med == 0:
                    return None      # 50-bar median of zero volume: undefined
                return bool(win_vol[j] < mult * med)

            dry_low = dry(int(np.argmin(win_close)))   # first lowest close
            dry_high = dry(int(np.argmax(win_close)))  # first highest close
            if dry_low is None or dry_high is None:
                return None
            return {'at_low': dry_low and not dry_high,
                    'at_high': dry_high and not dry_low,
                    'both': dry_low and dry_high,
                    'none': not dry_low and not dry_high}
        if recipe == 'native_max_vol_position_v1':
            vol = _nonnegative([b.volume for b in candles], 'native volume')
            if vol is None:
                return None
            n = len(candles)
            edge = int(feature['max_vol_edge_bars'])
            pos = int(np.argmax(vol))                  # first max on tie
            at_price_low = pos == int(np.argmin(close))
            start = pos < edge
            end = (n - 1 - pos) < edge
            return {'at_price_low': bool(at_price_low),
                    'start': bool(not at_price_low and start),
                    'middle': bool(not at_price_low and not start and not end),
                    'end': bool(not at_price_low and not start and end)}
        if recipe in ('native_rsi_floor_v1', 'native_rsi_ceiling_v1'):
            # Native RSI state uses supplied history (all bars <= D-1).
            # Window = last lookback candles. The three
            # baked thresholds partition the window extreme into 4 codes
            # (floor: count of thresholds with extreme >= t; ceiling: > t).
            period = int(feature['rsi_period'])
            values, known = _native_rsi_series(close, period)
            lookback = int(feature['lookback'])
            if lookback < 1 or len(values) < lookback or not known[-lookback:].all():
                return None
            values = values[-lookback:]
            thresholds = sorted(float(feature[k]) for k in ('rsi_t1', 'rsi_t2', 'rsi_t3'))
            if recipe == 'native_rsi_floor_v1':
                extreme = min(values)
                return sum(1 for t in thresholds if extreme >= t)
            extreme = max(values)
            return sum(1 for t in thresholds if extreme > t)
        if recipe == 'native_ma_cross_v1':
            # Native MA state uses supplied history; only the last lookback
            # candles plus the prior anchor participate in the facet.
            period = int(feature['ma_period'])
            ma = _ma_series(feature, close)
            count = int(feature['lookback']) + 1
            if ma is None or len(ma) < count:
                return None
            diff = (close[period - 1:] - ma)[-count:]
            if not np.isfinite(diff).all():
                return None
            up_cross = bool(any(diff[k - 1] <= 0 and diff[k] > 0
                                for k in range(1, len(diff))))
            down_cross = bool(any(diff[k - 1] >= 0 and diff[k] < 0
                                  for k in range(1, len(diff))))
            return {'up': bool(up_cross and not down_cross),
                    'down': bool(down_cross and not up_cross),
                    'both': bool(up_cross and down_cross),
                    'none': bool(not up_cross and not down_cross)}
        if recipe == 'native_ma_slope_v1':
            # Percent change from first to last WINDOW native MA, excluding
            # its prior anchor. Earlier history initializes the series only.
            period = int(feature['ma_period'])
            ma = _ma_series(feature, close)
            count = int(feature['lookback'])
            if count < 2 or ma is None or len(ma) < count:
                return None
            ma = ma[-count:]
            first, last = float(ma[0]), float(ma[-1])
            if first <= 0 or not np.isfinite(first) or not np.isfinite(last):
                return None
            return (last / first - 1.0) * 100.0
        if recipe == 'native_osc_cross_v1':
            # Oscillator from the L3 derivative crosses its definitional
            # midline/signal within the window (the prior bar anchors the
            # first check). All bars end <= D-1.
            lb = int(feature['lookback'])
            osc = _osc_series(feature, close, high, low)
            if osc is None:
                return None
            series, line_series, known = osc
            if len(series) < lb + 1 or not known[-(lb + 1):].all():
                return None
            a = series[-(lb + 1):]
            b = line_series[-(lb + 1):]
            up_cross = bool(any(a[k - 1] <= b[k - 1] and a[k] > b[k]
                                for k in range(1, len(a))))
            down_cross = bool(any(a[k - 1] >= b[k - 1] and a[k] < b[k]
                                  for k in range(1, len(a))))
            return {'up': bool(up_cross and not down_cross),
                    'down': bool(down_cross and not up_cross),
                    'both': bool(up_cross and down_cross),
                    'none': bool(not up_cross and not down_cross)}
        if recipe == 'native_ma_cross_count_v1':
            # Number of times price crossed the L3 MA within the window (the
            # prior bar anchors the first check). Bucket edges are the two
            # baked scalar dials: code 0 = no cross; 1 = 1..t1; 2 = t1+1..t2;
            # 3 = more than t2. A degenerate pairing (t2 < t1) leaves bucket 2
            # empty -> NOT_EVALUABLE rather than a invented bucket.
            period = int(feature['ma_period'])
            ma = _ma_series(feature, close)
            size = int(feature['lookback']) + 1
            if ma is None or len(ma) < size:
                return None
            diff = (close[period - 1:] - ma)[-size:]
            if not np.isfinite(diff).all():
                return None
            count = 0
            for k in range(1, len(diff)):
                if ((diff[k - 1] <= 0 and diff[k] > 0)
                        or (diff[k - 1] >= 0 and diff[k] < 0)):
                    count += 1
            t1 = int(feature['cross_low_edge'])
            t2 = int(feature['cross_high_edge'])
            if t2 < t1:
                return None
            if count == 0:
                return 0
            return 1 + int(count > t1) + int(count > t2)
        if recipe == 'native_shock_v1':
            # candles[0:base_n] are the prior bars backing the baseline median
            # bar range; window = candles[base_n:]. Bucket edges are the two
            # baked dials: none = biggest window range < t1 x median; mid =
            # t1..t2 inclusive; big = above t2. Timing = position of the
            # first max-range window bar (early = first half). A zero median
            # baseline range is undefined -> NOT_EVALUABLE.
            base_n = int(feature['baseline_bars'])
            if len(candles) <= base_n:
                return None
            med = float(np.median((high - low)[:base_n]))
            if med <= 0:
                return None
            win = (high - low)[base_n:]
            i = int(np.argmax(win))              # first max on tie
            ratio = float(win[i]) / med
            t1 = float(feature['shock_low_mult'])
            t2 = float(feature['shock_high_mult'])
            if t2 < t1:
                return None
            early = i < len(win) // 2
            mid = t1 <= ratio <= t2
            big = ratio > t2
            return {'none': bool(ratio < t1),
                    'mid_early': bool(mid and early),
                    'mid_late': bool(mid and not early),
                    'big_early': bool(big and early),
                    'big_late': bool(big and not early)}
        if recipe == 'native_osc_zone_share_v1':
            # Share of window bars with the L3 oscillator in its canonical
            # zone (zone edges are definitional constants of the oscillator,
            # declared in the feature). A category wins when its share is
            # strictly above the baked majority_pct dial (">60% rule" at the
            # default); if several categories pass (only possible below 50%)
            # precedence is high > low > mid; otherwise mixed.
            lb = int(feature['lookback'])
            osc = _osc_series(feature, close, high, low)
            if osc is None:
                return None
            series, _line, known = osc
            if len(series) < lb or not known[-lb:].all():
                return None
            win = series[-lb:]
            zh = float(feature['zone_high'])
            zl = float(feature['zone_low'])
            pct = float(feature['majority_pct'])
            hi = float((win >= zh).sum(dtype=np.float64)) * 100.0 / lb
            lo = float((win <= zl).sum(dtype=np.float64)) * 100.0 / lb
            mid = 100.0 - hi - lo
            if hi > pct:
                winner = 'mostly_high'
            elif lo > pct:
                winner = 'mostly_low'
            elif mid > pct:
                winner = 'mostly_mid'
            else:
                winner = 'mixed'
            return {'mostly_high': winner == 'mostly_high',
                    'mostly_low': winner == 'mostly_low',
                    'mostly_mid': winner == 'mostly_mid',
                    'mixed': winner == 'mixed'}
        if recipe == 'native_time_in_zone_v1':
            # Ruling part 6 #48 (approved 2026-11-01): share of window bars of
            # the L3 series in its high/low/mid zone; a category wins when its
            # share is strictly above the baked majority_pct dial, precedence
            # high > low > mid (batch-5 osc_zone_share precedent — an exact
            # partition at every rung, including sub-50), else mixed.
            # zone_kind 'band' (MFI14): constant/dial cutoffs, value exactly
            # on a cutoff counts into the outer zone (win >= zh / win <= zl).
            # zone_kind 'percentile' (MACD/ROC/AD/OBV): each bar is classified
            # against its own trailing `percentile_bars` history (leak-proof,
            # data <= that bar): high = share(history <= v) >= 0.8, low =
            # share(history >= v) >= 0.8 (documented 80/20 constants), mid
            # between. Zero-variance history -> percentile undefined -> NE;
            # a window bar without a full trailing history -> NE (truncated).
            lb = int(feature['lookback'])
            pct = float(feature['majority_pct'])
            gs = _generic_series(feature, candles, high, low, close)
            if gs is None:
                return None
            series, known = gs
            if feature['zone_kind'] == 'band':
                zh = float(feature['zone_high'])
                zl = float(feature['zone_low'])
                if not zh > zl:
                    return None
                if len(series) < lb or not known[-lb:].all():
                    return None
                win = np.asarray(series[-lb:], dtype=np.float64)
                hi = float((win >= zh).sum(dtype=np.float64)) * 100.0 / lb
                lo = float((win <= zl).sum(dtype=np.float64)) * 100.0 / lb
            else:
                hist_n = int(feature['percentile_bars'])
                need = lb + hist_n - 1
                if len(series) < need or not known[-need:].all():
                    return None
                s = np.asarray(series[-need:], dtype=np.float64)
                hi = lo = 0.0
                for t in range(hist_n - 1, need):
                    hist = s[t - hist_n + 1:t + 1]
                    if float(hist.max()) == float(hist.min()):
                        return None
                    v = s[t]
                    if float((hist <= v).mean(dtype=np.float64)) >= 0.8:
                        hi += 1.0
                    elif float((hist >= v).mean(dtype=np.float64)) >= 0.8:
                        lo += 1.0
                hi = hi * 100.0 / lb
                lo = lo * 100.0 / lb
            mid = 100.0 - hi - lo
            if hi > pct:
                winner = 'mostly_high'
            elif lo > pct:
                winner = 'mostly_low'
            elif mid > pct:
                winner = 'mostly_mid'
            else:
                winner = 'mixed'
            return {'mostly_high': winner == 'mostly_high',
                    'mostly_low': winner == 'mostly_low',
                    'mostly_mid': winner == 'mostly_mid',
                    'mixed': winner == 'mixed'}
        if recipe == 'native_price_divergence_v1':
            # Ruling part 6 #49 (approved 2026-11-01): strict endpoint-change
            # divergence. dP = C_last - C_first over the window; dI = I_last -
            # I_first of the native L3 series (MACD reads the MACD LINE via
            # _osc_series; up_down_volume reads net up-minus-down volume over
            # the window). bear = dP > 0 & dI < 0; bull = dP < 0 & dI > 0;
            # none = same sign both sides; either change exactly 0 ->
            # NOT_EVALUABLE (never invented). Short/unknown history -> NE.
            lb = int(feature['lookback'])
            if feature['series_kind'] == 'UPDOWN_NET':
                vols = _nonnegative([b.volume for b in candles], 'native volume')
                if vols is None or len(vols) < lb:
                    return None
                body = close[-lb:] - opened[-lb:]
                up = float(vols[-lb:][body > 0].sum(dtype=np.float64))
                dn = float(vols[-lb:][body < 0].sum(dtype=np.float64))
                d_i = up - dn
            else:
                if feature['series_kind'] == 'MACD_LINE':
                    osc = _osc_series(dict(feature, osc_kind='MACD'), close, high, low)
                    if osc is None:
                        return None
                    series, _line, known = osc
                else:
                    gs = _generic_series(feature, candles, high, low, close)
                    if gs is None:
                        return None
                    series, known = gs
                if len(series) < lb or not known[-lb:].all():
                    return None
                win = np.asarray(series[-lb:], dtype=np.float64)
                d_i = float(win[-1] - win[0])
            p_win = np.asarray(close[-lb:], dtype=np.float64)
            d_p = float(p_win[-1] - p_win[0])
            if d_p == 0.0 or d_i == 0.0:
                return None
            return {'bull': bool(d_p < 0.0 < d_i),
                    'bear': bool(d_i < 0.0 < d_p),
                    'none': bool(d_p * d_i > 0.0)}
        if recipe in ('native_legs_last_phase_v1', 'native_legs_phase_count_v1',
                      'native_legs_phase_seq3_v1', 'native_legs_len_vs_prev_v1',
                      'native_legs_size_vs_prev_v1', 'native_legs_speed_vs_prev_v1',
                      'native_legs_vol_vs_prev_v1'):
            # Ruling part 1 (approved 2026-11-01): all eight families read
            # one shared 3ATR leg partition of the window.
            legs, _win = _legs_window(feature, candles, high, low, close)
            if legs is None:
                return None
            if recipe == 'native_legs_last_phase_v1':
                out = {k: False for k in ('shock_up', 'shock_down', 'base',
                                          'retest_high', 'retest_low', 'break_up',
                                          'break_down', 'up_run', 'down_run')}
                out[legs[-1]['label']] = True
                return out
            if recipe == 'native_legs_phase_count_v1':
                return len(legs)
            if recipe == 'native_legs_phase_seq3_v1':
                out = {a + b + c: False for a in 'ud' for b in 'ud' for c in 'ud'}
                out['none'] = False
                if len(legs) < 3:
                    out['none'] = True
                else:
                    seq = ''.join('u' if l['direction'] >= 0 else 'd'
                                  for l in legs[-3:])
                    out[seq] = True
                return out
            if len(legs) < 2:
                return None  # no previous leg to compare against
            last, prev = legs[-1], legs[-2]
            if recipe == 'native_legs_len_vs_prev_v1':
                hi = float(feature['ratio_high'])
                lo = float(feature['ratio_low'])
                if hi <= lo:
                    return None
                ratio = last['n'] / prev['n']
            elif recipe == 'native_legs_size_vs_prev_v1':
                hi = float(feature['ratio_high'])
                lo = float(feature['ratio_low'])
                if hi <= lo:
                    return None
                ratio = last['size'] / prev['size'] if prev['size'] > 0 else None
                if ratio is None:
                    return None
            elif recipe == 'native_legs_speed_vs_prev_v1':
                hi = lo = None
                s_last = last['size'] / last['n']
                s_prev = prev['size'] / prev['n']
                return {'faster': bool(s_last > s_prev),
                        'slower': bool(s_last < s_prev),
                        'equal': bool(s_last == s_prev)}
            else:  # native_legs_vol_vs_prev_v1
                vols = _nonnegative([b.volume for b in candles], 'native volume')
                if vols is None:
                    return None
                off = len(candles) - int(feature['lookback'])
                v_last = float(vols[off + last['start']:off + last['end'] + 1]
                               .mean(dtype=np.float64))
                v_prev = float(vols[off + prev['start']:off + prev['end'] + 1]
                               .mean(dtype=np.float64))
                if v_prev <= 0:
                    return None
                return v_last / v_prev
            if ratio >= hi:
                return {'longer': True, 'shorter': False, 'similar': False}
            if ratio <= lo:
                return {'longer': False, 'shorter': True, 'similar': False}
            return {'longer': False, 'shorter': False, 'similar': True}
        if recipe == 'native_legs_pump_fade_cycles_v1':
            # A pump_fade cycle = an up leg immediately followed by a down
            # leg whose size (ATRs) is at least fade_pct (C405) percent of
            # the up leg's size. Counts adjacent pairs in the window.
            legs, _win = _legs_window(feature, candles, high, low, close)
            if legs is None:
                return None
            fade = float(feature['fade_pct']) / 100.0
            n = 0
            for a, b in zip(legs, legs[1:]):
                if a['direction'] >= 0 > b['direction'] and \
                        b['size'] >= fade * a['size']:
                    n += 1
            return n
        if recipe == 'native_flag_v1':
            # Ruling part 1 #2 (approved 2026-11-01): strict flag. Pole = a
            # run of <= 5 consecutive bars whose close-to-close changes all
            # share one strict sign, net move >= pole_atr x ATR14 (the
            # registered S_leg_atr dial). Flag = the >= 3 bars immediately
            # after the pole, each range entirely inside the pole band
            # [pole start close, pole extreme] (bull), each range <= the
            # previous bar's range (contracting; the first flag bar
            # compares to the pole's last bar), no flag bar closing more
            # than max_retrace_pct of the pole back from the extreme, and
            # the flag's deepest close retrace at least min_retrace_pct of
            # the pole (C017 - documented construction: the ruling text
            # fixed only the 50% cap). bull/bear requires the pattern to
            # complete at D-1 (the last window bar is a flag bar); a flag
            # still forming (< 3 bars) answers none.
            lb = int(feature['lookback'])
            if len(candles) < lb + 16:
                return None
            atr = _native_atr_series(high, low, close)
            if not np.isfinite(atr[-lb:]).all():
                return None
            c_all = close
            h_w = high[-lb:]
            l_w = low[-lb:]
            c_w = close[-lb:]
            pole_atr = float(feature['pole_atr'])
            min_r = float(feature['min_retrace_pct']) / 100.0
            max_r = float(feature['max_retrace_pct']) / 100.0
            if max_r < min_r:
                return None

            def _flag_dir(up):
                sgn = 1.0 if up else -1.0
                best = None
                for klen in range(1, 6):        # pole length 1..5
                    for pend in range(klen - 1, lb - 3):  # >= 3 flag bars after
                        pstart = pend - klen + 1
                        absprev = len(candles) - lb + pstart - 1
                        if absprev < 0:
                            continue
                        ch = np.diff(c_all[absprev:len(candles) - lb + pend + 1])
                        if not (np.sign(ch) == sgn).all():
                            continue
                        pole_start = float(c_all[absprev])
                        seg = c_w[pstart:pend + 1]
                        extreme = float(seg.max()) if up else float(seg.min())
                        pole = abs(extreme - pole_start)
                        atr_at = float(atr[len(candles) - lb + pend])
                        if not pole >= pole_atr * atr_at:
                            continue
                        lo_band = min(pole_start, extreme)
                        hi_band = max(pole_start, extreme)
                        fb = slice(pend + 1, lb)
                        if fb.stop - fb.start < 3:
                            continue
                        prev_range = float(h_w[pend] - l_w[pend])
                        ok = True
                        deepest = 0.0
                        for j in range(fb.start, fb.stop):
                            if not (l_w[j] >= lo_band and h_w[j] <= hi_band):
                                ok = False
                                break
                            rng = float(h_w[j] - l_w[j])
                            if not rng <= prev_range:
                                ok = False
                                break
                            prev_range = rng
                            retr = (extreme - float(c_w[j])) * sgn
                            if retr > max_r * pole:
                                ok = False
                                break
                            deepest = max(deepest, retr)
                        if ok and deepest >= min_r * pole:
                            best = (klen, pend)
                            break
                    if best is not None:
                        break
                return best is not None

            bull = _flag_dir(True)
            bear = _flag_dir(False)
            return {'bull': bull, 'bear': bear, 'none': not bull and not bear}
        if recipe == 'native_cup_handle_v1':
            # Ruling part 1 #3 (approved 2026-11-01): strict cup-and-handle
            # over the window. Cup: window length >= min_window_bars (C011);
            # the window low sits inside the middle middle_band_pct (C012)
            # of the window (fraction position in [(100-p)/2, (100+p)/2]);
            # the highest closes of the left and right quarters are within
            # 0.5 x ATR14 of each other; cup depth (lip - low) >=
            # min_depth_pct (C008) of the lip price. Handle: after the
            # right-lip bar, a pullback of >= handle_min_bars (registered
            # S_pivot_k_min = the ruling's >= 2 bars) whose lowest close is
            # at or above the 50%-depth level (handle depth <= 50% of cup
            # depth, ruling constant) and whose retrace is at least
            # min_handle_pct (C009) of the cup depth. yes only when both
            # verify; every failed check answers no (only missing data is
            # NE).
            lb = int(feature['lookback'])
            if len(candles) < lb + 16:
                return None
            atr = _native_atr_series(high, low, close)
            if not np.isfinite(atr[-lb:]).all():
                return None
            if lb < int(feature['min_window_bars']) or lb < 8:
                return {'yes': False, 'no': True}
            h_w = high[-lb:]
            l_w = low[-lb:]
            c_w = close[-lb:]
            low_i = int(np.argmin(l_w))
            frac = low_i / (lb - 1)
            band = float(feature['middle_band_pct']) / 100.0
            if not ((1.0 - band) / 2.0 <= frac <= (1.0 + band) / 2.0):
                return {'yes': False, 'no': True}
            q = lb // 4
            if q < 1:
                return {'yes': False, 'no': True}
            left = c_w[:q]
            right = c_w[lb - q:]
            lip_l = float(left.max())
            lip_r_i = lb - q + int(np.argmax(right))
            lip_r = float(c_w[lip_r_i])
            if abs(lip_l - lip_r) > 0.5 * float(atr[len(candles) - lb + lip_r_i]):
                return {'yes': False, 'no': True}
            lip = max(lip_l, lip_r)
            cup_low = float(l_w[low_i])
            if lip <= 0:
                return None
            depth = lip - cup_low
            if not depth >= float(feature['min_depth_pct']) / 100.0 * lip:
                return {'yes': False, 'no': True}
            handle = c_w[lip_r_i + 1:]
            if len(handle) < int(feature['handle_min_bars']):
                return {'yes': False, 'no': True}
            lowest = float(handle.min())
            if lowest < lip - 0.5 * depth:
                return {'yes': False, 'no': True}
            if not lip - lowest >= float(feature['min_handle_pct']) / 100.0 * depth:
                return {'yes': False, 'no': True}
            return {'yes': True, 'no': False}
        if recipe == 'native_touch_52w_v1':
            # Ruling part 2 #4 (approved 2026-11-01): window high >= the max
            # high of the trailing hist_bars (C212, default 252) completed
            # sessions ending D-1 INCLUDING the window -> high (precedence
            # over low when one window spans both, documented); mirror low;
            # else none. Fewer than hist_bars of history -> NE.
            lb = int(feature['lookback'])
            hist = int(feature['hist_bars'])
            if len(candles) < hist:
                return None
            ref_h = high[-hist:]
            ref_l = low[-hist:]
            win_h = float(high[-lb:].max())
            win_l = float(low[-lb:].min())
            hi = win_h >= float(ref_h.max())
            lo = win_l <= float(ref_l.min())
            if hi:
                return {'high': True, 'low': False, 'none': False}
            if lo:
                return {'high': False, 'low': True, 'none': False}
            return {'high': False, 'low': False, 'none': True}
        if recipe == 'native_new_extreme_v1':
            # Ruling part 2 #5: window high > max high of the ref_bars (C128,
            # default 60) completed bars immediately BEFORE the window. The
            # four outcomes are a strict single-hot partition (like gap_side):
            # high = new high only, low = new low only, both = both, none.
            # Fewer ref bars -> NE (a truncated reference silently weakens
            # "new extreme").
            lb = int(feature['lookback'])
            ref = int(feature['ref_bars'])
            if len(candles) < lb + ref:
                return None
            pre_h = high[-lb - ref:-lb]
            pre_l = low[-lb - ref:-lb]
            hi = float(high[-lb:].max()) > float(pre_h.max())
            lo = float(low[-lb:].min()) < float(pre_l.min())
            return {'high': hi and not lo, 'low': lo and not hi,
                    'both': hi and lo, 'none': not hi and not lo}
        if recipe == 'native_magnet_v1':
            # Ruling part 2 #7: round levels {$1,$5,$10,$50,$100,$500} plus
            # {$0.10,$0.50} when the window mean close < $1. yes when >=
            # min_touches (C296) window closes sit within tol_pct (C297) of
            # ANY SINGLE level (per-level max, levels checked independently).
            lb = int(feature['lookback'])
            win = close[-lb:]
            mean_c = float(win.mean(dtype=np.float64))
            levels = [1.0, 5.0, 10.0, 50.0, 100.0, 500.0]
            if mean_c < 1.0:
                levels += [0.10, 0.50]
            need = int(feature['min_touches'])
            tol = float(feature['tol_pct']) / 100.0
            best = 0
            for lv in levels:
                hits = int((np.abs(win / lv - 1.0) <= tol).sum())
                best = max(best, hits)
            return {'yes': best >= need, 'no': best < need}
        if recipe in ('native_gap_side_v1', 'native_gap_count_v1',
                      'native_gap_age_v1', 'native_partial_fill_v1'):
            # Ruling part 2 #6: gap-up at t = open[t] > high[t-1]; it stays
            # OPEN while every subsequent low through D-1 stays > high[t-1]
            # (traded back through the edge = closed). Mirror for gap-down
            # (open[t] < low[t-1]; closed when a later high >= low[t-1]).
            # Scan the trailing scan_bars bars of the fetched prefix.
            lb = int(feature['lookback'])
            scan = int(feature['scan_bars'])
            if len(candles) < lb + scan + 1:
                return None
            seg = slice(len(candles) - scan - 1, len(candles))
            o_s = opened[seg]
            h_s = high[seg]
            l_s = low[seg]
            n_s = len(o_s)
            suf_lo = np.minimum.accumulate(l_s[::-1])[::-1]  # suffix min of lows
            suf_hi = np.maximum.accumulate(h_s[::-1])[::-1]  # suffix max of highs
            ups = []    # t (relative to seg) of still-open gap-ups
            dns = []
            gap_all = []  # (t, side) of every gap, open or closed
            for t in range(1, n_s):
                if o_s[t] > h_s[t - 1]:
                    gap_all.append((t, 1))
                    if suf_lo[t] > h_s[t - 1]:
                        ups.append(t)
                elif o_s[t] < l_s[t - 1]:
                    gap_all.append((t, -1))
                    if suf_hi[t] < l_s[t - 1]:
                        dns.append(t)
            if recipe == 'native_gap_side_v1':
                ab = bool(ups)
                bl = bool(dns)
                return {'above': ab and not bl, 'below': bl and not ab,
                        'both': ab and bl, 'none': not ab and not bl}
            if recipe == 'native_gap_count_v1':
                many = int(feature['count_many'])
                if many < 2:
                    return None
                out = {}
                for side, gaps in (('above', ups), ('below', dns)):
                    n = len(gaps)
                    out[side + '_0'] = n == 0
                    out[side + '_1'] = n == 1
                    out[side + '_many'] = n >= many
                return out
            if recipe == 'native_gap_age_v1':
                # Age of the most RECENT currently-open gap (either side),
                # bucketed by S_osc_zone_low (young edge) and C293 (old edge).
                if not ups and not dns:
                    return {'fresh': False, 'mid': False, 'old': False, 'none': True}
                latest = max((ups or [0])[-1], (dns or [0])[-1])
                age = len(o_s) - 1 - latest
                lo = int(feature['age_low'])
                hi = int(feature['age_high'])
                if hi < lo:
                    return None
                return {'fresh': age < lo, 'mid': lo <= age <= hi,
                        'old': age > hi, 'none': False}
            # native_partial_fill_v1: the SINGLE most recent gap (either
            # side) in the scan, regardless of open/closed. fill% = how far
            # price retraced into the gap from its edge, capped [0,1]; a
            # closed gap (traded back through the edge) = filled. No gap in
            # the scan -> NE (documented: no referent).
            if not gap_all:
                return None
            t, side = gap_all[-1]
            lo_p = float(feature['fill_low_pct'])
            hi_p = float(feature['fill_high_pct'])
            if hi_p < lo_p:
                return None
            if side > 0:
                denom = float(o_s[t] - h_s[t - 1])
                retr = float(o_s[t] - suf_lo[t])
            else:
                denom = float(l_s[t - 1] - o_s[t])
                retr = float(suf_hi[t] - o_s[t])
            filled = (side > 0 and suf_lo[t] <= h_s[t - 1]) or \
                     (side < 0 and suf_hi[t] >= l_s[t - 1])
            fill = 1.0 if filled else (min(1.0, retr / denom) if denom > 0 else None)
            if fill is None:
                return None
            if fill >= 1.0:
                bucket = 'filled'
            elif fill <= lo_p / 100.0:
                bucket = 'low'
            elif fill <= hi_p / 100.0:
                bucket = 'mid'
            else:
                bucket = 'high'
            out = {}
            for s in ('above', 'below'):
                for b in ('low', 'mid', 'high', 'filled'):
                    out[s + '_' + b] = (s == ('above' if side > 0 else 'below')
                                        and b == bucket)
            return out
        if recipe == 'native_follow_through_v1':
            # Ruling part 2 #8: a new-high bar t has high[t] strictly above
            # every prior high of the trailing 252-bar history ending t-1
            # (documented 252 constant; no dial registered). yes = after the
            # LATEST such bar in the window, some bar within the next
            # ft_bars (C135) closes higher than that bar's close (bars past
            # D-1 are unknowable and simply absent, documented); no = new
            # high without a higher close within ft_bars; no_new_high = no
            # new-high bar in the window. Fewer than 252 bars -> NE.
            lb = int(feature['lookback'])
            hist = 252
            ft = int(feature['ft_bars'])
            if len(candles) < lb + hist:
                return None
            highs = high
            news = []
            for t in range(len(candles) - lb, len(candles)):
                if t < hist:
                    continue
                if highs[t] > highs[t - hist:t].max():
                    news.append(t)
            if not news:
                return {'yes': False, 'no': False, 'no_new_high': True}
            t = news[-1]
            base_c = float(close[t])
            followed = any(float(close[j]) > base_c
                           for j in range(t + 1, min(t + 1 + ft, len(candles))))
            return {'yes': followed, 'no': not followed, 'no_new_high': False}
        if recipe in ('native_bb_reentry_v1', 'native_bb_band_walk_v1',
                      'native_bb_pctb_path_v1', 'native_bb_time_upper_v1'):
            # Ruling part 3 #9-#12 (approved 2026-11-01): Bollinger20,2 on
            # closes (SMA20 +/- 2 x population sigma20; %B close-basis).
            lb = int(feature['lookback'])
            if len(candles) < lb + 20:
                return None
            mid, upper, lower, pctb, known = _bollinger20_2(close)
            wk = slice(len(candles) - lb, len(candles))
            if not known[wk].all():
                return None
            c_w = close[wk]
            u_w = upper[wk]
            l_w = lower[wk]
            p_w = pctb[wk]
            if recipe == 'native_bb_reentry_v1':
                # Excursion = a close beyond a band; from_below = some bar
                # closed < lower and a LATER bar closes back inside; the
                # most recent completed reentry decides; an excursion that
                # never re-entered is not a reentry (none). Reentry into
                # [lower, upper] inclusive.
                last = 'none'
                outside = 0  # 0 in/just-reentered, -1 below, +1 above
                for i in range(lb):
                    if c_w[i] < l_w[i]:
                        outside = -1
                    elif c_w[i] > u_w[i]:
                        outside = 1
                    elif outside == -1:
                        last = 'from_below'
                        outside = 0
                    elif outside == 1:
                        last = 'from_above'
                        outside = 0
                return {'from_below': last == 'from_below',
                        'from_above': last == 'from_above',
                        'none': last == 'none'}
            if recipe == 'native_bb_band_walk_v1':
                # A run of >= C109 consecutive closes >= upper band -> upper
                # (precedence if both, documented); mirror lower; else none.
                need = int(feature['run_min'])
                best_up = best_dn = cur_up = cur_dn = 0
                for i in range(lb):
                    cur_up = cur_up + 1 if c_w[i] >= u_w[i] else 0
                    cur_dn = cur_dn + 1 if c_w[i] <= l_w[i] else 0
                    best_up = max(best_up, cur_up)
                    best_dn = max(best_dn, cur_dn)
                up = best_up >= need
                dn = best_dn >= need
                return {'upper': up, 'lower': dn and not up, 'none': not up and not dn}
            if recipe == 'native_bb_pctb_path_v1':
                d = float(p_w[-1] - p_w[0])
                return {'rising': d > 0.05, 'falling': d < -0.05,
                        'flat': abs(d) <= 0.05}
            # native_bb_time_upper_v1: share of window bars with %B > C110;
            # upper >= 2/3, lower <= 1/3, else balanced (documented
            # constants; the two thresholds cannot overlap).
            line = float(feature['pctb_line'])
            share = float((p_w > line).sum(dtype=np.float64)) / lb
            return {'upper': share >= 2.0 / 3.0, 'lower': share <= 1.0 / 3.0,
                    'balanced': 1.0 / 3.0 < share < 2.0 / 3.0}
        if recipe == 'native_donchian_fail_shape_v1':
            # Ruling part 3 #13: channel = highest high / lowest low of the
            # PRIOR 20 bars (current bar excluded). A failed break ABOVE
            # (bear) = high > prior-20 high with the close back inside
            # (same_day = the breaking bar itself; multi_day = >= C118
            # consecutive closes beyond the channel followed by a close
            # back inside). Mirror below = bull. The latest failed break in
            # the window decides; none = no failed break.
            lb = int(feature['lookback'])
            need = int(feature['multi_min'])
            if need < 1:
                return None
            if len(candles) < lb + 20:
                return None
            last = 'none'
            run_up = run_dn = 0  # consecutive closes beyond the channel
            for i in range(len(candles) - lb, len(candles)):
                u20 = float(high[i - 20:i].max())
                l20 = float(low[i - 20:i].min())
                # Multi-day failure matures at the re-entry bar; a matured
                # run outranks a fresh same-day break on the same bar
                # (documented): same-day checks first, multi checks last.
                if high[i] > u20 and close[i] <= u20:
                    last = 'bear_same_day'
                if low[i] < l20 and close[i] >= l20:
                    last = 'bull_same_day'
                if run_up >= need and close[i] <= u20:
                    last = 'bear_multi_day'
                if run_dn >= need and close[i] >= l20:
                    last = 'bull_multi_day'
                run_up = run_up + 1 if close[i] > u20 else 0
                run_dn = run_dn + 1 if close[i] < l20 else 0
            out = {o: False for o in ('bull_same_day', 'bull_multi_day',
                                      'bear_same_day', 'bear_multi_day', 'none')}
            out[last] = True
            return out
        if recipe == 'native_atr_range_max_position_v1':
            # Ruling part 3 #14: tertile position of the window's
            # widest-range bar (ties -> first occurrence).
            lb = int(feature['lookback'])
            rng = (high - low)[-lb:]
            i = int(np.argmax(rng))
            frac = i / (lb - 1) if lb > 1 else 0.0
            return {'start': frac < 1.0 / 3.0,
                    'middle': 1.0 / 3.0 <= frac < 2.0 / 3.0,
                    'end': frac >= 2.0 / 3.0}
        if recipe == 'native_atr_vol_direction_link_v1':
            # Ruling part 3 #15: sum of ranges of down bars (body < 0) vs up
            # bars (body > 0); doji bars (body == 0) count into neither.
            # down_vol when down_sum > 1.25 x up_sum; mirror 0.8; else
            # neutral (documented band constants).
            lb = int(feature['lookback'])
            rng = (high - low)[-lb:]
            b = body[-lb:]
            up = float(rng[b > 0].sum(dtype=np.float64))
            dn = float(rng[b < 0].sum(dtype=np.float64))
            return {'down_vol': dn > 1.25 * up, 'up_vol': up > 1.25 * dn,
                    'neutral': dn <= 1.25 * up and up <= 1.25 * dn}
        if recipe in ('native_adx_slope_v1', 'native_adx_di_cross_v1',
                      'native_adx_peak_turn_v1', 'native_adx_time_trending_v1',
                      'native_adx_trend_strength_route_v1'):
            # Ruling part 3 #16-#20 (approved 2026-11-01): ADX14/+DI/-DI
            # Wilder 14 (talib; warmup 27 registered for the ADX14 series).
            lb = int(feature['lookback'])
            if len(candles) < lb + 27:
                return None
            adx, pdi, mdi = _adx_di14(high, low, close)
            wk = slice(len(candles) - lb, len(candles))
            a_w = adx[wk]
            p_w = pdi[wk]
            m_w = mdi[wk]
            if not (np.isfinite(a_w).all() and np.isfinite(p_w).all()
                    and np.isfinite(m_w).all()):
                return None
            if recipe == 'native_adx_slope_v1':
                # ADX last minus first over the window; flat when |d| <= 1.0
                # point (documented constant, no dial).
                d = float(a_w[-1] - a_w[0])
                return {'rising': d > 1.0, 'falling': d < -1.0,
                        'flat': abs(d) <= 1.0}
            if recipe == 'native_adx_di_cross_v1':
                # Latest +DI/-DI cross in the window decides; bull when the
                # latest cross is +DI up AND +DI > -DI at D-1; mirror bear;
                # a tie at D-1 is none (documented). A cross is a strict
                # nonzero sign change between consecutive bars.
                diff = p_w - m_w
                last = None
                for i in range(1, lb):
                    if diff[i - 1] < 0 < diff[i]:
                        last = 'bull'
                    elif diff[i - 1] > 0 > diff[i]:
                        last = 'bear'
                if last is None or diff[-1] == 0:
                    return {'bull': False, 'bear': False, 'none': True}
                bull = last == 'bull' and diff[-1] > 0
                bear = last == 'bear' and diff[-1] < 0
                return {'bull': bull, 'bear': bear,
                        'none': not bull and not bear}
            if recipe == 'native_adx_peak_turn_v1':
                # The most recent strict local ADX maximum scanning back
                # from D-2 (first occurrence); yes when it is followed by
                # >= 2 strictly declining ADX bars ending at D-1.
                yes = False
                for t in range(len(a_w) - 2, 0, -1):
                    if a_w[t] > a_w[t - 1] and a_w[t] > a_w[t + 1]:
                        seg = a_w[t:]
                        yes = (len(seg) - 1 >= 2
                               and all(seg[j] > seg[j + 1]
                                       for j in range(len(seg) - 1)))
                        break
                return {'yes': yes, 'no': not yes}
            if recipe == 'native_adx_time_trending_v1':
                # Share of window bars with ADX > C238; most >= 2/3,
                # some >= 1/3, else none (documented constants).
                line = float(feature['adx_line'])
                share = float((a_w > line).sum(dtype=np.float64)) / lb
                return {'most': share >= 2.0 / 3.0,
                        'some': 1.0 / 3.0 <= share < 2.0 / 3.0,
                        'none': share < 1.0 / 3.0}
            # native_adx_trend_strength_route_v1: zone of the FIRST and
            # LAST window bar's ADX as a start->end pair; trending when
            # ADX > C236, weak when ADX < C237, else mid; C237 >= C236 is
            # an inverted dial pairing -> NE (documented).
            hi = float(feature['trend_line'])
            lo = float(feature['weak_line'])
            if lo >= hi:
                return None

            def _zone(v):
                if v > hi:
                    return 'trending'
                if v < lo:
                    return 'weak'
                return 'mid'

            pair = _zone(float(a_w[0])) + '_' + _zone(float(a_w[-1]))
            out = {z0 + '_' + z1: False
                   for z0 in ('trending', 'mid', 'weak')
                   for z1 in ('trending', 'mid', 'weak')}
            out[pair] = True
            return out
        if recipe in ('native_ichimoku_tk_cross_v1',
                      'native_ichimoku_cloud_twist_v1',
                      'native_ichimoku_cloud_route_v1',
                      'native_ichimoku_time_above_v1',
                      'native_ichimoku_kijun_tests_v1',
                      'native_ichimoku_chikou_route_v1'):
            # Ruling part 3 #21-#26: Ichimoku 9/26/52 with the 26-bar
            # projection offset. Warmup = 78 = 52 senkouB seed + 26 offset
            # (documented); the cloud visible at window bar t is senkou
            # A,B computed at t-26.
            lb = int(feature['lookback'])
            off = _ICHIMOKU_OFFSET
            if len(candles) < lb + 52 + off:
                return None
            tenkan, kijun, s_a, s_b = _ichimoku(high, low, close)
            ws = len(candles) - lb
            t_w = tenkan[ws:]
            k_w = kijun[ws:]
            c_a = s_a[ws - off:len(candles) - off]
            c_b = s_b[ws - off:len(candles) - off]
            if not (np.isfinite(t_w).all() and np.isfinite(k_w).all()
                    and np.isfinite(c_a).all() and np.isfinite(c_b).all()):
                return None
            close_w = close[ws:]
            high_w = high[ws:]
            low_w = low[ws:]
            if recipe == 'native_ichimoku_tk_cross_v1':
                # Latest tenkan/kijun cross in the window decides; bull =
                # tenkan above kijun at D-1 after the latest cross; mirror
                # bear; a tie at D-1 is none (documented).
                diff = t_w - k_w
                last = None
                for i in range(1, lb):
                    if diff[i - 1] < 0 < diff[i]:
                        last = 'bull'
                    elif diff[i - 1] > 0 > diff[i]:
                        last = 'bear'
                if last is None or diff[-1] == 0:
                    return {'bull': False, 'bear': False, 'none': True}
                bull = last == 'bull' and diff[-1] > 0
                bear = last == 'bear' and diff[-1] < 0
                return {'bull': bull, 'bear': bear,
                        'none': not bull and not bear}
            if recipe == 'native_ichimoku_cloud_twist_v1':
                # Latest senkou A/B cross within the cloud span visible at
                # D-1 (source bars ws-26 .. len-1-26) decides; bull = A
                # above B after it; mirror bear; a tie at D-1 is none.
                d = c_a - c_b
                last = None
                for i in range(1, lb):
                    if d[i - 1] < 0 < d[i]:
                        last = 'bull'
                    elif d[i - 1] > 0 > d[i]:
                        last = 'bear'
                if last is None or d[-1] == 0:
                    return {'bull': False, 'bear': False, 'none': True}
                bull = last == 'bull' and d[-1] > 0
                bear = last == 'bear' and d[-1] < 0
                return {'bull': bull, 'bear': bear,
                        'none': not bull and not bear}
            cloud_top = np.maximum(c_a, c_b)
            cloud_bot = np.minimum(c_a, c_b)
            if recipe == 'native_ichimoku_cloud_route_v1':
                # Close vs cloud (above top / inside / below bottom) at the
                # window's first and last bar as a start->end pair.
                def _pos(i):
                    if close_w[i] > cloud_top[i]:
                        return 'above'
                    if close_w[i] < cloud_bot[i]:
                        return 'below'
                    return 'inside'

                pair = _pos(0) + '_' + _pos(lb - 1)
                out = {p0 + '_' + p1: False
                       for p0 in ('above', 'inside', 'below')
                       for p1 in ('above', 'inside', 'below')}
                out[pair] = True
                return out
            if recipe == 'native_ichimoku_time_above_v1':
                # Share of window closes above the cloud top; most >= 2/3,
                # some >= 1/3, else none (documented constants).
                share = float((close_w > cloud_top).sum(dtype=np.float64)) / lb
                return {'most': share >= 2.0 / 3.0,
                        'some': 1.0 / 3.0 <= share < 2.0 / 3.0,
                        'none': share < 1.0 / 3.0}
            if recipe == 'native_ichimoku_kijun_tests_v1':
                # A test = a window bar whose range straddles the kijun;
                # from above = support test, held when the next 3 closes
                # stay >= kijun, else broke; mirror from below = resistance
                # test. A test whose 3-bar forward window runs past D-1 is
                # unknowable and not counted (documented). The most recent
                # counted test decides; no test -> none.
                last = 'none'
                for i in range(lb):
                    if not (low_w[i] <= k_w[i] <= high_w[i]):
                        continue
                    if i + 3 > lb - 1:
                        continue
                    if close_w[i] >= k_w[i]:
                        held = all(close_w[i + j] >= k_w[i + j]
                                   for j in (1, 2, 3))
                        last = 'support_held' if held else 'broke'
                    else:
                        held = all(close_w[i + j] <= k_w[i + j]
                                   for j in (1, 2, 3))
                        last = 'resistance_held' if held else 'broke'
                out = {o: False for o in ('support_held', 'resistance_held',
                                          'broke', 'none')}
                out[last] = True
                return out
            # native_ichimoku_chikou_route_v1: chikou vs the price 26 bars
            # back, close-vs-close (documented); improving = chikou side
            # below->above across the window, mirror worsening, same = no
            # side change (a tie at either end counts as same).
            back = close[ws - off:len(candles) - off]

            def _side(i):
                if close_w[i] > back[i]:
                    return 1
                if close_w[i] < back[i]:
                    return -1
                return 0

            s0 = _side(0)
            s1 = _side(lb - 1)
            return {'improving': s0 < 0 < s1, 'worsening': s1 < 0 < s0,
                    'same': not (s0 < 0 < s1) and not (s1 < 0 < s0)}
        if recipe in ('native_donchian_time_top_v1',
                      'native_donchian_midline_cross_v1',
                      'native_donchian_failed_break_v1'):
            # Ruling part 4 #27-#29 (approved 2026-11-01): Donchian20
            # channel (prior 20 bars, current excluded; identical to
            # fail_shape #13). The HiLo_window L3 rows consume the same
            # documented channel (flagged for James in the PR comment).
            lb = int(feature['lookback'])
            if len(candles) < lb + 20:
                return None
            upper, lower = _donchian20_channel(high, low)
            wk = slice(len(candles) - lb, len(candles))
            u_w = upper[wk]
            l_w = lower[wk]
            if not (np.isfinite(u_w).all() and np.isfinite(l_w).all()):
                return None
            c_w = close[wk]
            if recipe == 'native_donchian_time_top_v1':
                # Per window bar, its close's tertile inside that bar's own
                # prior-20 channel; top third = close >= lower + 2/3 x
                # (upper - lower). Share in top third: most >= 2/3,
                # some >= 1/3, else none (documented constants).
                width = u_w - l_w
                if (width <= 0).any():
                    return None
                top = c_w >= l_w + (2.0 / 3.0) * width
                share = float(top.sum(dtype=np.float64)) / lb
                return {'most': share >= 2.0 / 3.0,
                        'some': 1.0 / 3.0 <= share < 2.0 / 3.0,
                        'none': share < 1.0 / 3.0}
            mid = (u_w + l_w) / 2.0
            if recipe == 'native_donchian_midline_cross_v1':
                # Crosses of the channel midline within the window; a cross
                # = strict side change between consecutive bars (<=0 to >0
                # up, >=0 to <0 down). Both = both directions crossed in
                # the window; up/down = only that direction crossed (the
                # last close is then necessarily on that side); none = no
                # cross (documented gap_side-convention reading of the
                # ruling's "standard both/none logic").
                diff = c_w - mid
                crossed_up = crossed_down = False
                for i in range(1, lb):
                    if diff[i - 1] <= 0 < diff[i]:
                        crossed_up = True
                    elif diff[i - 1] >= 0 > diff[i]:
                        crossed_down = True
                return {'up': crossed_up and not crossed_down,
                        'down': crossed_down and not crossed_up,
                        'both': crossed_up and crossed_down,
                        'none': not crossed_up and not crossed_down}
            # native_donchian_failed_break_v1: bull_trap = a window bar
            # printed high > prior-20 upper AND closed back inside the
            # channel; bear_trap mirror; the LATEST trap decides; the
            # ruling reads the trap as a same-bar event (documented).
            last = 'none'
            for i in range(lb):
                if high[wk][i] > u_w[i] and c_w[i] <= u_w[i]:
                    last = 'bull_trap'
                if low[wk][i] < l_w[i] and c_w[i] >= l_w[i]:
                    last = 'bear_trap'
            return {'bull_trap': last == 'bull_trap',
                    'bear_trap': last == 'bear_trap',
                    'none': last == 'none'}
        if recipe == 'native_tail_event_v1':
            # Ruling part 4 #30: ret[t] = C/C_prev - 1 over the window;
            # sigma = population std of the PRIOR 60 completed returns
            # before the window (the window is not its own reference,
            # documented). up = some window bar ret > +C304 x sigma, down =
            # some bar ret < -C304 x sigma; if both fire the largest |ret|
            # decides; none otherwise. Fewer than 60 prior returns -> NE.
            lb = int(feature['lookback'])
            mult = float(feature['sigma_mult'])
            if mult <= 0:
                return None
            if len(candles) < lb + 61:
                return None
            ret = close[1:] / close[:-1] - 1.0
            prior = ret[len(ret) - lb - 60:len(ret) - lb]
            if not np.isfinite(prior).all():
                return None
            sigma = float(prior.std(dtype=np.float64))
            w = ret[len(ret) - lb:]
            if not np.isfinite(w).all():
                return None
            if sigma <= 0:
                return None
            hi = w > mult * sigma
            lo = w < -mult * sigma
            if hi.any() and not lo.any():
                pick = 'up'
            elif lo.any() and not hi.any():
                pick = 'down'
            elif hi.any() and lo.any():
                pick = 'up' if np.abs(w[hi]).max() >= np.abs(w[lo]).max() else 'down'
            else:
                pick = 'none'
            return {'up': pick == 'up', 'down': pick == 'down',
                    'none': pick == 'none'}
        if recipe == 'native_extreme_count_v1':
            # Ruling part 4 #31 (new_highs_lows L3 only): a "new high" bar =
            # high exceeds every earlier bar in the trailing 252-bar
            # history ending at that bar (same reference as
            # follow_through #8); count such bars in the window; buckets
            # {0} | [1, C131] | [C131+1, inf) = zero | low_band | high_band
            # (cross_count naming precedent).
            lb = int(feature['lookback'])
            edge = int(feature['count_edge'])
            if edge < 1:
                return None
            if len(candles) < lb + 252:
                return None
            hist = 252
            news = []
            for t in range(len(candles) - lb, len(candles)):
                if high[t] > high[t - hist:t].max():
                    news.append(t)
            n = len(news)
            return {'zero': n == 0, 'low_band': 1 <= n <= edge,
                    'high_band': n > edge}
        if recipe in ('native_pattern_1d_mix_v1', 'native_pattern_2d_mix_v1',
                      'native_pattern_3d_seen_v1'):
            # Ruling part 4 #32 (approved 2026-11-01): strict numeric candle
            # patterns, all ratios of the bar's own range/body. Zero-range
            # bars match nothing (documented). Dominant family = the most
            # matching bars/pairs/triples; tie precedence bull > bear >
            # indecision/trend > none, first-in-listed-order inside a
            # precedence class (documented).
            lb = int(feature['lookback'])
            if len(candles) < lb:
                return None
            wk = slice(len(candles) - lb, len(candles))
            o_w = opened[wk]
            h_w = high[wk]
            l_w = low[wk]
            c_w = close[wk]
            rng = h_w - l_w
            abody = np.abs(c_w - o_w)
            if recipe == 'native_pattern_1d_mix_v1':
                if lb < 1:
                    return None
                pos = rng > 0
                counts = dict.fromkeys(
                    ('hammer', 'shooting_star', 'doji', 'spinning_top',
                     'marubozu'), 0)
                for i in range(lb):
                    if not pos[i]:
                        continue
                    b = float(abody[i])
                    up = float(h_w[i] - max(o_w[i], c_w[i]))
                    dn = float(min(o_w[i], c_w[i]) - l_w[i])
                    r = float(rng[i])
                    if b <= 0.10 * r:
                        counts['doji'] += 1
                    elif up >= 2.0 * b and dn >= 2.0 * b:
                        counts['spinning_top'] += 1
                    if dn >= 2.0 * b and up <= b:
                        counts['hammer'] += 1
                    if up >= 2.0 * b and dn <= b:
                        counts['shooting_star'] += 1
                    if b >= 0.90 * r:
                        counts['marubozu'] += 1
                order = ('hammer', 'shooting_star', 'doji', 'spinning_top',
                         'marubozu')
                best = max(order, key=lambda k: (counts[k], -order.index(k)))
                out = {k: False for k in order}
                if counts[best] > 0:
                    out[best] = True
                    out['none'] = False
                    return out
                out['none'] = True
                return out
            if recipe == 'native_pattern_2d_mix_v1':
                if lb < 2:
                    return None
                pos = rng > 0
                counts = dict.fromkeys(
                    ('bull_engulf', 'piercing', 'bull_harami',
                     'bear_engulf', 'dark_cloud', 'bear_harami'), 0)
                for i in range(1, lb):
                    if not (pos[i] and pos[i - 1]):
                        continue
                    o1, c1 = float(o_w[i - 1]), float(c_w[i - 1])
                    o2, c2 = float(o_w[i]), float(c_w[i])
                    b1, b2 = abs(c1 - o1), abs(c2 - o2)
                    l1, h1 = float(l_w[i - 1]), float(h_w[i - 1])
                    if b1 > 0 and c1 < o1 and c2 > o2 and o2 <= c1 and c2 >= o1:
                        counts['bull_engulf'] += 1
                    if b1 > 0 and c1 > o1 and c2 < o2 and o2 >= c1 and c2 <= o1:
                        counts['bear_engulf'] += 1
                    if b1 >= 2.0 * b2:
                        lo1, hi1 = min(o1, c1), max(o1, c1)
                        if min(o2, c2) > lo1 and max(o2, c2) < hi1:
                            if c1 > o1:
                                counts['bull_harami'] += 1
                            elif c1 < o1:
                                counts['bear_harami'] += 1
                    mid1 = (o1 + c1) / 2.0
                    if c1 < o1 and o2 < l1 and c2 > mid1 and c2 < o1:
                        counts['piercing'] += 1
                    if c1 > o1 and o2 > h1 and c2 < mid1 and c2 > o1:
                        counts['dark_cloud'] += 1
                order = ('bull_engulf', 'piercing', 'bull_harami',
                         'bear_engulf', 'dark_cloud', 'bear_harami')
                best = max(order, key=lambda k: (counts[k], -order.index(k)))
                out = {k: False for k in order}
                if counts[best] > 0:
                    out[best] = True
                    out['none'] = False
                    return out
                out['none'] = True
                return out
            # native_pattern_3d_seen_v1: matched at the LAST bar of the
            # triple; position = that bar vs the window midpoint (early =
            # first half, documented). Morning/evening star read the median
            # |body| of the window as the bar-1 size reference.
            if lb < 3:
                return None
            pos = rng > 0
            med_body = float(np.median(abody))
            mid_idx = lb / 2.0
            counts = dict.fromkeys(
                ('tws', 'morning_star', 'tbc', 'evening_star'), 0)
            last_at = dict.fromkeys(
                ('tws', 'morning_star', 'tbc', 'evening_star'), -1)
            for i in range(2, lb):
                if not (pos[i] and pos[i - 1] and pos[i - 2]):
                    continue
                bodies = [float(c_w[j] - o_w[j]) for j in (i - 2, i - 1, i)]
                o1, c1 = float(o_w[i - 2]), float(c_w[i - 2])
                o2, c2 = float(o_w[i - 1]), float(c_w[i - 1])
                o3, c3 = float(o_w[i]), float(c_w[i])
                b1 = abs(bodies[0])
                if (bodies[0] > 0 and bodies[1] > 0 and bodies[2] > 0
                        and c_w[i - 1] > c_w[i - 2] and c3 > c_w[i - 1]
                        and min(o1, c1) <= o2 <= max(o1, c1)
                        and min(o2, c2) <= o3 <= max(o2, c2)):
                    counts['tws'] += 1
                    last_at['tws'] = i
                if (bodies[0] < 0 and bodies[1] < 0 and bodies[2] < 0
                        and c_w[i - 1] < c_w[i - 2] and c3 < c_w[i - 1]
                        and min(o1, c1) <= o2 <= max(o1, c1)
                        and min(o2, c2) <= o3 <= max(o2, c2)):
                    counts['tbc'] += 1
                    last_at['tbc'] = i
                if (bodies[0] < 0 and b1 >= med_body
                        and abs(bodies[1]) <= 0.5 * b1 and o2 < c1
                        and bodies[2] > 0 and c3 > (o1 + c1) / 2.0):
                    counts['morning_star'] += 1
                    last_at['morning_star'] = i
                if (bodies[0] > 0 and b1 >= med_body
                        and abs(bodies[1]) <= 0.5 * b1 and o2 > c1
                        and bodies[2] < 0 and c3 < (o1 + c1) / 2.0):
                    counts['evening_star'] += 1
                    last_at['evening_star'] = i
            order = ('tws', 'morning_star', 'tbc', 'evening_star')
            best = max(order, key=lambda k: (counts[k], -order.index(k)))
            out = {k + '_' + side: False
                   for k in ('three_white_soldiers', 'morning_star',
                             'three_black_crows', 'evening_star')
                   for side in ('early', 'late')}
            out['none'] = False
            if counts[best] > 0:
                name = {'tws': 'three_white_soldiers',
                        'morning_star': 'morning_star',
                        'tbc': 'three_black_crows',
                        'evening_star': 'evening_star'}[best]
                # position reads the LAST occurrence of the dominant
                # pattern (most recent decides, documented precedent);
                # early = last bar before the window midpoint
                side = ('early' if last_at[best] < mid_idx else 'late')
                out[name + '_' + side] = True
                return out
            out['none'] = True
            return out
        if recipe == 'native_close_location_route_v1':
            # Ruling part 4 #33: location = (C-L)/(H-L); zero-range bars
            # excluded (documented; all-zero-range -> NE). mostly-class:
            # share of near_high bars > 1/2 -> near_high, share of
            # near_low > 1/2 -> near_low, else mixed. route: mean location
            # second half minus first half: improving > +0.10, worsening
            # < -0.10, else steady (documented 0.10).
            lb = int(feature['lookback'])
            if lb < 2:
                return None
            wk = slice(len(candles) - lb, len(candles))
            h_w = high[wk]
            l_w = low[wk]
            c_w = close[wk]
            rng = h_w - l_w
            pos = rng > 0
            if not pos.any():
                return None
            loc = np.where(pos, (c_w - l_w) / np.where(pos, rng, 1.0), 0.0)
            n_pos = float(pos.sum())
            nh = float(((loc >= 2.0 / 3.0) & pos).sum()) / n_pos
            nl = float(((loc <= 1.0 / 3.0) & pos).sum()) / n_pos
            if nh > 0.5:
                cls = 'near_high'
            elif nl > 0.5:
                cls = 'near_low'
            else:
                cls = 'mixed'
            half = lb // 2
            if half < 1 or lb - half < 1:
                return None
            if not pos[:half].any() or not pos[half:].any():
                return None  # a half with only zero-range bars has no location
            m1 = float(loc[:half][pos[:half]].mean(dtype=np.float64))
            m2 = float(loc[half:][pos[half:]].mean(dtype=np.float64))
            d = m2 - m1
            route = ('improving' if d > 0.10
                     else 'worsening' if d < -0.10 else 'steady')
            key = cls + '_' + route
            out = {c0 + '_' + r0: False
                   for c0 in ('near_high', 'near_low', 'mixed')
                   for r0 in ('improving', 'worsening', 'steady')}
            out[key] = True
            return out
        if recipe == 'native_size_vs_chart_v1':
            # Ruling part 4 #34: mean |body| window vs mean |body| prior
            # 252 completed bars (documented "all prior history"
            # convention); larger > S_ratio_band_1p25 x, smaller < 1/band
            # (mirror), else similar. Warmup 252 -> NE.
            lb = int(feature['lookback'])
            band = float(feature['ratio_band'])
            if band < 1.0:
                return None
            if len(candles) < lb + 252:
                return None
            abody = np.abs(close - opened)
            w_mean = float(abody[-lb:].mean(dtype=np.float64))
            p_mean = float(abody[-lb - 252:-lb].mean(dtype=np.float64))
            if not (np.isfinite(w_mean) and np.isfinite(p_mean)) or p_mean <= 0:
                return None
            return {'larger': w_mean > band * p_mean,
                    'similar': w_mean <= band * p_mean
                    and w_mean >= p_mean / band,
                    'smaller': w_mean < p_mean / band}
        if recipe == 'native_run_unusual_v1':
            # Ruling part 4 #35: longest same-colour body run in the window
            # vs the run-length distribution of the prior 252 bars (every
            # completed run plus the current open run as observed - the
            # union is simply all runs in the block, documented). unusual
            # when the window longest run is strictly above the 90th
            # percentile of that distribution (linear interpolation,
            # documented). Zero-body bars break runs (documented). Warmup
            # 252 -> NE.
            lb = int(feature['lookback'])
            if len(candles) < lb + 252:
                return None
            b = close - opened

            def _run_lengths(block):
                out = []
                cur = 0
                cur_sign = 0
                for x in block:
                    s = 1 if x > 0 else -1 if x < 0 else 0
                    if s == 0:
                        if cur:
                            out.append(cur)
                        cur = 0
                        cur_sign = 0
                    elif s == cur_sign:
                        cur += 1
                    else:
                        if cur:
                            out.append(cur)
                        cur = 1
                        cur_sign = s
                if cur:
                    out.append(cur)
                return out

            dist = _run_lengths(b[-lb - 252:-lb])
            if not dist:
                return None
            longest = max(_run_lengths(b[-lb:]), default=0)
            p90 = float(np.percentile(np.asarray(dist, dtype=np.float64), 90))
            return {'unusual': longest > p90, 'typical': longest <= p90}
        if recipe == 'native_gap_given_back_v1':
            # Ruling part 4 #36 (follows gap core #6): the latest gap bar in
            # the window decides (gap-up: open[t] > high[t-1]; gap-down
            # mirror; the parenthetical "open-gap definition" refers to the
            # strict gap definition, not the open state - documented, since
            # an open gap-up can never be given_back). Classify C[D-1]
            # against the pre-gap extreme and the gap open:
            # gap-up: held = C >= open[t], given_back = C <= high[t-1],
            # partial = in between (gap-down mirrored arithmetic).
            lb = int(feature['lookback'])
            if len(candles) < lb + 1:
                return None
            wk = slice(len(candles) - lb, len(candles))
            o_w = opened[wk]
            h_w = high[wk]
            l_w = low[wk]
            c_last = float(close[-1])
            latest = None
            for i in range(lb):
                t = len(candles) - lb + i
                if o_w[i] > high[t - 1]:
                    latest = ('up', float(high[t - 1]), float(o_w[i]))
                elif o_w[i] < low[t - 1]:
                    latest = ('down', float(low[t - 1]), float(o_w[i]))
            out = {k: False for k in
                   ('up_held', 'up_partial', 'up_given_back',
                    'down_held', 'down_partial', 'down_given_back', 'none')}
            if latest is None:
                out['none'] = True
                return out
            side, edge, gopen = latest
            if side == 'up':
                if c_last >= gopen:
                    out['up_held'] = True
                elif c_last <= edge:
                    out['up_given_back'] = True
                else:
                    out['up_partial'] = True
            else:
                if c_last <= gopen:
                    out['down_held'] = True
                elif c_last >= edge:
                    out['down_given_back'] = True
                else:
                    out['down_partial'] = True
            return out
        if recipe == 'native_cross_round_v1':
            # Ruling part 4 #37 (magnet level convention #7): levels
            # {$1,$5,$10,$50,$100} plus {$0.10,$0.50} when C[D-1] < $1.
            # Cross-up at t = C[t] >= level > C[t-1]; mirror down; the
            # latest cross in the window decides; none = no cross. Up and
            # down cannot fire on the same bar (documented).
            lb = int(feature['lookback'])
            if len(candles) < lb + 1:
                return None
            levels = [1.0, 5.0, 10.0, 50.0, 100.0]
            if close[-1] < 1.0:
                levels += [0.10, 0.50]
            last = 'none'
            for t in range(len(candles) - lb, len(candles)):
                c0 = float(close[t - 1])
                c1 = float(close[t])
                for lv in levels:
                    if c1 >= lv > c0:
                        last = 'up'
                    elif c1 < lv <= c0:
                        last = 'down'
            return {'up': last == 'up', 'down': last == 'down',
                    'none': last == 'none'}
        if recipe == 'native_touch_order_v1':
            # Ruling part 4 #38: rising MA = MA[D-1] > MA 5 bars earlier
            # (documented k=5); falling mirror. A touch = a window bar
            # whose range straddles the MA. Rising: first_held when the
            # FIRST touch held (next 3 closes >= MA); else later_held when
            # the LATEST touch held; else broke. Falling mirror with
            # rejected = next 3 closes <= MA and reclaimed as the else
            # bucket (latest touch not rejected; documented). A touch with
            # fewer than 3 forward closes is unknowable and not counted
            # (kijun_tests precedent). No counted touch, or the MA neither
            # rising nor falling -> none.
            lb = int(feature['lookback'])
            import talib
            period = int(feature['ma_period'])
            kind = feature['ma_kind']
            if kind not in ('SMA', 'EMA'):
                raise NotImplementedError('unregistered moving average: ' + kind)
            if len(candles) < lb + period:
                return None
            ma = getattr(talib, kind)(np.asarray(close, dtype=np.float64),
                                      timeperiod=period)
            wk = slice(len(candles) - lb, len(candles))
            ma_w = ma[wk]
            if not np.isfinite(ma_w).all():
                return None
            if ma[-1] == ma[-6]:
                trend = 0
            else:
                trend = 1 if ma[-1] > ma[-6] else -1
            if trend == 0:
                return {'rising_first_held': False, 'rising_later_held': False,
                        'rising_broke': False, 'falling_first_rejected': False,
                        'falling_later_rejected': False,
                        'falling_reclaimed': False, 'none': True}
            c_w = close[wk]
            h_w = high[wk]
            l_w = low[wk]
            touches = []
            for i in range(lb):
                if l_w[i] <= ma_w[i] <= h_w[i]:
                    if i + 3 > lb - 1:
                        continue  # unknowable forward closes (documented)
                    if trend == 1:
                        ok = all(c_w[i + j] >= ma_w[i + j] for j in (1, 2, 3))
                    else:
                        ok = all(c_w[i + j] <= ma_w[i + j] for j in (1, 2, 3))
                    touches.append(ok)
            out = {'rising_first_held': False, 'rising_later_held': False,
                   'rising_broke': False, 'falling_first_rejected': False,
                   'falling_later_rejected': False,
                   'falling_reclaimed': False, 'none': False}
            if not touches:
                out['none'] = True
                return out
            first_ok = touches[0]
            last_ok = touches[-1]
            if trend == 1:
                if first_ok:
                    out['rising_first_held'] = True
                elif last_ok:
                    out['rising_later_held'] = True
                else:
                    out['rising_broke'] = True
            else:
                if not first_ok:
                    out['falling_first_rejected'] = True
                elif not last_ok:
                    out['falling_later_rejected'] = True
                else:
                    out['falling_reclaimed'] = True
            return out
        if recipe == 'native_days_since_partial_flip_v1':
            # Ruling part 4 #39: stack state = count of adjacent bull-order
            # pairs among SMA10/20/50/200 (0-3) computed per bar on the
            # fetched stream (200-bar SMA200 seed warmup). Age = bars since
            # the most recent state change in the computable stream (from
            # the first fully-seeded bar). Buckets: < age_recent -> lt5,
            # <= age_old -> b5_20, else gt20. none = the stack never changed
            # state in the entire computable stream (documented; the warmup
            # region itself is not a state change by definition).
            import talib
            lb = int(feature['lookback'])
            recent = int(feature['age_recent'])
            old = int(feature['age_old'])
            ma10 = talib.SMA(close, timeperiod=10)
            ma20 = talib.SMA(close, timeperiod=20)
            ma50 = talib.SMA(close, timeperiod=50)
            ma200 = talib.SMA(close, timeperiod=200)
            seeded = np.isfinite(ma10) & np.isfinite(ma20) & np.isfinite(ma50) & np.isfinite(ma200)
            first = int(np.argmax(seeded)) if seeded.any() else len(close)
            if len(close) - first < lb:
                return None  # window not fully computable
            states = ((ma10 > ma20).astype(int) + (ma20 > ma50).astype(int)
                      + (ma50 > ma200).astype(int))
            stream = states[first:]
            changes = np.nonzero(np.diff(stream) != 0)[0]
            age = (len(stream) - 1) - changes[-1] if changes.size else None
            out = {'lt5': False, 'b5_20': False, 'gt20': False, 'none': False}
            if age is None:
                out['none'] = True
            elif age < recent:
                out['lt5'] = True
            elif age <= old:
                out['b5_20'] = True
            else:
                out['gt20'] = True
            return out
        if recipe == 'native_rejection_v1':
            # Ruling part 4 #40 (52w_range rows only; the round_numbers L3
            # rows stay honestly unbound - flagged for James). touched =
            # some bar in the window reached >= the max high of the trailing
            # C215 bars (window included; touch bar = the FIRST bar hitting
            # that reference, documented). fell = C[D-1] <= touch high -
            # break_atr x ATR14 (ATR at D-1). yes = touched AND fell; no
            # otherwise - a no-touch is a well-defined NO here ("was there
            # a rejection"), documented. Warmup = hist_bars + ATR14 seed.
            lb = int(feature['lookback'])
            hist = int(feature['hist_bars'])
            batr = float(feature['break_atr'])
            if len(candles) < lb + hist + 14:
                return None
            ref = float(np.max(high[-(lb + hist):]))
            wk = slice(len(candles) - lb, len(candles))
            touch_idx = None
            for i in range(len(candles) - lb - hist, len(candles)):
                if high[i] >= ref:
                    touch_idx = i
                    break
            fell = False
            if touch_idx is not None:
                atr = _native_atr_series(high, low, close)
                if not np.isfinite(atr[-1]) or atr[-1] <= 0:
                    return None
                fell = float(close[-1]) <= float(high[touch_idx]) - batr * float(atr[-1])
            return {'yes': touch_idx is not None and fell,
                    'no': touch_idx is None or not fell}
        if recipe == 'native_current_level_touches_v1':
            # Ruling part 4 #41: level = C[D-1]; tolerance =
            # S_retest_tol_atr x ATR14 (matches the question's own "+-0.5
            # ATR" text; the C266 ATR dial is declared-but-unmapped,
            # flagged). A touch = a window bar whose range comes within tol
            # of the level (high >= level - tol AND low <= level + tol).
            # Fate of each touch: within the next C267 bars a close beyond
            # level + tol = broke_up, beyond level - tol = broke_down, else
            # held. Touches whose fate window would run past the last
            # fetched bar are unknowable and not counted (kijun_tests
            # precedent); if no counted touch remains -> NOT_EVALUABLE.
            # Any break -> the LATEST touch's break direction wins; else the
            # held bucket by touch count (<= C264 -> 1-2, else 3+). C265 is
            # declared-but-unmapped (flagged). none = no touch at all.
            lb = int(feature['lookback'])
            tol_atr = float(feature['retest_tol'])
            fate_bars = int(feature['fate_bars'])
            count_edge = int(feature['count_edge'])
            if len(candles) < lb + 15:
                return None
            atr = _native_atr_series(high, low, close)
            if not np.isfinite(atr[-1]) or atr[-1] <= 0:
                return None
            level = float(close[-1])
            tol = tol_atr * float(atr[-1])
            wk = slice(len(candles) - lb, len(candles))
            touches = []  # (index, fate) for touches with knowable fate
            for i in range(wk.start, wk.stop):
                if high[i] >= level - tol and low[i] <= level + tol:
                    fate = 'held'
                    decidable = True
                    for j in range(i + 1, min(i + 1 + fate_bars, len(candles))):
                        if close[j] > level + tol:
                            fate = 'broke_up'
                            break
                        if close[j] < level - tol:
                            fate = 'broke_down'
                            break
                    else:
                        # no break: either the fate window completed with
                        # no close beyond tolerance (held) or it was
                        # truncated at the stream end (unknowable)
                        decidable = (i + fate_bars <= len(candles) - 1)
                    if decidable:
                        touches.append((i, fate))
            out = {k: False for k in
                   ('none', '1-2_held', '3+_held', 'broke_up_after_1-2',
                    'broke_up_after_3+', 'broke_down_after_1-2',
                    'broke_down_after_3+')}
            if not touches:
                # distinguish "no touch in window" (well-defined none) from
                # "touches existed but all unknowable" (NOT_EVALUABLE)
                any_touch = any(high[i] >= level - tol and low[i] <= level + tol
                                for i in range(wk.start, wk.stop))
                if any_touch:
                    return None
                out['none'] = True
                return out
            n = len(touches)
            suffix = '1-2' if n <= count_edge else '3+'
            broke = [f for _, f in touches if f != 'held']
            if broke:
                out[f'{broke[-1]}_after_{suffix}'] = True
            else:
                out[f'{suffix}_held'] = True
            return out
        if recipe == 'native_wick_evolution_v1':
            # Ruling part 4 #42: segment = last C024 window bars (needs
            # segment <= lb). lower_wicks_longer_near_low = window low index
            # inside the segment AND mean lower wick of the segment's last
            # half > 1.25 x its first half (documented 1.25); upper mirror.
            # bodies_shrinking_near_extreme = window extreme (high or low)
            # inside the segment AND mean |body| last half < 0.8 x first
            # half. Precedence in listed order; else none. A zero
            # first-half mean makes that ratio test unsatisfied (falls
            # through, documented) - none is a well-defined answer here.
            lb = int(feature['lookback'])
            seg = int(feature['segment_bars'])
            if seg < 4 or seg > lb:
                return None
            wk = slice(len(candles) - lb, len(candles))
            h_w = high[wk]
            l_w = low[wk]
            o_w = opened[wk]
            c_w = close[wk]
            body_w = np.abs(c_w - o_w)
            lower_w = np.minimum(o_w, c_w) - l_w
            upper_w = h_w - np.maximum(o_w, c_w)
            i_low = int(np.argmin(l_w))
            i_high = int(np.argmax(h_w))
            s0 = lb - seg  # segment start within the window
            half = seg // 2
            seg_lower_first = float(lower_w[s0:s0 + half].mean(dtype=np.float64))
            seg_lower_last = float(lower_w[s0 + half:s0 + seg].mean(dtype=np.float64))
            seg_upper_first = float(upper_w[s0:s0 + half].mean(dtype=np.float64))
            seg_upper_last = float(upper_w[s0 + half:s0 + seg].mean(dtype=np.float64))
            seg_body_first = float(body_w[s0:s0 + half].mean(dtype=np.float64))
            seg_body_last = float(body_w[s0 + half:s0 + seg].mean(dtype=np.float64))
            out = {'lower_wicks_longer_near_low': False,
                   'upper_wicks_longer_near_high': False,
                   'bodies_shrinking_near_extreme': False, 'none': False}
            if i_low >= s0 and seg_lower_first > 0 and seg_lower_last > 1.25 * seg_lower_first:
                out['lower_wicks_longer_near_low'] = True
            elif i_high >= s0 and seg_upper_first > 0 and seg_upper_last > 1.25 * seg_upper_first:
                out['upper_wicks_longer_near_high'] = True
            elif ((i_high >= s0 or i_low >= s0) and seg_body_first > 0
                    and seg_body_last < 0.8 * seg_body_first):
                out['bodies_shrinking_near_extreme'] = True
            else:
                out['none'] = True
            return out
        if recipe == 'native_full_stack_streak_v1':
            # Longest run of consecutive WINDOW bars in full bull order
            # (close > SMA10 > SMA20 > SMA50 > SMA200, all strict) and in
            # full bear order (mirrored). Bucket edges are the four baked
            # scalar dials, read as contiguous ranges {0} | [1, e1] |
            # [e_lo, e_hi] | [e2, inf); a non-contiguous OAT pairing
            # (e_lo != e1+1 or e2 != e_hi+1) -> NOT_EVALUABLE.
            lb = int(feature['lookback'])
            e1 = int(feature['streak_low_edge'])
            e_lo = int(feature['streak_mid_lo'])
            e_hi = int(feature['streak_mid_hi'])
            e2 = int(feature['streak_high_edge'])
            if e_lo != e1 + 1 or e2 != e_hi + 1:
                return None
            mas = {}
            for p in (10, 20, 50, 200):
                mas[p] = _ma_series(dict(feature, ma_kind='SMA', ma_period=str(p)),
                                    close)
            if any(mas[p] is None for p in mas) or len(mas[200]) < lb:
                return None
            idx = np.arange(199, len(close))[-lb:]
            aligned = {p: mas[p][idx - p + 1] for p in (10, 20, 50, 200)}
            if not all(np.isfinite(a).all() for a in aligned.values()):
                return None
            c = close[idx]
            bull = ((c > aligned[10]) & (aligned[10] > aligned[20])
                    & (aligned[20] > aligned[50]) & (aligned[50] > aligned[200]))
            bear = ((c < aligned[10]) & (aligned[10] < aligned[20])
                    & (aligned[20] < aligned[50]) & (aligned[50] < aligned[200]))

            def _longest_run(mask):
                best = cur = 0
                for v in mask:
                    cur = cur + 1 if v else 0
                    best = max(best, cur)
                return best

            def _bucket(s):
                if s == 0:
                    return 0
                if s <= e1:
                    return 1
                if s <= e_hi:
                    return 2
                return 3

            names = ('zero', 'low', 'mid', 'high')
            out = {}
            for direction, mask in (('bull', bull), ('bear', bear)):
                code = _bucket(_longest_run(mask))
                for i, name in enumerate(names):
                    out[direction + '_' + name] = code == i
            return out
        if recipe == 'native_ma30_side_streak_v1':
            # Current run of closes above (bull) or below (bear) SMA30 at the
            # window end, bucketed by the two baked scalar edges, crossed with
            # record = current run strictly longer than the longest above/below
            # run in the baked prior history. The current run may extend into
            # the prior bars (it is "as of D-1"); a last close exactly on the
            # SMA30, or fewer prior bars than the baked history, ->
            # NOT_EVALUABLE.
            lb = int(feature['lookback'])
            hist = int(feature['long_history_bars'])
            e1 = int(feature['streak_short_edge'])
            e2 = int(feature['streak_long_edge'])
            ma = _ma_series(dict(feature, ma_kind='SMA', ma_period='30'), close)
            if ma is None or len(ma) < hist + lb:
                return None
            # The current run can extend into earlier supplied history. Only
            # its record comparator is limited to the baked H prior bars.
            aligned = ma
            c = close[29:]
            if not np.isfinite(aligned).all():
                return None
            side = c > aligned                 # True = above, False = below
            if c[-1] == aligned[-1]:
                return None
            above = bool(c[-1] > aligned[-1])
            run = 0
            for v in reversed(side):
                if bool(v) == above:
                    run += 1
                else:
                    break
            prior = side[-(hist + lb):-lb]
            best = cur = 0
            for v in prior:
                if v:
                    cur += 1
                    best = max(best, cur)
                else:
                    cur = 0
            cur = 0
            for v in prior:
                if not v:
                    cur += 1
                    best = max(best, cur)
                else:
                    cur = 0
            record = run > best
            if run < e1:
                band = 'short'
            elif run <= e2:
                band = 'mid'
            else:
                band = 'long'
            key = ('above' if above else 'below') + '_' + band + (
                '_record' if record else '_not')
            outcomes = tuple(s + '_' + b + r for s in ('above', 'below')
                             for b in ('short', 'mid', 'long')
                             for r in ('_record', '_not'))
            return {o: o == key for o in outcomes}
        if recipe == 'native_osc_swing_speed_v1':
            # Latest COMPLETE cross-zone swing of the L3 oscillator inside the
            # window: bear = a bar >= zone_high with a LATER bar <= zone_low
            # (bull mirrored). Take the latest ending touch j, then the latest
            # starting touch i before j; swing length = j - i (0 = same-bar
            # round trip). The three baked scalar dials read as contiguous
            # ranges: <=e1 short | [e_lo,e_hi] mid | >e_hi long, requiring
            # e_lo == e1+1 (a non-contiguous OAT pairing -> NOT_EVALUABLE);
            # no complete swing in the window -> none. Both directions are
            # measured independently and may both fire.
            lb = int(feature['lookback'])
            e1 = int(feature['swing_low_edge'])
            e_lo = int(feature['swing_mid_lo'])
            e_hi = int(feature['swing_mid_hi'])
            if e_lo != e1 + 1:
                return None
            osc = _osc_series(feature, close, high, low)
            if osc is None:
                return None
            series, _line, known = osc
            if len(series) < lb or not known[-lb:].all():
                return None
            win = series[-lb:]
            zh = float(feature['zone_high'])
            zl = float(feature['zone_low'])
            n = len(win)
            out = {}
            for direction, start_cond, end_cond in (
                    ('bear', lambda v: v >= zh, lambda v: v <= zl),
                    ('bull', lambda v: v <= zl, lambda v: v >= zh)):
                length = None
                ends = [j for j in range(n) if end_cond(win[j])]
                if ends:
                    j = ends[-1]
                    starts = [i for i in range(j) if start_cond(win[i])]
                    if starts:
                        length = j - starts[-1]
                if length is None:
                    band = 'none'
                elif length <= e1:
                    band = 'short'
                elif length <= e_hi:
                    band = 'mid'
                else:
                    band = 'long'
                for b in ('short', 'mid', 'long', 'none'):
                    out[direction + '_' + b] = band == b
            return out
        if recipe == 'native_volume_dominance_flip_v1':
            # Window split in half; a side is up-dominant when up-bar volume
            # strictly exceeds down-bar volume. to_up = early not up-dominant
            # and late up-dominant; to_down = mirror; none = same dominance
            # on both halves (incl. neither side dominant).
            vol = _nonnegative([b.volume for b in candles], 'native volume')
            if vol is None:
                return None
            n = len(candles)
            half = n // 2
            if half < 1 or n - half < 1:
                return None

            def up_dom(seg):
                b = close[seg] - opened[seg]
                up = float(vol[seg][b > 0].sum(dtype=np.float64))
                down = float(vol[seg][b < 0].sum(dtype=np.float64))
                return up > down

            early = up_dom(slice(0, half))
            late = up_dom(slice(half, n))
            return {'to_up': bool(not early and late),
                    'to_down': bool(early and not late),
                    'none': bool(early == late)}
        if recipe == 'native_segment_volume_compare_v1':
            # Window split at its first lowest close (decline into the pivot
            # vs rally out of it; the pivot bar counts on both sides).
            # Ratio = mean rally volume / mean decline volume (mirror band).
            vol = _nonnegative([b.volume for b in candles], 'native volume')
            if vol is None:
                return None
            lb = int(feature['lookback'])
            if len(candles) < lb:
                return None
            win_close = close[-lb:]
            win_vol = vol[-lb:]
            decline, rally = _split_segments(win_close)
            d = float(win_vol[decline].mean(dtype=np.float64))
            r = float(win_vol[rally].mean(dtype=np.float64))
            if d == 0:
                if r == 0:
                    return None      # both legs zero volume: 0/0 undefined
                return math.inf      # KNOWN signed infinity per ratio rule
            return r / d
        if recipe == 'native_segment_return_compare_v1':
            # Leg magnitudes around the first lowest close, both >= 0 because
            # the pivot is the window minimum. Ratio = rally magnitude /
            # decline magnitude (mirror band).
            lb = int(feature['lookback'])
            if len(candles) < lb:
                return None
            win_close = close[-lb:]
            decline, rally = _split_segments(win_close)
            k = decline.stop - 1
            d_mag = float(win_close[0] / win_close[k] - 1.0)
            r_mag = float(win_close[-1] / win_close[k] - 1.0)
            if d_mag == 0:
                if r_mag == 0:
                    return None      # perfectly flat window: 0/0 undefined
                return math.inf      # rally out of a zero decline: KNOWN infinity
            return r_mag / d_mag
        if recipe == 'native_segment_atr_compare_v1':
            # Mean ATR14 of the rally leg vs the decline leg around the first
            # lowest close, as a SIGNED percent expansion:
            #   (mean_rally_atr14 / mean_decline_atr14 - 1) * 100
            # Additive +/-pct band (no mirror). Initialize the registered
            # native ATR14 over supplied history, then read only the window.
            lb = int(feature['lookback'])
            n = len(candles)
            if n < lb + 14:
                return None
            win_atr = _native_atr_series(high, low, close)[-lb:]
            if np.isnan(win_atr).any():
                return None
            win_close = close[n - lb:]
            decline, rally = _split_segments(win_close)
            d = float(win_atr[decline].mean(dtype=np.float64))
            r = float(win_atr[rally].mean(dtype=np.float64))
            if d == 0:
                if r == 0:
                    return None      # both legs zero range: 0/0 undefined
                return math.inf      # expansion out of zero: KNOWN infinity
            return (r / d - 1.0) * 100.0
        if recipe == 'native_absorption_day_v1':
            # Latest absorption day in the window (dial definitions): RVOL >
            # S_vol_spike_mult (volume vs the 50-bar median ending at the
            # bar, the registered "RVOL" rule) while the bar's move is tiny:
            # |C/Cprev-1| < C039 * ATR14/Cprev (both on the prev-close
            # basis). Direction: close C041 bars before the day strictly
            # above the day's close = after_decline (mirror after_rise);
            # exact equality classifies nothing (documented: a flat lookback
            # is neither a decline nor a rise) and the day is skipped; if no
            # strictly classifiable day exists -> none. Age = window-end
            # bars since the day: <=recent / (recent,old] / >old.
            lb = int(feature['lookback'])
            vol = _nonnegative([b.volume for b in candles[-(lb + 49):]], 'native volume')
            if vol is None:
                return None
            n = len(candles)
            if n < lb + 49:
                return None
            prev_close = np.concatenate(([close[0]], close[:-1]))
            w0 = n - lb
            win_vol = vol[-lb:]
            win_med = np.array([np.median(vol[i - 49:i + 1]) for i in range(49, len(vol))])
            win_atr = _native_atr_series(high, low, close)[-lb:]
            if np.isnan(win_atr).any():
                return None
            win_prev = prev_close[w0:]
            win_c = close[w0:]
            mult = float(feature['spike_mult'])
            frac = float(feature['atr_frac'])
            day = ((win_med > 0) & (win_vol > mult * win_med)
                   & (np.abs(win_c / win_prev - 1.0) < frac * win_atr / win_prev))
            idxs = np.nonzero(day)[0]
            out = {o: False for o in tuple(
                d + '_' + a for d in ('after_decline', 'after_rise')
                for a in ('ageR', 'ageM', 'ageO')) + ('none',)}
            picked = None
            for j in reversed(idxs):
                k = w0 + j - int(feature['dir_lookback'])
                if close[k] > win_c[j]:
                    picked = (j, 'after_decline')
                    break
                if close[k] < win_c[j]:
                    picked = (j, 'after_rise')
                    break
            if picked is None:
                out['none'] = True
                return out
            j, direction = picked
            age = lb - 1 - j
            recent = int(feature['age_recent'])
            old = int(feature['age_old'])
            band = 'ageR' if age <= recent else 'ageM' if age <= old else 'ageO'
            out[direction + '_' + band] = True
            return out
        if recipe == 'native_capitulation_bar_v1':
            # Latest capitulation bar (range > S_shock_atr*ATR14, RVOL >
            # S_vol_spike_mult, close in the outer C156% of its range) else
            # latest blow-off bar (mirror, close in the top C156%), else
            # none. Crossed with: age (<recent / <=old / else, "age<5,5-20,
            # >20" style), size (range/ATR14 <= C160 -> sizeS, else sizeL),
            # record volume (bar volume >= every window bar's volume;
            # documented interpretation of "record"), and close shape:
            # long_reversal_wick = reversal-side wick >= 2x body AND >=
            # 0.5*ATR14 (documented thresholds); else close_near_far_end =
            # close in the outer C156/2% (i.e. the middle of the qualifying
            # zone counts as close_mid); else close_mid.
            lb = int(feature['lookback'])
            vol = _nonnegative([b.volume for b in candles[-(lb + 49):]], 'native volume')
            if vol is None:
                return None
            n = len(candles)
            if n < lb + 49:
                return None
            w0 = n - lb
            win_vol = vol[-lb:]
            win_med = np.array([np.median(vol[i - 49:i + 1]) for i in range(49, len(vol))])
            win_atr = _native_atr_series(high, low, close)[-lb:]
            if np.isnan(win_atr).any():
                return None
            win_o = opened[w0:]
            win_h = high[w0:]
            win_l = low[w0:]
            win_c = close[w0:]
            mult = float(feature['spike_mult'])
            shock = float(feature['shock_atr'])
            pct = float(feature['close_pct']) / 100.0
            big = float(feature['big_atr'])
            recent = int(feature['age_recent'])
            old = int(feature['age_old'])
            rng = win_h - win_l
            valid = (win_med > 0) & (rng > shock * win_atr) & (win_vol > mult * win_med)
            with np.errstate(all='ignore'):
                loc = np.where(rng > 0, (win_c - win_l) / rng, 0.5)
            caps = np.nonzero(valid & (loc <= pct))[0]
            blows = np.nonzero(valid & (loc >= 1.0 - pct))[0]
            t = None
            direction = None
            if caps.size:
                t = int(caps[-1])
                direction = 'capitulation'
            elif blows.size:
                t = int(blows[-1])
                direction = 'blowoff'
            out = {o: False for o in tuple(
                d + '_age' + b + '_' + s + '_' + r + '_' + sh
                for d in ('capitulation', 'blowoff')
                for b in ('R', 'M', 'O')
                for s in ('sizeS', 'sizeL')
                for r in ('recY', 'recN')
                for sh in ('end', 'mid', 'wk')) + ('none',)}
            if t is None:
                out['none'] = True
                return out
            age = lb - 1 - t
            band = 'R' if age < recent else 'M' if age <= old else 'O'
            size = 'sizeS' if rng[t] <= big * win_atr[t] else 'sizeL'
            rec = 'recY' if win_vol[t] >= win_vol.max() else 'recN'
            wick = (win_c[t] - win_l[t]) if direction == 'capitulation' else (
                win_h[t] - win_c[t])
            body = abs(win_c[t] - win_o[t])
            if wick >= 2.0 * body and wick >= 0.5 * win_atr[t]:
                shape = 'wk'
            elif (direction == 'capitulation' and loc[t] <= pct / 2.0) or (
                    direction == 'blowoff' and loc[t] >= 1.0 - pct / 2.0):
                shape = 'end'
            else:
                shape = 'mid'
            out[direction + '_age' + band + '_' + size + '_' + rec + '_' + shape] = True
            return out
        if recipe == 'native_hl_base_breakout_v1':
            # Higher-low base breakout (mirror lower-high top breakdown):
            # strict swing pivots (min/max of +-k window bars, k =
            # max(S_pivot_k_min, N//S_pivot_k_divisor)); scan consecutive
            # pivot-low pairs from the latest, first pair with a higher
            # second low whose later first bar closes above EVERY earlier
            # window high = breakout (window-high reading, breakout bar
            # excluded from its own max; documented). Bars HL->breakout
            # bucketed <recent / recent..old / >old. RSI6/12/24 on the
            # breakout bar all > S_rsi_extreme_high (up) or all < low (down)
            # = extreme. Up takes precedence when both somehow qualify.
            lb = int(feature['lookback'])
            k = max(int(feature['pivot_k_min']),
                    lb // int(feature['pivot_k_divisor']))
            recent = int(feature['age_recent'])
            old = int(feature['age_old'])
            n = len(candles)
            if n < lb + 25 or k < 1 or 2 * k >= lb:
                return None
            w0 = n - lb
            win_c = close[w0:]
            win_h = high[w0:]
            win_l = low[w0:]
            piv_lo = [i for i in range(k, lb - k)
                      if win_l[i] < min(win_l[i - k:i]) and win_l[i] < min(win_l[i + 1:i + k + 1])]
            piv_hi = [i for i in range(k, lb - k)
                      if win_h[i] > max(win_h[i - k:i]) and win_h[i] > max(win_h[i + 1:i + k + 1])]

            def rsi_all(idx, cmp_hi):
                for period, edge in ((6, feature['rsi_high']), (12, feature['rsi_high']),
                                     (24, feature['rsi_high'])) if cmp_hi else (
                        (6, feature['rsi_low']), (12, feature['rsi_low']),
                        (24, feature['rsi_low'])):
                    v = _rsi_at(close, period, w0 + idx)
                    if v is None:
                        return None
                    if cmp_hi and not v > float(edge):
                        return False
                    if not cmp_hi and not v < float(edge):
                        return False
                return True

            found = None
            for i2 in reversed(piv_lo[1:]):
                i1 = piv_lo[piv_lo.index(i2) - 1]
                if not win_l[i2] > win_l[i1]:
                    continue
                for t in range(i2 + 1, lb):
                    if win_c[t] > float(np.max(win_h[:t])):
                        found = ('up', t - i2, t)
                        break
                if found:
                    break
            if found is None:
                for i2 in reversed(piv_hi[1:]):
                    i1 = piv_hi[piv_hi.index(i2) - 1]
                    if not win_h[i2] < win_h[i1]:
                        continue
                    for t in range(i2 + 1, lb):
                        if win_c[t] < float(np.min(win_l[:t])):
                            found = ('down', t - i2, t)
                            break
                    if found:
                        break
            out = {o: False for o in tuple(
                d + '_' + b + '_' + r for d in ('up', 'down')
                for b in ('lt5', 'b5_20', 'gt20')
                for r in ('extreme', 'not')) + ('none',)}
            if found is None:
                out['none'] = True
                return out
            direction, dist, t = found
            band = 'lt5' if dist < recent else 'b5_20' if dist <= old else 'gt20'
            extreme = rsi_all(t, direction == 'up')
            if extreme is None:
                return None
            out[direction + '_' + band + ('_extreme' if extreme else '_not')] = True
            return out
        if recipe == 'native_high_then_low_v1':
            # Sequence facet: which came first, the window high or the window
            # low? First-occurrence index of the window max high vs the window
            # min low (numpy argmax/argmin take the FIRST occurrence). A bar
            # that is simultaneously both (tie, e.g. an outside spike in a
            # flat window) counts as high_first — documented, the answer set
            # {high_first,low_first} has no same_bar outcome.
            lb = int(feature['lookback'])
            if len(candles) < lb:
                return None
            w0 = len(candles) - lb
            i_h = int(np.argmax(high[w0:]))
            i_l = int(np.argmin(low[w0:]))
            return {'high_first': i_h <= i_l, 'low_first': i_l < i_h}
        if recipe == 'native_intraday_change_mean_v1':
            # Mean intraday body fraction across the window, in PERCENT:
            # mean((C-O)/O)*100. Band dial C001 is a percent threshold.
            lb = int(feature['lookback'])
            if len(candles) < lb:
                return None
            w0 = len(candles) - lb
            frac = (close[w0:] - opened[w0:]) / opened[w0:]
            return float(frac.mean(dtype=np.float64) * 100.0)
        if recipe == 'native_interday_change_total_v1':
            # Total close-to-close change across the window, in PERCENT:
            # (C[last]/C[first] - 1)*100, anchored at the first window close.
            # Band dial C002 is a percent threshold.
            lb = int(feature['lookback'])
            if len(candles) < lb:
                return None
            w0 = len(candles) - lb
            first = float(close[w0])
            last = float(close[-1])
            if not np.isfinite(first) or first <= 0:
                return None
            return (last / first - 1.0) * 100.0
        if recipe == 'native_run_structure_v1':
            # Longest same-colour body run in the window: green (C>O) vs red
            # (C<O). A doji (C==O) breaks any run (documented). equal covers
            # ties including both-zero (all-doji window).
            lb = int(feature['lookback'])
            if len(candles) < lb:
                return None
            w0 = len(candles) - lb
            body = close[w0:] - opened[w0:]
            best = {1: 0, -1: 0}
            run = 0
            sign = 0
            for b in body:
                s = 1 if b > 0 else -1 if b < 0 else 0
                if s == 0:
                    run = 0
                    sign = 0
                    continue
                if s == sign:
                    run += 1
                else:
                    sign = s
                    run = 1
                if run > best[sign]:
                    best[sign] = run
            g, r = best[1], best[-1]
            return {'green_longer': g > r, 'red_longer': r > g, 'equal': g == r}
        if recipe == 'native_weekly_trend_v1':
            # Big-picture trend on the k-day candle stream (5x = the spec's
            # "weekly"). Slope = percent change of the close from the first
            # to the last WINDOW bar (same slope convention as
            # native_ma_slope_v1). Documented flat constant: |slope| <= 1.0%
            # -> flat (no dial is registered on this family; amendable).
            lb = int(feature['lookback'])
            if len(candles) < lb:
                return None
            w0 = len(candles) - lb
            first = float(close[w0])
            last = float(close[-1])
            if first <= 0 or not np.isfinite(first) or not np.isfinite(last):
                return None
            slope = (last / first - 1.0) * 100.0
            return {'rising': slope > 1.0,
                    'falling': slope < -1.0,
                    'flat': abs(slope) <= 1.0}
        if recipe == 'native_weekly_stack_v1':
            # Big-picture stack on the k-day candle stream: last close vs two
            # baked SMA periods (C174 fast / C175 slow), same full-window SMA
            # construction as _ma_series, read at the last fetched bar.
            # bull = close > SMA_fast > SMA_slow (strict); bear mirror;
            # anything else mixed. A degenerate pairing (fast >= slow) is
            # NOT_EVALUABLE rather than an invented order.
            lb = int(feature['lookback'])
            fast = int(feature['ma_fast'])
            slow = int(feature['ma_slow'])
            if len(candles) < lb or fast >= slow or len(candles) < slow:
                return None
            ma_f = _ma_series(dict(feature, ma_kind='SMA', ma_period=str(fast)), close)
            ma_s = _ma_series(dict(feature, ma_kind='SMA', ma_period=str(slow)), close)
            if ma_f is None or ma_s is None or not np.isfinite([ma_f[-1], ma_s[-1]]).all():
                return None
            c = float(close[-1])
            f = float(ma_f[-1])
            s = float(ma_s[-1])
            bull = c > f > s
            bear = c < f < s
            return {'bull': bull, 'bear': bear, 'mixed': not bull and not bear}
        if recipe == 'native_extreme_position_v1':
            # Where the L3 oscillator's window MAX and MIN sit. early = first
            # half of the window [0, lb//2), late = second half; ties use the
            # FIRST occurrence (numpy argmax/argmin). A flat window (max ==
            # min on one bar) lands both on that bar's half -> both_early or
            # both_late (documented; the four outcomes still partition).
            lb = int(feature['lookback'])
            osc = _osc_series(feature, close, high, low)
            if osc is None:
                return None
            series, _line, known = osc
            if len(series) < lb or not known[-lb:].all():
                return None
            win = series[-lb:]
            i_max = int(np.argmax(win))
            i_min = int(np.argmin(win))
            half = lb // 2
            max_early = i_max < half
            min_early = i_min < half
            return {'max_early_min_late': max_early and not min_early,
                    'min_early_max_late': min_early and not max_early,
                    'both_early': max_early and min_early,
                    'both_late': not max_early and not min_early}
        if recipe == 'native_exit_os_v1':
            # RSI left its canonical zone inside the window: exit_os = a bar
            # crossed UP out of oversold (prev <= zone_low < current);
            # exit_ob = crossed DOWN out of overbought (prev >= zone_high >
            # current). The LATEST exit event decides; none = no exit event.
            # The bar before the window anchors the first check (evaluate_
            # master requires lookback+1 known bars).
            lb = int(feature['lookback'])
            osc = _osc_series(feature, close, high, low)
            if osc is None:
                return None
            series, _line, known = osc
            if len(series) < lb + 1 or not known[-(lb + 1):].all():
                return None
            win = series[-(lb + 1):]
            zl = float(feature['zone_low'])
            zh = float(feature['zone_high'])
            events = []
            for k in range(1, len(win)):
                if win[k - 1] <= zl < win[k]:
                    events.append('exit_os')
                elif win[k - 1] >= zh > win[k]:
                    events.append('exit_ob')
            return {'exit_os': bool(events and events[-1] == 'exit_os'),
                    'exit_ob': bool(events and events[-1] == 'exit_ob'),
                    'none': not events}
        if recipe == 'native_series_trend_v1':
            # Slope of a per-bar series across the window: percent change of
            # its first to last WINDOW value (documented convention; only
            # ratio-scale positive series). expanding > +5%, contracting <
            # -5%, else flat (documented 5% constant; no dial registered on
            # this family; amendable). Series per trend_kind:
            #   ATR14  -> ATR% = ATR14/C x 100 per bar (the question's "ATR%")
            #   RVOL20 -> volume / median of the 50 bars ENDING at that bar
            #             (registered codebase rule; first known at bar 49)
            #   DOLLAR -> C x volume per bar
            lb = int(feature['lookback'])
            kind = feature['trend_kind']
            if kind == 'ATR14':
                series = _native_atr_series(high, low, close) / close * 100.0
                known = ~np.isnan(series)
            else:
                vols = _nonnegative([b.volume for b in candles], 'native volume')
                if vols is None:
                    return None
                if kind == 'RVOL20':
                    series = np.full(len(vols), np.nan)
                    known = np.zeros(len(vols), dtype=bool)
                    for t in range(49, len(vols)):
                        series[t] = vols[t] / float(np.median(vols[t - 49:t + 1]))
                        known[t] = True
                else:  # DOLLAR
                    series = close * vols
                    known = np.ones(len(vols), dtype=bool)
            if len(series) < lb or not known[-lb:].all():
                return None
            win = series[-lb:]
            first = float(win[0])
            last = float(win[-1])
            if first <= 0 or not np.isfinite(first) or not np.isfinite(last):
                return None
            slope = (last / first - 1.0) * 100.0
            return {'expanding': slope > 5.0,
                    'contracting': slope < -5.0,
                    'flat': abs(slope) <= 5.0}
        if recipe == 'native_speed_v1':
            # Ruling part 7 #50 (approved 2026-11-01): speed = the L3 series'
            # last third vs its first third (thirds by bar count, k = lb//3;
            # lb < 3 -> NOT_EVALUABLE). Multiplicative band exactly as ruled:
            # speeding = last > v x first, slowing = last < first / v,
            # steady otherwise (v = S_ratio_band_1p5 dial where registered,
            # else the documented 1.25 constant). first-third mean exactly 0
            # -> NOT_EVALUABLE (documented 0-anchor rule). Cumulative lines
            # (AD/OBV) read per-bar deltas (speed_mode='change').
            lb = int(feature['lookback'])
            k = lb // 3
            if k < 1:
                return None
            gs = _generic_series(feature, candles, high, low, close)
            if gs is None:
                return None
            series, known = gs
            need = lb + (feature.get('speed_mode') == 'change')
            if len(series) < need or not known[-need:].all():
                return None
            win = np.asarray(series[-need:], dtype=np.float64)
            if not np.isfinite(win).all():
                return None
            seg = np.diff(win) if feature.get('speed_mode') == 'change' else win
            m_first = float(seg[:k].mean(dtype=np.float64))
            m_last = float(seg[-k:].mean(dtype=np.float64))
            if m_first <= 0.0:
                # Ruled NE case is m_first == 0; a NEGATIVE anchor also makes
                # the multiplicative band ambiguous (both speeding and slowing
                # can fire: m_last in (v*m_first, m_first/v)). NE on m_first
                # <= 0 keeps the exact partition; flagged for James in the
                # batch notes as a documented amendment to the ruling.
                return None
            v = float(feature['speed_band'])
            if v < 1.0:
                # Sub-1 band rungs invert the multiplicative partition
                # (speeding = m_last > v*m_first and slowing = m_last <
                # m_first/v overlap). Inverted-band precedent: the variant
                # stays in the inventory but is never usable -> NE.
                return None
            speeding = bool(m_last > v * m_first)
            slowing = bool(m_last < m_first / v)
            return {'speeding': speeding, 'slowing': slowing,
                    'steady': bool(not speeding and not slowing)}
        if recipe == 'native_vs_own_past_v1':
            # Ruling part 7 #51 (approved 2026-11-01): r = window mean of the
            # L3 series / mean of the S_baseline_bars series values STRICTLY
            # BEFORE the window (leak-proof: nothing on/after the window).
            # high = r >= 1.5, low = r <= 2/3, normal between (documented
            # constants; these rows register no ratio-band dial). Ratio rule:
            # zero baseline mean with positive window mean = +inf (high);
            # 0/0 -> NOT_EVALUABLE. Truncated baseline -> NOT_EVALUABLE.
            lb = int(feature['lookback'])
            base_n = int(feature['baseline_bars'])
            gs = _generic_series(feature, candles, high, low, close)
            if gs is None:
                return None
            series, known = gs
            need = lb + base_n
            if len(series) < need or not known[-need:].all():
                return None
            win_mean = float(np.asarray(series[-lb:], dtype=np.float64).mean(dtype=np.float64))
            base_mean = float(np.asarray(series[-need:-lb], dtype=np.float64).mean(dtype=np.float64))
            if base_mean == 0.0:
                if win_mean > 0.0:
                    r = math.inf
                else:
                    return None
            else:
                r = win_mean / base_mean
            return {'high': bool(r >= 1.5), 'normal': bool(2.0 / 3.0 < r < 1.5),
                    'low': bool(r <= 2.0 / 3.0)}
        if recipe == 'native_drawdown_vs_past_v1':
            # Ruling part 7 #51 drawdown variant (approved 2026-11-01):
            # depth_t = (runningmax_close_t - C_t) / runningmax_close_t over
            # the prefix; current depth at D-1 vs the distribution of the
            # S_long_history_bars daily depths STRICTLY BEFORE the current
            # bar. unusual = share(history <= current) >= 0.9 (>= 90th pct);
            # small = NOT unusual AND share(history >= current) >= 0.1
            # (at/below the 10th pct; the NOT-guard keeps the exact partition
            # on constant history, where both shares are 1). Truncated
            # history -> NOT_EVALUABLE.
            h = int(feature['history_bars'])
            c = np.asarray(close, dtype=np.float64)
            run_max = np.maximum.accumulate(c)
            depth = (run_max - c) / run_max
            if len(depth) < h + 1:
                return None
            current = float(depth[-1])
            hist = depth[-(h + 1):-1]
            if not np.isfinite(hist).all():
                return None
            share_le = float((hist <= current).mean(dtype=np.float64))
            share_ge = float((hist >= current).mean(dtype=np.float64))
            unusual = share_le >= 0.9
            small = (not unusual) and share_ge >= 0.1
            return {'unusual': bool(unusual), 'typical': bool(not unusual and not small),
                    'small': bool(small)}
        if recipe == 'native_updown_vs_past_v1':
            # Ruling part 7 #51 up_down_volume variant (approved 2026-11-01):
            # per-bar up volume (body > 0) and down volume (body < 0);
            # r = window up-share / baseline up-share over the documented
            # 250 bars STRICTLY before the window (row registers no baseline
            # dial; constant per ruling family precedent). unusual_up =
            # r >= 1.5, unusual_down = r <= 2/3, typical between. Denominator
            # zero follows the ratio rule (positive numerator -> +inf ->
            # unusual_up; 0/0 -> NOT_EVALUABLE).
            lb = int(feature['lookback'])
            base_n = 250
            vols = _nonnegative([b.volume for b in candles], 'native volume')
            if vols is None:
                return None
            if len(vols) < lb + base_n:
                return None
            body = np.asarray(close, dtype=np.float64) - np.asarray(opened, dtype=np.float64)
            up = np.where(body > 0, vols, 0.0)
            down = np.where(body < 0, vols, 0.0)
            win_up = float(up[-lb:].sum(dtype=np.float64))
            win_dn = float(down[-lb:].sum(dtype=np.float64))
            base_up = float(up[-(lb + base_n):-lb].sum(dtype=np.float64))
            base_dn = float(down[-(lb + base_n):-lb].sum(dtype=np.float64))
            win_denom = win_up + win_dn
            base_denom = base_up + base_dn
            if win_denom == 0.0 or base_denom == 0.0:
                return None
            sw = win_up / win_denom
            sb = base_up / base_denom
            if sb == 0.0:
                r = math.inf if sw > 0.0 else None
                if r is None:
                    return None
            else:
                r = sw / sb
            return {'unusual_up': bool(r >= 1.5), 'typical': bool(2.0 / 3.0 < r < 1.5),
                    'unusual_down': bool(r <= 2.0 / 3.0)}
        if recipe == 'native_path_dir_v1':
            # OLS slope t-statistic of the L3 path series across the window:
            # rising = t > +v, falling = t < -v, flat = |t| <= v with v the
            # S_trend_t_stat dial value (exact partition, no undocumented
            # constant). n = lookback; the last lookback KNOWN series values
            # form the sample. Documented boundaries: n < 3 -> NOT_EVALUABLE;
            # a perfect fit (se == 0) with zero slope reads t = 0 (flat);
            # se == 0 with a nonzero slope reads +/-inf and the comparison
            # decides (KNOWN infinity, as the segment recipes).
            lb = int(feature['lookback'])
            if lb < 3:
                return None
            ps = _path_series(feature, candles, high, low, close)
            if ps is None:
                return None
            series, known = ps
            if len(series) < lb or not known[-lb:].all():
                return None
            y = np.asarray(series[-lb:], dtype=np.float64)
            if not np.isfinite(y).all():
                return None
            n = lb
            x = np.arange(n, dtype=np.float64)
            xc = x - x.mean()
            ybar = float(y.mean(dtype=np.float64))
            sxx = float((xc * xc).sum(dtype=np.float64))
            beta = float((xc * (y - ybar)).sum(dtype=np.float64)) / sxx
            resid = y - (ybar + beta * xc)
            s2 = float((resid * resid).sum(dtype=np.float64)) / (n - 2)
            se = math.sqrt(s2 / sxx)
            if se == 0.0:
                return 0.0 if beta == 0.0 else math.copysign(math.inf, beta)
            return beta / se
        if recipe == 'native_distance_route_v1':
            # Signed distance of close from its L3 MA in ATR14 units, first
            # to last WINDOW bar: d_t = (C_t - MA_t)/ATR14_t (both native
            # series initialized over the supplied prefix). stretching =
            # d_end - d_start > +0.5, reverting < -0.5, stable otherwise
            # (documented 0.5-ATR constant; no dial registered on this
            # family; amendable like the trend 5% / weekly 1% constants).
            # A zero/non-finite ATR14 or MA inside the window -> NOT_EVALUABLE
            # (a zero ATR makes d non-finite; never epsilon-filled).
            lb = int(feature['lookback'])
            period = int(feature['ma_period'])
            ma = _ma_series(feature, close)
            if ma is None or len(ma) < lb:
                return None
            if not np.isfinite(ma).all():
                return None
            atr = _native_atr_series(high, low, close)[period - 1:]
            d = (close[period - 1:] - ma) / atr
            if len(d) < lb:
                return None
            win = d[-lb:]
            if not np.isfinite(win).all():
                return None
            delta = float(win[-1] - win[0])
            return {'stretching': delta > 0.5,
                    'reverting': delta < -0.5,
                    'stable': abs(delta) <= 0.5}
        if recipe == 'native_above_share_v1':
            # Share of window bars closing strictly above the L3 MA:
            # count(C > MA) / lookback (equality counts as NOT above;
            # documented strict rule). mostly_above = share >= 0.6,
            # mostly_below = share <= 0.4, else mixed (documented 0.6/0.4
            # constants, exact partition; no dial registered on this family;
            # amendable like the trend 5% / distance 0.5-ATR constants).
            # A non-finite MA in the window -> NOT_EVALUABLE.
            lb = int(feature['lookback'])
            period = int(feature['ma_period'])
            ma = _ma_series(feature, close)
            if ma is None or len(ma) < lb:
                return None
            win_c = close[period - 1:][-lb:]
            win_m = ma[-lb:]
            if not np.isfinite(win_c).all() or not np.isfinite(win_m).all():
                return None
            share = float((win_c > win_m).sum(dtype=np.float64)) / lb
            return {'mostly_above': share >= 0.6,
                    'mostly_below': share <= 0.4,
                    'mixed': 0.4 < share < 0.6}
        if recipe == 'native_efficiency_v1':
            # Chop ratio over the window's native candle closes (inverse
            # Kaufman ER): path = sum|C_i - C_{i-1}| across the window
            # (one prior close anchors the first difference); net = |C_last
            # - C_first|. smooth = chop <= C302 edge, choppy = chop >= C303
            # edge, mid otherwise (both baked dials; exact partition; a
            # degenerate pairing with choppy < smooth leaves mid empty ->
            # NOT_EVALUABLE). net == 0 with path > 0 -> chop = inf ->
            # choppy (KNOWN infinity per ratio rule); a flat window (path
            # and net both 0) is 0/0 -> NOT_EVALUABLE, never invented.
            lb = int(feature['lookback'])
            if len(candles) < lb + 1:
                return None
            win = close[-(lb + 1):]
            path = float(np.abs(np.diff(win)).sum(dtype=np.float64))
            net = abs(float(win[-1] - win[0]))
            if net == 0.0:
                if path == 0.0:
                    return None
                chop = math.inf
            else:
                chop = path / net
            s = float(feature['chop_smooth_edge'])
            c = float(feature['chop_choppy_edge'])
            if c < s:
                return None      # degenerate dial pairing: mid band empty
            return {'smooth': chop <= s,
                    'mid': (chop > s) and (chop < c),
                    'choppy': chop >= c}
        if recipe == 'native_skew_v1':
            # Skewness of the window's per-bar returns r_i = C_i/C_{i-1} - 1
            # (lookback returns from lookback+1 closes): g1 = m3 / m2**1.5,
            # the Fisher-Pearson coefficient (documented; no bias
            # correction, amendable). pos = g1 > +0.5, neg = g1 < -0.5,
            # neutral otherwise (documented 0.5 constant; no dial registered
            # on this family; same standing as the trend 5% constant). A
            # zero-variance return window is undefined -> NOT_EVALUABLE.
            lb = int(feature['lookback'])
            if len(candles) < lb + 1 or lb < 3:
                return None
            win = close[-(lb + 1):]
            with np.errstate(all='ignore'):
                r = win[1:] / win[:-1] - 1.0
            if not np.isfinite(r).all():
                return None
            rbar = float(r.mean(dtype=np.float64))
            dev = r - rbar
            m2 = float((dev * dev).sum(dtype=np.float64)) / len(r)
            if m2 == 0.0:
                return None
            m3 = float((dev * dev * dev).sum(dtype=np.float64)) / len(r)
            g1 = m3 / m2 ** 1.5
            return {'pos': g1 > 0.5, 'neg': g1 < -0.5,
                    'neutral': abs(g1) <= 0.5}
        if recipe == 'native_autocorr_v1':
            # Lag-1 autocorrelation of the window's per-bar returns
            # (Pearson of r_1..r_{n-1} vs r_2..r_n over n = lookback
            # returns). trending = rho > +0.2, mean_reverting = rho < -0.2,
            # none otherwise (documented 0.2 constant, about a 2/sqrt(n)
            # band at typical window lengths; no dial registered; amendable
            # like the trend 5% constant). Zero variance on either side
            # leaves rho undefined -> NOT_EVALUABLE, never invented.
            lb = int(feature['lookback'])
            if len(candles) < lb + 1 or lb < 3:
                return None
            win = close[-(lb + 1):]
            with np.errstate(all='ignore'):
                r = win[1:] / win[:-1] - 1.0
            if not np.isfinite(r).all():
                return None
            a = r[:-1]
            b = r[1:]
            da = a - float(a.mean(dtype=np.float64))
            db = b - float(b.mean(dtype=np.float64))
            va = float((da * da).sum(dtype=np.float64))
            vb = float((db * db).sum(dtype=np.float64))
            if va == 0.0 or vb == 0.0:
                return None
            rho = float((da * db).sum(dtype=np.float64)) / math.sqrt(va * vb)
            return {'trending': rho > 0.2, 'mean_reverting': rho < -0.2,
                    'none': abs(rho) <= 0.2}
        if recipe == 'native_stack_flip_v1':
            # Golden/death cross of the group's documented convention pair
            # SMA50 vs SMA200 (registered native TA-Lib SMAs over the
            # supplied prefix; the comparison uses their common range from
            # the SMA200 warmup onward). The LATEST cross in the window
            # decides (exit_os latest-event precedent; the prior common
            # bar anchors the first check): golden = SMA50 crossed above
            # SMA200; death = crossed below; none = no cross in the window.
            lb = int(feature['lookback'])
            import talib
            close64 = np.asarray(close, dtype=np.float64)
            fast = talib.SMA(close64, timeperiod=int(feature['ma_fast']))
            slow = talib.SMA(close64, timeperiod=int(feature['ma_slow']))
            p_slow = int(feature['ma_slow'])
            if len(close64) < p_slow:
                return None
            d = fast[p_slow - 1:] - slow[p_slow - 1:]
            if len(d) < lb + 1 or not np.isfinite(d[-(lb + 1):]).all():
                return None
            win = d[-(lb + 1):]
            events = []
            for k in range(1, len(win)):
                if win[k - 1] <= 0 and win[k] > 0:
                    events.append('golden')
                elif win[k - 1] >= 0 and win[k] < 0:
                    events.append('death')
            return {'golden': bool(events and events[-1] == 'golden'),
                    'death': bool(events and events[-1] == 'death'),
                    'none': not events}
        if recipe == 'native_maxvol_wick_v1':
            # Window's max-volume
            # bar: long lower wick (> v*ATR14) = bull, else long upper wick =
            # bear, else small; bull takes precedence when both exceed.
            lb = int(feature['lookback'])
            vol = _nonnegative([b.volume for b in candles[-lb:]], 'native volume')
            if vol is None:
                return None
            n = len(candles)
            if n < lb:
                return None
            atr14 = float(_native_atr_series(high, low, close)[-1])
            if np.isnan(atr14) or atr14 == 0:
                return None
            i = n - lb + int(np.argmax(vol))          # first window max on tie
            v = float(feature['maxvol_wick_atr'])
            lower = float(min(opened[i], close[i]) - low[i])
            upper = float(high[i] - max(opened[i], close[i]))
            bull = lower > v * atr14
            bear = (not bull) and upper > v * atr14
            return {'bull_wick': bool(bull), 'bear_wick': bool(bear),
                    'small': bool(not bull and not bear)}
        if recipe == 'native_pullback_run_volume_ratio_v1':
            # Last leg = most recent run of >=2 same-sign bodies with at least
            # one opposite-sign bar after it (the pullback, through window
            # end). Ratio = mean pullback volume / mean leg volume, assigned
            # to bull_ratio (up leg) or bear_ratio (down leg); the other side
            # stays None -> NOT_EVALUABLE for its outcomes. Zero-volume leg:
            # skip to an earlier qualifying leg (ratio undefined, not 0/0=0).
            vol = _nonnegative([b.volume for b in candles], 'native volume')
            if vol is None:
                return None
            n = len(candles)
            sign = np.sign(close - opened)
            runs = []
            i = 0
            while i < n:
                if sign[i] == 0:
                    i += 1
                    continue
                j = i
                while j + 1 < n and sign[j + 1] == sign[i]:
                    j += 1
                runs.append((int(sign[i]), i, j))
                i = j + 1
            result = {'bull_ratio': None, 'bear_ratio': None}
            for sg, s, e in reversed(runs):
                if e - s + 1 < 2 or e == n - 1:
                    continue
                pull = [k for k in range(e + 1, n) if sign[k] != 0]
                if not pull or any(sign[k] == sg for k in pull):
                    continue
                leg_mean = float(vol[s:e + 1].mean(dtype=np.float64))
                if leg_mean == 0:
                    continue
                pull_mean = float(vol[pull].mean(dtype=np.float64))
                result['bull_ratio' if sg > 0 else 'bear_ratio'] = pull_mean / leg_mean
                break
            return result
        if recipe == 'native_volume_spike_v1':
            # candles[0:B-1] are the prior bars backing the per-bar baseline
            # median (B = baked C031 dial); window = candles[B-1:]. A window
            # bar is a spike when its volume exceeds mult * median of the B
            # bars ending at that bar (all <= D-1). yes_early/yes_late split
            # on the earliest spike (first half / second half of the window).
            vol = _nonnegative([b.volume for b in candles], 'native volume')
            if vol is None:
                return None
            base_n = int(feature['spike_baseline_bars'])
            n = len(candles) - (base_n - 1)
            if base_n < 2 or n < 1:
                return None
            win = vol[base_n - 1:]
            mult = float(feature['spike_mult'])
            earliest = None
            for j in range(n):
                abs_i = base_n - 1 + j
                med = float(np.median(vol[abs_i - base_n + 1:abs_i + 1]))
                if win[j] > mult * med:
                    earliest = j
                    break
            if earliest is None:
                return {'yes_early': False, 'yes_late': False, 'no': True}
            early = earliest < n // 2
            return {'yes_early': bool(early), 'yes_late': bool(not early),
                    'no': False}
        if recipe == 'native_volume_vs_own_past_v1':
            # candles[0:baseline] are the prior baseline bars; window = last
            # lookback candles. Source = raw share volume (RVOL20).
            base_n = int(feature['baseline_bars'])
            if len(candles) <= base_n:
                return None
            if feature['volume_source'] == 'dollar':
                vals = _nonnegative([b.dollar for b in candles], 'native dollar volume')
            else:
                vals = _nonnegative([b.volume for b in candles], 'native volume')
            if vals is None:
                return None
            win_mean = float(vals[base_n:].mean(dtype=np.float64))
            base_mean = float(vals[:base_n].mean(dtype=np.float64))
            if base_mean == 0:
                if win_mean == 0:
                    return None      # 0/0 is unavailable, never invented
                return math.inf      # KNOWN signed infinity per ratio rule
            return win_mean / base_mean
    raise NotImplementedError('unbound canonical master feature: ' + recipe)


def _apply_transform(value, transform, feature=None):
    if value is None:
        return None
    if transform == 'identity':
        return value
    if transform == 'abs':
        return abs(value)
    if transform == 'closed_band_margin':
        # Compare the raw ratio against the two published literal bounds.
        # Taking a binary reciprocal of the measurement can round differently
        # from the decimal-canonical reciprocal cutoff, leaving an endpoint
        # unclassified. A signed distance preserves both literal endpoints.
        low = np.float64(feature['ratio_band_lower'])
        high = np.float64(feature['ratio_band_upper'])
        return float(min(np.float64(value) - low, high - np.float64(value)))
    if transform == 'mirror_min':
        with np.errstate(all='ignore'):
            return float(min(np.float64(value), np.float64(1.0) / np.float64(value)))
    raise ValueError('unknown master feature transform: ' + transform)


# facet -> spec. binding 'band': ratio/scalar band (mirror or signed thresholds).
# binding 'bool3': three mutually exclusive boolean outcomes, no registered cutoff.
# binding 'mixed': per-outcome declarations (boolean events + one cutoff rung).
_B19_SERIES_MAP = {
    # Registered/certified per-L3 series for the batch-19 cross-L3 templates
    # (ruling parts 6-8, approved 2026-11-01). series_warmup is a conservative
    # candle lower bound; each measurement re-checks the known mask.
    'MACD12_26_9': {'series_kind': 'MACD_HIST', 'osc_fast': '12', 'osc_slow': '26',
                    'osc_signal': '9', 'series_warmup': '33'},
    'ROC20': {'series_kind': 'ROC', 'osc_period': '20', 'series_warmup': '20'},
    'RSI6': {'series_kind': 'RSI', 'osc_period': '6', 'series_warmup': '6'},
    'RSI12': {'series_kind': 'RSI', 'osc_period': '12', 'series_warmup': '12'},
    'RSI14': {'series_kind': 'RSI', 'osc_period': '14', 'series_warmup': '14'},
    'RSI24': {'series_kind': 'RSI', 'osc_period': '24', 'series_warmup': '24'},
    'Stoch14_3': {'series_kind': 'STOCH', 'osc_period': '14', 'osc_slow': '3',
                  'series_warmup': '16'},
    'WilliamsR14': {'series_kind': 'WILLR', 'osc_period': '14', 'series_warmup': '13'},
    'ADX14': {'series_kind': 'ADX14', 'series_warmup': '27'},
    'EMA21': {'series_kind': 'MA', 'ma_kind': 'EMA', 'ma_period': '21',
              'series_warmup': '20'},
    'SMA20': {'series_kind': 'MA', 'ma_kind': 'SMA', 'ma_period': '20',
              'series_warmup': '19'},
    'SMA50': {'series_kind': 'MA', 'ma_kind': 'SMA', 'ma_period': '50',
              'series_warmup': '49'},
    'SMA200': {'series_kind': 'MA', 'ma_kind': 'SMA', 'ma_period': '200',
               'series_warmup': '199'},
    'ATR14': {'series_kind': 'ATR14', 'series_warmup': '13'},
    'daily_returns': {'series_kind': 'DAILY_RET', 'series_warmup': '1'},
    'AD_line': {'series_kind': 'AD', 'series_warmup': '0', 'speed_mode': 'change'},
    'OBV': {'series_kind': 'OBV', 'series_warmup': '0', 'speed_mode': 'change'},
    'MFI14': {'series_kind': 'MFI', 'osc_period': '14', 'series_warmup': '13'},
    'dollar_volume': {'series_kind': 'DOLLAR', 'series_warmup': '0'},
}


FACETS = {
    'red_green_balance': dict(
        binding='band', mirror=True,
        recipe='native_body_colour_balance_v1', unit='green_body_sum_over_red_body_sum',
        outcomes=('green', 'red', 'even'), cutoff_id='S_ratio_band_1p5',
        transform_by_outcome={'green': 'identity', 'red': 'identity', 'even': 'mirror_min'},
        comparator_by_outcome={'green': '>', 'red': '<', 'even': '>='}),
    'last_green_vs_red': dict(
        binding='band', mirror=True,
        recipe='native_last_green_vs_red_v1', unit='latest_green_body_over_latest_red_body',
        outcomes=('green_bigger', 'red_bigger', 'similar'), cutoff_id='S_ratio_band_1p25',
        transform_by_outcome={'green_bigger': 'identity', 'red_bigger': 'identity', 'similar': 'mirror_min'},
        comparator_by_outcome={'green_bigger': '>', 'red_bigger': '<', 'similar': '>='}),
    'down_vs_up_moves': dict(
        binding='band', mirror=True,
        recipe='native_down_up_body_ratio_v1', unit='mean_down_body_over_mean_up_body',
        outcomes=('downs_bigger', 'ups_bigger', 'equal'), cutoff_id='S_ratio_band_1p25',
        transform_by_outcome={'downs_bigger': 'identity', 'ups_bigger': 'identity', 'equal': 'mirror_min'},
        comparator_by_outcome={'downs_bigger': '>', 'ups_bigger': '<', 'equal': '>='}),
    'wick_body': dict(
        binding='band', mirror=False,
        recipe='native_wick_balance_v1', unit='mean_upper_minus_lower_wick_over_range',
        outcomes=('upper_dominant', 'lower_dominant', 'balanced'), cutoff_id='C023_wick_body__scalar0p15',
        transform_by_outcome={'upper_dominant': 'identity', 'lower_dominant': 'identity', 'balanced': 'abs'},
        comparator_by_outcome={'upper_dominant': '>', 'lower_dominant': '<', 'balanced': '<='}),
    'run_biggest_move': dict(
        binding='band', mirror=True,
        recipe='native_run_biggest_move_ratio_v1', unit='biggest_body_in_longest_run_over_atr14',
        outcomes=('big', 'normal', 'small'), cutoff_id='C027_run_biggest_move__atr1p5',
        transform_by_outcome={'big': 'identity', 'normal': 'mirror_min', 'small': 'identity'},
        comparator_by_outcome={'big': '>', 'normal': '>=', 'small': '<'}),
    'gap_up': dict(
        binding='bool3', recipe='native_gap_up_fate_v1',
        unit='latest_gap_up_fate', outcomes=('filled', 'open', 'none'), cutoff_id=None),
    'gap_down': dict(
        binding='bool3', recipe='native_gap_down_fate_v1',
        unit='latest_gap_down_fate', outcomes=('filled', 'open', 'none'), cutoff_id=None),
    'inside_outside': dict(
        binding='mixed', recipe='native_inside_outside_seq_v1',
        unit='inside_outside_sequence',
        outcomes=('inside_cluster_ge', 'outside_after_inside', 'mostly_outside', 'none'),
        cutoff_id='C019_inside_outside__scalar2',
        # outcome -> (kind, comparator, threshold_source)  threshold_source:
        #   'cutoff' = the integer rung v; 'one' = literal 1
        outcome_spec={'inside_cluster_ge': ('integer_count', '>=', 'cutoff'),
                      'outside_after_inside': ('boolean', '=', 'one'),
                      'mostly_outside': ('boolean', '=', 'one'),
                      'none': ('boolean', '=', 'one')}),
    # ---- batch 3: volume group (share volume and dollar volume are native
    # fields of the price world; all evidence bars still end <= D-1) ----
    'dominance': dict(
        binding='band', mirror=True, l1_l3=(('volume', 'up_down_volume'),),
        recipe='native_up_down_volume_dominance_v1',
        unit='sum_volume_up_bars_over_sum_volume_down_bars',
        outcomes=('up_heavy', 'down_heavy', 'even'), cutoff_id='S_ratio_band_1p3',
        transform_by_outcome={'up_heavy': 'identity', 'down_heavy': 'identity',
                              'even': 'mirror_min'},
        comparator_by_outcome={'up_heavy': '>', 'down_heavy': '<', 'even': '>='}),
    'dry_up_at_low': dict(
        binding='mixed', l1_l3=(('volume', 'RVOL20'),),
        recipe='native_volume_dry_up_at_low_v1',
        unit='volume_dry_up_against_50bar_median_at_extreme_close',
        outcomes=('at_low', 'at_high', 'both', 'none'),
        cutoff_id='C032_dry_up_at_low__mult0p6',
        baked_map={'C032_dry_up_at_low__mult0p6': 'dry_up_mult'},
        outcome_spec={'at_low': ('boolean', '=', 'one'),
                      'at_high': ('boolean', '=', 'one'),
                      'both': ('boolean', '=', 'one'),
                      'none': ('boolean', '=', 'one')}),
    'max_vol_position': dict(
        binding='mixed', l1_l3=(('volume', 'RVOL20'),),
        recipe='native_max_vol_position_v1',
        unit='position_of_window_max_volume_bar',
        outcomes=('start', 'middle', 'at_price_low', 'end'),
        cutoff_id='C036_max_vol_position__bars2',
        baked_map={'C036_max_vol_position__bars2': 'max_vol_edge_bars'},
        outcome_spec={'start': ('boolean', '=', 'one'),
                      'middle': ('boolean', '=', 'one'),
                      'at_price_low': ('boolean', '=', 'one'),
                      'end': ('boolean', '=', 'one')}),
    # ---- batch 19 (ruling parts 6-8 approval 2026-11-01): cross-L3
    # speed + vs_own_past on every L3 with a registered/certified series.
    # Held out: SPY_VIX + vs_SPY/vs_sector_peers/vs_theme_peers (cross-asset
    # plumbing held for Cyrus), VWAP_anchored (anchor ruling), squeeze
    # (binds with the part-3 squeeze constants). ----
    'speed': [
        dict(
            binding='mixed', recipe='native_speed_v1',
            unit='mean_last_third_vs_first_third_of_l3_series',
            outcomes=('speeding', 'slowing', 'steady'), cutoff_id=None,
            baked_cutoff_ids=('S_ratio_band_1p5',),
            baked_map={'S_ratio_band_1p5': 'speed_band'},
            l1_l3=(('momentum', 'MACD12_26_9'), ('momentum', 'ROC20'),
                   ('overbought_oversold', 'RSI6'), ('overbought_oversold', 'RSI12'),
                   ('overbought_oversold', 'RSI14'), ('overbought_oversold', 'RSI24'),
                   ('overbought_oversold', 'Stoch14_3'),
                   ('overbought_oversold', 'WilliamsR14')),
            l3_map=_B19_SERIES_MAP,
            outcome_spec={'speeding': ('boolean', '=', 'one'),
                          'slowing': ('boolean', '=', 'one'),
                          'steady': ('boolean', '=', 'one')}),
        dict(
            binding='mixed', recipe='native_speed_v1',
            unit='mean_last_third_vs_first_third_of_l3_series',
            outcomes=('speeding', 'slowing', 'steady'), cutoff_id=None,
            baked_cutoff_ids=('S_baseline_bars', 'S_osc_zone_high', 'S_osc_zone_low',
                              'S_ratio_band_1p5'),
            baked_map={'S_baseline_bars': 'baseline_bars_ctx',
                       'S_osc_zone_high': 'zone_high_ctx',
                       'S_osc_zone_low': 'zone_low_ctx',
                       'S_ratio_band_1p5': 'speed_band'},
            l1_l3=(('volume', 'AD_line'), ('volume', 'MFI14'), ('volume', 'OBV')),
            l3_map=_B19_SERIES_MAP,
            outcome_spec={'speeding': ('boolean', '=', 'one'),
                          'slowing': ('boolean', '=', 'one'),
                          'steady': ('boolean', '=', 'one')}),
        dict(
            binding='mixed', recipe='native_speed_v1',
            unit='mean_last_third_vs_first_third_of_l3_series',
            outcomes=('speeding', 'slowing', 'steady'), cutoff_id=None,
            const_extra={'speed_band': '1.25'},
            l1_l3=(('momentum', 'ADX14'), ('moving_averages', 'EMA21'),
                   ('moving_averages', 'SMA20'), ('moving_averages', 'SMA50'),
                   ('moving_averages', 'SMA200'), ('return_path', 'daily_returns'),
                   ('volatility', 'ATR14'), ('volume', 'dollar_volume')),
            l3_map=_B19_SERIES_MAP,
            outcome_spec={'speeding': ('boolean', '=', 'one'),
                          'slowing': ('boolean', '=', 'one'),
                          'steady': ('boolean', '=', 'one')}),
    ],
    'vs_own_past': [dict(
        binding='band', mirror=True,
        l1_l3=(('volume', 'RVOL20'),),
        recipe='native_volume_vs_own_past_v1',
        unit='window_mean_volume_over_prior_baseline_mean_volume',
        outcomes=('high', 'normal', 'low'), cutoff_id='S_ratio_band_1p5',
        baked_cutoff_ids=('S_baseline_bars',),
        baked_map={'S_baseline_bars': 'baseline_bars'},
        volume_source_by_l3={'RVOL20': 'volume'},
        transform_by_outcome={'high': 'identity', 'normal': 'mirror_min', 'low': 'identity'},
        comparator_by_outcome={'high': '>', 'normal': '>=', 'low': '<'}),
        dict(
            binding='mixed', recipe='native_vs_own_past_v1',
            unit='window_mean_over_prior_baseline_mean_of_l3_series',
            outcomes=('high', 'normal', 'low'), cutoff_id=None,
            baked_cutoff_ids=('S_baseline_bars', 'S_osc_zone_high', 'S_osc_zone_low'),
            baked_map={'S_baseline_bars': 'baseline_bars',
                       'S_osc_zone_high': 'zone_high_ctx',
                       'S_osc_zone_low': 'zone_low_ctx'},
            l1_l3=(('momentum', 'MACD12_26_9'), ('momentum', 'ROC20'),
                   ('overbought_oversold', 'RSI6'), ('overbought_oversold', 'RSI12'),
                   ('overbought_oversold', 'RSI14'), ('overbought_oversold', 'RSI24'),
                   ('overbought_oversold', 'Stoch14_3'),
                   ('overbought_oversold', 'WilliamsR14'),
                   ('volume', 'AD_line'), ('volume', 'MFI14'), ('volume', 'OBV')),
            l3_map=_B19_SERIES_MAP,
            outcome_spec={'high': ('boolean', '=', 'one'),
                          'normal': ('boolean', '=', 'one'),
                          'low': ('boolean', '=', 'one')}),
        dict(
            binding='mixed', recipe='native_vs_own_past_v1',
            unit='window_mean_over_prior_baseline_mean_of_l3_series',
            outcomes=('high', 'normal', 'low'), cutoff_id=None,
            baked_cutoff_ids=('S_baseline_bars',),
            baked_map={'S_baseline_bars': 'baseline_bars'},
            l1_l3=(('volatility', 'ATR14'), ('volume', 'dollar_volume')),
            l3_map=_B19_SERIES_MAP,
            outcome_spec={'high': ('boolean', '=', 'one'),
                          'normal': ('boolean', '=', 'one'),
                          'low': ('boolean', '=', 'one')}),
        dict(
            binding='mixed', recipe='native_drawdown_vs_past_v1',
            unit='current_drawdown_depth_vs_prior_depth_distribution',
            outcomes=('unusual', 'typical', 'small'), cutoff_id=None,
            baked_cutoff_ids=('S_long_history_bars',),
            baked_map={'S_long_history_bars': 'history_bars'},
            l1_l3=(('extremes', 'drawdown'),),
            l3_map={'drawdown': {'series_kind': 'CLOSE', 'series_warmup': '0'}},
            outcome_spec={'unusual': ('boolean', '=', 'one'),
                          'typical': ('boolean', '=', 'one'),
                          'small': ('boolean', '=', 'one')}),
        dict(
            binding='mixed', recipe='native_updown_vs_past_v1',
            unit='window_up_volume_share_over_baseline_up_volume_share',
            outcomes=('unusual_up', 'typical', 'unusual_down'), cutoff_id=None,
            l1_l3=(('volume', 'up_down_volume'),),
            l3_map={'up_down_volume': {'series_kind': 'CLOSE', 'series_warmup': '0'}},
            outcome_spec={'unusual_up': ('boolean', '=', 'one'),
                          'typical': ('boolean', '=', 'one'),
                          'unusual_down': ('boolean', '=', 'one')}),
    ],
    # ---- batch 21 (ruling part 1, approved 2026-11-01): the 3ATR_legs
    # block (8 families on one shared close-based zigzag partition) plus
    # strict flag and cup_handle. All leg rows bake the six registered leg
    # dials; documented deviations from the ruling parentheticals: the
    # registered S_break_atr_1 (1 ATR) supersedes the ruling's 0.5-ATR
    # break distance and doubles as the base move cap, the registered
    # S_base_min_bars_10 (10) supersedes the 5-bar base minimum, and
    # S_shock_max_bars (3) extends the single-bar shock to <= 3 bars.
    # Short non-shock completed legs merge into the following leg. ----
    'last_phase': dict(
        binding='mixed', l1_l3=(('phase_list', '3ATR_legs'),),
        recipe='native_legs_last_phase_v1', unit='label_of_last_3atr_leg',
        outcomes=('shock_up', 'shock_down', 'base', 'retest_high', 'retest_low',
                  'break_up', 'break_down', 'up_run', 'down_run'), cutoff_id=None,
        baked_cutoff_ids=('S_leg_atr', 'S_leg_min_bars', 'S_base_min_bars_10',
                          'S_retest_tol_atr', 'S_break_atr_1', 'S_shock_max_bars'),
        baked_map={'S_leg_atr': 'leg_atr', 'S_leg_min_bars': 'leg_min_bars',
                   'S_base_min_bars_10': 'base_min_bars',
                   'S_retest_tol_atr': 'retest_tol_atr',
                   'S_break_atr_1': 'break_atr', 'S_shock_max_bars': 'shock_max_bars'},
        outcome_spec={o: ('boolean', '=', 'one')
                      for o in ('shock_up', 'shock_down', 'base', 'retest_high',
                                'retest_low', 'break_up', 'break_down', 'up_run',
                                'down_run')}),
    'phase_count': dict(
        binding='mixed', l1_l3=(('phase_list', '3ATR_legs'),),
        recipe='native_legs_phase_count_v1', unit='count_of_3atr_legs_in_window',
        outcomes=('within', 'exceeds'), cutoff_id='C348_phase_count__scalar6',
        baked_cutoff_ids=('S_leg_atr', 'S_leg_min_bars', 'S_base_min_bars_10',
                          'S_retest_tol_atr', 'S_break_atr_1', 'S_shock_max_bars'),
        baked_map={'S_leg_atr': 'leg_atr', 'S_leg_min_bars': 'leg_min_bars',
                   'S_base_min_bars_10': 'base_min_bars',
                   'S_retest_tol_atr': 'retest_tol_atr',
                   'S_break_atr_1': 'break_atr', 'S_shock_max_bars': 'shock_max_bars'},
        outcome_spec={'within': ('integer_count', '<=', 'cutoff'),
                      'exceeds': ('integer_count', '>', 'cutoff')}),
    'phase_seq3': dict(
        binding='mixed', l1_l3=(('phase_list', '3ATR_legs'),),
        recipe='native_legs_phase_seq3_v1', unit='direction_sequence_of_last_3_legs',
        outcomes=tuple(a + b + c for a in 'ud' for b in 'ud' for c in 'ud') + ('none',),
        cutoff_id=None,
        baked_cutoff_ids=('S_leg_atr', 'S_leg_min_bars', 'S_base_min_bars_10',
                          'S_retest_tol_atr', 'S_break_atr_1', 'S_shock_max_bars'),
        baked_map={'S_leg_atr': 'leg_atr', 'S_leg_min_bars': 'leg_min_bars',
                   'S_base_min_bars_10': 'base_min_bars',
                   'S_retest_tol_atr': 'retest_tol_atr',
                   'S_break_atr_1': 'break_atr', 'S_shock_max_bars': 'shock_max_bars'},
        outcome_spec={o: ('boolean', '=', 'one')
                      for o in tuple(a + b + c for a in 'ud' for b in 'ud'
                                     for c in 'ud') + ('none',)}),
    'len_vs_prev': dict(
        binding='mixed', l1_l3=(('phase_list', '3ATR_legs'),),
        recipe='native_legs_len_vs_prev_v1', unit='last_leg_bar_count_over_prev_leg',
        outcomes=('longer', 'shorter', 'similar'), cutoff_id=None,
        baked_cutoff_ids=('S_leg_atr', 'S_leg_min_bars', 'S_base_min_bars_10',
                          'S_retest_tol_atr', 'S_break_atr_1', 'S_shock_max_bars',
                          'C370_len_vs_prev__scalar0p5', 'C371_len_vs_prev__scalar2'),
        baked_map={'S_leg_atr': 'leg_atr', 'S_leg_min_bars': 'leg_min_bars',
                   'S_base_min_bars_10': 'base_min_bars',
                   'S_retest_tol_atr': 'retest_tol_atr',
                   'S_break_atr_1': 'break_atr', 'S_shock_max_bars': 'shock_max_bars',
                   'C370_len_vs_prev__scalar0p5': 'ratio_low',
                   'C371_len_vs_prev__scalar2': 'ratio_high'},
        outcome_spec={'longer': ('boolean', '=', 'one'),
                      'shorter': ('boolean', '=', 'one'),
                      'similar': ('boolean', '=', 'one')}),
    'size_vs_prev': dict(
        binding='mixed', l1_l3=(('phase_list', '3ATR_legs'),),
        recipe='native_legs_size_vs_prev_v1', unit='last_leg_size_atrs_over_prev_leg',
        outcomes=('longer', 'shorter', 'similar'), cutoff_id=None,
        baked_cutoff_ids=('S_leg_atr', 'S_leg_min_bars', 'S_base_min_bars_10',
                          'S_retest_tol_atr', 'S_break_atr_1', 'S_shock_max_bars',
                          'C379_size_vs_prev__scalar0p5', 'C380_size_vs_prev__scalar2'),
        baked_map={'S_leg_atr': 'leg_atr', 'S_leg_min_bars': 'leg_min_bars',
                   'S_base_min_bars_10': 'base_min_bars',
                   'S_retest_tol_atr': 'retest_tol_atr',
                   'S_break_atr_1': 'break_atr', 'S_shock_max_bars': 'shock_max_bars',
                   'C379_size_vs_prev__scalar0p5': 'ratio_low',
                   'C380_size_vs_prev__scalar2': 'ratio_high'},
        outcome_spec={'longer': ('boolean', '=', 'one'),
                      'shorter': ('boolean', '=', 'one'),
                      'similar': ('boolean', '=', 'one')}),
    'speed_vs_prev': dict(
        binding='mixed', l1_l3=(('phase_list', '3ATR_legs'),),
        recipe='native_legs_speed_vs_prev_v1', unit='last_leg_atrs_per_bar_over_prev',
        outcomes=('faster', 'slower', 'equal'), cutoff_id=None,
        baked_cutoff_ids=('S_leg_atr', 'S_leg_min_bars', 'S_base_min_bars_10',
                          'S_retest_tol_atr', 'S_break_atr_1', 'S_shock_max_bars'),
        baked_map={'S_leg_atr': 'leg_atr', 'S_leg_min_bars': 'leg_min_bars',
                   'S_base_min_bars_10': 'base_min_bars',
                   'S_retest_tol_atr': 'retest_tol_atr',
                   'S_break_atr_1': 'break_atr', 'S_shock_max_bars': 'shock_max_bars'},
        outcome_spec={'faster': ('boolean', '=', 'one'),
                      'slower': ('boolean', '=', 'one'),
                      'equal': ('boolean', '=', 'one')}),
    'vol_vs_prev': dict(
        binding='band', mirror=True, l1_l3=(('phase_list', '3ATR_legs'),),
        recipe='native_legs_vol_vs_prev_v1', unit='last_leg_mean_volume_over_prev_leg',
        outcomes=('heavier', 'lighter', 'similar'), cutoff_id='S_ratio_band_1p3',
        baked_cutoff_ids=('S_leg_atr', 'S_leg_min_bars', 'S_base_min_bars_10',
                          'S_retest_tol_atr', 'S_break_atr_1', 'S_shock_max_bars'),
        baked_map={'S_leg_atr': 'leg_atr', 'S_leg_min_bars': 'leg_min_bars',
                   'S_base_min_bars_10': 'base_min_bars',
                   'S_retest_tol_atr': 'retest_tol_atr',
                   'S_break_atr_1': 'break_atr', 'S_shock_max_bars': 'shock_max_bars'},
        transform_by_outcome={'heavier': 'identity', 'lighter': 'identity',
                              'similar': 'mirror_min'},
        comparator_by_outcome={'heavier': '>', 'lighter': '<', 'similar': '>='}),
    'pump_fade_cycles': dict(
        binding='mixed', l1_l3=(('phase_list', '3ATR_legs'),),
        recipe='native_legs_pump_fade_cycles_v1', unit='count_of_pump_then_fade_leg_pairs',
        outcomes=('within', 'exceeds'), cutoff_id='C406_pump_fade_cycles__scalar2',
        baked_cutoff_ids=('S_leg_atr', 'S_leg_min_bars', 'S_base_min_bars_10',
                          'S_retest_tol_atr', 'S_break_atr_1', 'S_shock_max_bars',
                          'C405_pump_fade_cycles__pct50'),
        baked_map={'S_leg_atr': 'leg_atr', 'S_leg_min_bars': 'leg_min_bars',
                   'S_base_min_bars_10': 'base_min_bars',
                   'S_retest_tol_atr': 'retest_tol_atr',
                   'S_break_atr_1': 'break_atr', 'S_shock_max_bars': 'shock_max_bars',
                   'C405_pump_fade_cycles__pct50': 'fade_pct'},
        outcome_spec={'within': ('integer_count', '<=', 'cutoff'),
                      'exceeds': ('integer_count', '>', 'cutoff')}),
    'flag': dict(
        binding='mixed',
        recipe='native_flag_v1', unit='strict_flag_completed_at_d_minus_1',
        outcomes=('bull', 'bear', 'none'), cutoff_id=None,
        baked_cutoff_ids=('S_leg_atr', 'C017_flag__pct25', 'C018_flag__pct50',
                          'S_pivot_k_min', 'S_pivot_k_divisor'),
        baked_map={'S_leg_atr': 'pole_atr', 'C017_flag__pct25': 'min_retrace_pct',
                   'C018_flag__pct50': 'max_retrace_pct',
                   'S_pivot_k_min': 'pivot_k_min_ctx',
                   'S_pivot_k_divisor': 'pivot_k_divisor_ctx'},
        outcome_spec={'bull': ('boolean', '=', 'one'),
                      'bear': ('boolean', '=', 'one'),
                      'none': ('boolean', '=', 'one')}),
    'cup_handle': dict(
        binding='mixed',
        recipe='native_cup_handle_v1', unit='strict_cup_and_handle_in_window',
        outcomes=('yes', 'no'), cutoff_id=None,
        baked_cutoff_ids=('C008_cup_handle__pct3', 'C009_cup_handle__pct15',
                          'C011_cup_handle__scalar20', 'C012_cup_handle__pct50',
                          'S_pivot_k_min', 'S_pivot_k_divisor'),
        baked_map={'C008_cup_handle__pct3': 'min_depth_pct',
                   'C009_cup_handle__pct15': 'min_handle_pct',
                   'C011_cup_handle__scalar20': 'min_window_bars',
                   'C012_cup_handle__pct50': 'middle_band_pct',
                   'S_pivot_k_min': 'handle_min_bars',
                   'S_pivot_k_divisor': 'pivot_k_divisor_ctx'},
        outcome_spec={'yes': ('boolean', '=', 'one'),
                      'no': ('boolean', '=', 'one')}),
    # ---- batch 22 (ruling part 2 #4-#8, approved 2026-11-01): extremes,
    # unfilled-gap, magnet and follow-through families. Scan/history
    # lengths consume the registered dials where present; rows with no
    # scan dial carry the documented 252 constant (precedent:
    # native_updown_vs_past_v1). ----
    'touch_52w': dict(
        binding='mixed', l1_l3=(('extremes', '52w_range'),),
        recipe='native_touch_52w_v1', unit='window_extreme_reaches_trailing_high_or_low',
        outcomes=('high', 'low', 'none'), cutoff_id=None,
        baked_cutoff_ids=('C212_touch_52w__scalar252',),
        baked_map={'C212_touch_52w__scalar252': 'hist_bars'},
        outcome_spec={'high': ('boolean', '=', 'one'),
                      'low': ('boolean', '=', 'one'),
                      'none': ('boolean', '=', 'one')}),
    'new_extreme': dict(
        binding='mixed', l1_l3=(('extremes', 'new_highs_lows'),),
        recipe='native_new_extreme_v1', unit='window_extreme_exceeds_pre_window_reference',
        outcomes=('high', 'low', 'both', 'none'), cutoff_id=None,
        baked_cutoff_ids=('C128_new_extreme__bars60',),
        baked_map={'C128_new_extreme__bars60': 'ref_bars'},
        outcome_spec={'high': ('boolean', '=', 'one'),
                      'low': ('boolean', '=', 'one'),
                      'both': ('boolean', '=', 'one'),
                      'none': ('boolean', '=', 'one')}),
    'gap_side': dict(
        binding='mixed', l1_l3=(('support_resistance', 'unfilled_gaps'),),
        recipe='native_gap_side_v1', unit='currently_open_gap_side_in_scan',
        outcomes=('above', 'below', 'both', 'none'), cutoff_id=None,
        const_extra={'scan_bars': '252'},
        outcome_spec={'above': ('boolean', '=', 'one'),
                      'below': ('boolean', '=', 'one'),
                      'both': ('boolean', '=', 'one'),
                      'none': ('boolean', '=', 'one')}),
    'gap_count': dict(
        binding='mixed', l1_l3=(('support_resistance', 'unfilled_gaps'),),
        recipe='native_gap_count_v1', unit='open_gap_count_by_side_bucket',
        outcomes=('above_0', 'above_1', 'above_many',
                  'below_0', 'below_1', 'below_many'), cutoff_id=None,
        baked_cutoff_ids=('S_count_many',),
        baked_map={'S_count_many': 'count_many'},
        const_extra={'scan_bars': '252'},
        outcome_spec={o: ('boolean', '=', 'one')
                      for o in ('above_0', 'above_1', 'above_many',
                                'below_0', 'below_1', 'below_many')}),
    'gap_age': dict(
        binding='mixed', l1_l3=(('support_resistance', 'unfilled_gaps'),),
        recipe='native_gap_age_v1', unit='age_of_most_recent_open_gap_bucket',
        outcomes=('fresh', 'mid', 'old', 'none'), cutoff_id=None,
        baked_cutoff_ids=('S_osc_zone_low', 'C293_gap_age__scalar60',
                          'C294_gap_age__bars60'),
        baked_map={'S_osc_zone_low': 'age_low', 'C293_gap_age__scalar60': 'age_high',
                   'C294_gap_age__bars60': 'scan_bars'},
        outcome_spec={'fresh': ('boolean', '=', 'one'),
                      'mid': ('boolean', '=', 'one'),
                      'old': ('boolean', '=', 'one'),
                      'none': ('boolean', '=', 'one')}),
    'partial_fill': dict(
        binding='mixed', l1_l3=(('support_resistance', 'unfilled_gaps'),),
        recipe='native_partial_fill_v1', unit='fill_bucket_of_most_recent_gap_by_side',
        outcomes=tuple(s + '_' + b for s in ('above', 'below')
                       for b in ('low', 'mid', 'high', 'filled')), cutoff_id=None,
        baked_cutoff_ids=('C283_partial_fill__pct25', 'C284_partial_fill__scalar25',
                          'C285_partial_fill__pct75'),
        baked_map={'C283_partial_fill__pct25': 'fill_low_pct',
                   'C284_partial_fill__scalar25': 'scan_bars',
                   'C285_partial_fill__pct75': 'fill_high_pct'},
        outcome_spec={o: ('boolean', '=', 'one')
                      for o in tuple(s + '_' + b for s in ('above', 'below')
                                     for b in ('low', 'mid', 'high', 'filled'))}),
    'magnet': dict(
        binding='mixed', l1_l3=(('support_resistance', 'round_numbers(merged price level)'),),
        recipe='native_magnet_v1', unit='window_closes_clustered_at_round_level',
        outcomes=('yes', 'no'), cutoff_id=None,
        baked_cutoff_ids=('C296_magnet__scalar3', 'C297_magnet__pct1'),
        baked_map={'C296_magnet__scalar3': 'min_touches',
                   'C297_magnet__pct1': 'tol_pct'},
        outcome_spec={'yes': ('boolean', '=', 'one'),
                      'no': ('boolean', '=', 'one')}),
    'follow_through': dict(
        binding='mixed', l1_l3=(('extremes', 'new_highs_lows'),),
        recipe='native_follow_through_v1', unit='new_high_follow_through_within_bars',
        outcomes=('yes', 'no', 'no_new_high'), cutoff_id=None,
        baked_cutoff_ids=('C135_follow_through__bars3',),
        baked_map={'C135_follow_through__bars3': 'ft_bars'},
        outcome_spec={'yes': ('boolean', '=', 'one'),
                      'no': ('boolean', '=', 'one'),
                      'no_new_high': ('boolean', '=', 'one')}),
    'reentry': dict(
        binding='mixed', l1_l3=(('range_position', 'Bollinger20_2'),),
        recipe='native_bb_reentry_v1',
        unit='most_recent_completed_reentry_into_bollinger20_2',
        outcomes=('from_below', 'from_above', 'none'), cutoff_id=None,
        outcome_spec={'from_below': ('boolean', '=', 'one'),
                      'from_above': ('boolean', '=', 'one'),
                      'none': ('boolean', '=', 'one')}),
    'band_walk': dict(
        binding='mixed', l1_l3=(('range_position', 'Bollinger20_2'),),
        recipe='native_bb_band_walk_v1',
        unit='longest_run_of_closes_outside_bollinger20_2_band',
        outcomes=('upper', 'lower', 'none'), cutoff_id=None,
        baked_cutoff_ids=('C109_band_walk__bars3',),
        baked_map={'C109_band_walk__bars3': 'run_min'},
        outcome_spec={'upper': ('boolean', '=', 'one'),
                      'lower': ('boolean', '=', 'one'),
                      'none': ('boolean', '=', 'one')}),
    'pctb_path': dict(
        binding='mixed', l1_l3=(('range_position', 'Bollinger20_2'),),
        recipe='native_bb_pctb_path_v1',
        unit='pctb_change_across_window_bollinger20_2',
        outcomes=('rising', 'falling', 'flat'), cutoff_id=None,
        outcome_spec={'rising': ('boolean', '=', 'one'),
                      'falling': ('boolean', '=', 'one'),
                      'flat': ('boolean', '=', 'one')}),
    'time_upper': dict(
        binding='mixed', l1_l3=(('range_position', 'Bollinger20_2'),),
        recipe='native_bb_time_upper_v1',
        unit='share_of_window_closes_above_pctb_line',
        outcomes=('upper', 'lower', 'balanced'), cutoff_id=None,
        baked_cutoff_ids=('C110_time_upper__scalar0p5',),
        baked_map={'C110_time_upper__scalar0p5': 'pctb_line'},
        outcome_spec={'upper': ('boolean', '=', 'one'),
                      'lower': ('boolean', '=', 'one'),
                      'balanced': ('boolean', '=', 'one')}),
    'fail_shape': dict(
        binding='mixed', l1_l3=(('range_position', 'Donchian20'),),
        recipe='native_donchian_fail_shape_v1',
        unit='donchian20_breakout_fail_shape_by_maturity',
        outcomes=('bull_same_day', 'bull_multi_day', 'bear_same_day',
                  'bear_multi_day', 'none'), cutoff_id=None,
        baked_cutoff_ids=('C118_fail_shape__scalar2',),
        baked_map={'C118_fail_shape__scalar2': 'multi_min'},
        outcome_spec={o: ('boolean', '=', 'one') for o in
                      ('bull_same_day', 'bull_multi_day', 'bear_same_day',
                       'bear_multi_day', 'none')}),
    'range_max_position': dict(
        binding='mixed', l1_l3=(('volatility', 'ATR14'),),
        recipe='native_atr_range_max_position_v1',
        unit='window_tercile_of_widest_range_bar',
        outcomes=('start', 'middle', 'end'), cutoff_id=None,
        outcome_spec={'start': ('boolean', '=', 'one'),
                      'middle': ('boolean', '=', 'one'),
                      'end': ('boolean', '=', 'one')}),
    'vol_direction_link': dict(
        binding='mixed', l1_l3=(('volatility', 'ATR14'),),
        recipe='native_atr_vol_direction_link_v1',
        unit='down_vs_up_day_total_volume_balance_over_window',
        outcomes=('down_vol', 'up_vol', 'neutral'), cutoff_id=None,
        outcome_spec={'down_vol': ('boolean', '=', 'one'),
                      'up_vol': ('boolean', '=', 'one'),
                      'neutral': ('boolean', '=', 'one')}),
    # ---- batch 24 (ruling part 3 #16-#26, approved 2026-11-01): ADX14/DI
    # and Ichimoku families on the standard constants (ADX/DI Wilder 14;
    # Ichimoku 9/26/52 with the 26-bar projection offset). ----
    'adx_slope': dict(
        binding='mixed', l1_l3=(('momentum', 'ADX14'),),
        recipe='native_adx_slope_v1',
        unit='adx14_change_across_window',
        outcomes=('rising', 'falling', 'flat'), cutoff_id=None,
        outcome_spec={'rising': ('boolean', '=', 'one'),
                      'falling': ('boolean', '=', 'one'),
                      'flat': ('boolean', '=', 'one')}),
    'di_cross': dict(
        binding='mixed', l1_l3=(('momentum', 'ADX14'),),
        recipe='native_adx_di_cross_v1',
        unit='latest_plus_di_minus_di_cross_confirmed_at_d_minus_1',
        outcomes=('bull', 'bear', 'none'), cutoff_id=None,
        outcome_spec={'bull': ('boolean', '=', 'one'),
                      'bear': ('boolean', '=', 'one'),
                      'none': ('boolean', '=', 'one')}),
    'peak_turn': dict(
        binding='mixed', l1_l3=(('momentum', 'ADX14'),),
        recipe='native_adx_peak_turn_v1',
        unit='most_recent_adx_local_peak_followed_by_two_declining_bars',
        outcomes=('yes', 'no'), cutoff_id=None,
        outcome_spec={'yes': ('boolean', '=', 'one'),
                      'no': ('boolean', '=', 'one')}),
    'time_trending': dict(
        binding='mixed', l1_l3=(('momentum', 'ADX14'),),
        recipe='native_adx_time_trending_v1',
        unit='share_of_window_bars_with_adx_above_line',
        outcomes=('most', 'some', 'none'), cutoff_id=None,
        baked_cutoff_ids=('C238_time_trending__scalar25',),
        baked_map={'C238_time_trending__scalar25': 'adx_line'},
        outcome_spec={'most': ('boolean', '=', 'one'),
                      'some': ('boolean', '=', 'one'),
                      'none': ('boolean', '=', 'one')}),
    'trend_strength_route': dict(
        binding='mixed', l1_l3=(('momentum', 'ADX14'),),
        recipe='native_adx_trend_strength_route_v1',
        unit='adx_strength_zone_start_to_end_pair',
        outcomes=tuple(z0 + '_' + z1
                       for z0 in ('trending', 'mid', 'weak')
                       for z1 in ('trending', 'mid', 'weak')),
        cutoff_id=None,
        baked_cutoff_ids=('C236_trend_strength_route__scalar25',
                          'C237_trend_strength_route__scalar15'),
        baked_map={'C236_trend_strength_route__scalar25': 'trend_line',
                   'C237_trend_strength_route__scalar15': 'weak_line'},
        outcome_spec={o: ('boolean', '=', 'one')
                      for o in tuple(z0 + '_' + z1
                                     for z0 in ('trending', 'mid', 'weak')
                                     for z1 in ('trending', 'mid', 'weak'))}),
    'tk_cross': dict(
        binding='mixed', l1_l3=(('momentum', 'Ichimoku'),),
        recipe='native_ichimoku_tk_cross_v1',
        unit='latest_tenkan_kijun_cross_confirmed_at_d_minus_1',
        outcomes=('bull', 'bear', 'none'), cutoff_id=None,
        outcome_spec={'bull': ('boolean', '=', 'one'),
                      'bear': ('boolean', '=', 'one'),
                      'none': ('boolean', '=', 'one')}),
    'cloud_twist': dict(
        binding='mixed', l1_l3=(('momentum', 'Ichimoku'),),
        recipe='native_ichimoku_cloud_twist_v1',
        unit='latest_senkou_a_b_twist_in_visible_cloud_span',
        outcomes=('bull', 'bear', 'none'), cutoff_id=None,
        outcome_spec={'bull': ('boolean', '=', 'one'),
                      'bear': ('boolean', '=', 'one'),
                      'none': ('boolean', '=', 'one')}),
    'cloud_route': dict(
        binding='mixed', l1_l3=(('momentum', 'Ichimoku'),),
        recipe='native_ichimoku_cloud_route_v1',
        unit='close_vs_cloud_position_start_to_end_pair',
        outcomes=tuple(p0 + '_' + p1
                       for p0 in ('above', 'inside', 'below')
                       for p1 in ('above', 'inside', 'below')),
        cutoff_id=None,
        outcome_spec={o: ('boolean', '=', 'one')
                      for o in tuple(p0 + '_' + p1
                                     for p0 in ('above', 'inside', 'below')
                                     for p1 in ('above', 'inside', 'below'))}),
    'time_above': dict(
        binding='mixed', l1_l3=(('momentum', 'Ichimoku'),),
        recipe='native_ichimoku_time_above_v1',
        unit='share_of_window_closes_above_cloud_top',
        outcomes=('most', 'some', 'none'), cutoff_id=None,
        outcome_spec={'most': ('boolean', '=', 'one'),
                      'some': ('boolean', '=', 'one'),
                      'none': ('boolean', '=', 'one')}),
    'kijun_tests': dict(
        binding='mixed', l1_l3=(('momentum', 'Ichimoku'),),
        recipe='native_ichimoku_kijun_tests_v1',
        unit='most_recent_kijun_straddle_test_outcome',
        outcomes=('support_held', 'resistance_held', 'broke', 'none'),
        cutoff_id=None,
        outcome_spec={'support_held': ('boolean', '=', 'one'),
                      'resistance_held': ('boolean', '=', 'one'),
                      'broke': ('boolean', '=', 'one'),
                      'none': ('boolean', '=', 'one')}),
    'chikou_route': dict(
        binding='mixed', l1_l3=(('momentum', 'Ichimoku'),),
        recipe='native_ichimoku_chikou_route_v1',
        unit='chikou_side_change_across_window',
        outcomes=('improving', 'worsening', 'same'), cutoff_id=None,
        outcome_spec={'improving': ('boolean', '=', 'one'),
                      'worsening': ('boolean', '=', 'one'),
                      'same': ('boolean', '=', 'one')}),
    # ---- batch 25 (ruling part 4 #27-#31, approved 2026-11-01): Donchian
    # remainder, tail events, new-high/low counts. ----
    'time_top': dict(
        binding='mixed',
        l1_l3=(('range_position', 'Donchian20'),
               ('range_position', 'HiLo_window')),
        recipe='native_donchian_time_top_v1',
        unit='share_of_window_closes_in_top_tertile_of_prior_20_channel',
        outcomes=('most', 'some', 'none'), cutoff_id=None,
        outcome_spec={'most': ('boolean', '=', 'one'),
                      'some': ('boolean', '=', 'one'),
                      'none': ('boolean', '=', 'one')}),
    'midline_cross': dict(
        binding='mixed',
        l1_l3=(('range_position', 'Donchian20'),
               ('range_position', 'HiLo_window')),
        recipe='native_donchian_midline_cross_v1',
        unit='channel_midline_cross_directions_in_window',
        outcomes=('up', 'down', 'both', 'none'), cutoff_id=None,
        outcome_spec={'up': ('boolean', '=', 'one'),
                      'down': ('boolean', '=', 'one'),
                      'both': ('boolean', '=', 'one'),
                      'none': ('boolean', '=', 'one')}),
    'failed_break': dict(
        binding='mixed',
        l1_l3=(('range_position', 'Donchian20'),
               ('range_position', 'HiLo_window')),
        recipe='native_donchian_failed_break_v1',
        unit='latest_same_bar_failed_channel_break_trap',
        outcomes=('bull_trap', 'bear_trap', 'none'), cutoff_id=None,
        outcome_spec={'bull_trap': ('boolean', '=', 'one'),
                      'bear_trap': ('boolean', '=', 'one'),
                      'none': ('boolean', '=', 'one')}),
    'tail_event': dict(
        binding='mixed', l1_l3=(('return_path', 'daily_returns'),),
        recipe='native_tail_event_v1',
        unit='window_return_tail_beyond_prior_60_return_sigma',
        outcomes=('up', 'down', 'none'), cutoff_id=None,
        baked_cutoff_ids=('C304_tail_event__sigma3',),
        baked_map={'C304_tail_event__sigma3': 'sigma_mult'},
        outcome_spec={'up': ('boolean', '=', 'one'),
                      'down': ('boolean', '=', 'one'),
                      'none': ('boolean', '=', 'one')}),
    'count': dict(
        binding='mixed', l1_l3=(('extremes', 'new_highs_lows'),),
        recipe='native_extreme_count_v1',
        unit='count_of_252_history_new_high_bars_in_window',
        outcomes=('zero', 'low_band', 'high_band'), cutoff_id=None,
        baked_cutoff_ids=('C131_count__scalar2',),
        baked_map={'C131_count__scalar2': 'count_edge'},
        outcome_spec={'zero': ('boolean', '=', 'one'),
                      'low_band': ('boolean', '=', 'one'),
                      'high_band': ('boolean', '=', 'one')}),
    # ---- batch 26 (ruling part 4 #32-#34, approved 2026-11-01): candle
    # pattern mixes, close-location route, size vs chart. ----
    'pattern_1d_mix': dict(
        binding='mixed', l1_l3=(('candles', 'OHLC'),),
        recipe='native_pattern_1d_mix_v1',
        unit='dominant_one_bar_pattern_in_window',
        outcomes=('hammer', 'shooting_star', 'doji', 'spinning_top',
                  'marubozu', 'none'), cutoff_id=None,
        outcome_spec={o: ('boolean', '=', 'one')
                      for o in ('hammer', 'shooting_star', 'doji',
                                'spinning_top', 'marubozu', 'none')}),
    'pattern_2d_mix': dict(
        binding='mixed', l1_l3=(('candles', 'OHLC'),),
        recipe='native_pattern_2d_mix_v1',
        unit='dominant_two_bar_pattern_in_window',
        outcomes=('bull_engulf', 'piercing', 'bull_harami',
                  'bear_engulf', 'dark_cloud', 'bear_harami', 'none'),
        cutoff_id=None,
        outcome_spec={o: ('boolean', '=', 'one')
                      for o in ('bull_engulf', 'piercing', 'bull_harami',
                                'bear_engulf', 'dark_cloud', 'bear_harami',
                                'none')}),
    'pattern_3d_seen': dict(
        binding='mixed', l1_l3=(('candles', 'OHLC'),),
        recipe='native_pattern_3d_seen_v1',
        unit='dominant_three_bar_pattern_and_window_position',
        outcomes=tuple(k + '_' + side
                       for k in ('three_white_soldiers', 'morning_star',
                                 'three_black_crows', 'evening_star')
                       for side in ('early', 'late')) + ('none',),
        cutoff_id=None,
        outcome_spec={o: ('boolean', '=', 'one')
                      for o in tuple(k + '_' + side
                                     for k in ('three_white_soldiers',
                                               'morning_star',
                                               'three_black_crows',
                                               'evening_star')
                                     for side in ('early', 'late'))
                      + ('none',)}),
    'close_location_route': dict(
        binding='mixed', l1_l3=(('candles', 'OHLC'),),
        recipe='native_close_location_route_v1',
        unit='close_location_majority_class_and_second_half_route',
        outcomes=tuple(c0 + '_' + r0
                       for c0 in ('near_high', 'near_low', 'mixed')
                       for r0 in ('improving', 'worsening', 'steady')),
        cutoff_id=None,
        outcome_spec={o: ('boolean', '=', 'one')
                      for o in tuple(c0 + '_' + r0
                                     for c0 in ('near_high', 'near_low',
                                                'mixed')
                                     for r0 in ('improving', 'worsening',
                                                'steady'))}),
    'size_vs_chart': dict(
        binding='mixed', l1_l3=(('candles', 'OHLC'),),
        recipe='native_size_vs_chart_v1',
        unit='window_body_size_vs_prior_252_mean',
        outcomes=('larger', 'similar', 'smaller'), cutoff_id=None,
        baked_cutoff_ids=('S_ratio_band_1p25',),
        baked_map={'S_ratio_band_1p25': 'ratio_band'},
        outcome_spec={'larger': ('boolean', '=', 'one'),
                      'similar': ('boolean', '=', 'one'),
                      'smaller': ('boolean', '=', 'one')}),
    # ---- batch 27 (ruling part 4 #35-#38, approved 2026-11-01): unusual
    # runs, gap give-back, round-level crosses, MA touch order. ----
    'run_unusual': dict(
        binding='mixed', l1_l3=(('candles', 'OHLC'),),
        recipe='native_run_unusual_v1',
        unit='window_longest_same_colour_run_vs_prior_252_run_p90',
        outcomes=('unusual', 'typical'), cutoff_id=None,
        outcome_spec={'unusual': ('boolean', '=', 'one'),
                      'typical': ('boolean', '=', 'one')}),
    'gap_given_back': dict(
        binding='mixed', l1_l3=(('candles', 'OHLC'),),
        recipe='native_gap_given_back_v1',
        unit='latest_window_gap_give_back_state_by_side',
        outcomes=('up_held', 'up_partial', 'up_given_back',
                  'down_held', 'down_partial', 'down_given_back', 'none'),
        cutoff_id=None,
        outcome_spec={o: ('boolean', '=', 'one')
                      for o in ('up_held', 'up_partial', 'up_given_back',
                                'down_held', 'down_partial', 'down_given_back',
                                'none')}),
    'cross_round': dict(
        binding='mixed',
        l1_l3=(('support_resistance', 'round_numbers(merged price level)'),),
        recipe='native_cross_round_v1',
        unit='latest_round_level_cross_direction_in_window',
        outcomes=('up', 'down', 'none'), cutoff_id=None,
        outcome_spec={'up': ('boolean', '=', 'one'),
                      'down': ('boolean', '=', 'one'),
                      'none': ('boolean', '=', 'one')}),
    'touch_order': dict(
        binding='mixed',
        l1_l3=(('moving_averages', 'SMA20'), ('moving_averages', 'SMA50'),
               ('moving_averages', 'SMA200'), ('moving_averages', 'EMA21')),
        recipe='native_touch_order_v1',
        unit='first_vs_latest_ma_touch_fate_by_ma_trend',
        outcomes=('rising_first_held', 'rising_later_held', 'rising_broke',
                  'falling_first_rejected', 'falling_later_rejected',
                  'falling_reclaimed', 'none'),
        cutoff_id=None,
        l3_map={'SMA20': {'ma_kind': 'SMA', 'ma_period': '20'},
                'SMA50': {'ma_kind': 'SMA', 'ma_period': '50'},
                'SMA200': {'ma_kind': 'SMA', 'ma_period': '200'},
                'EMA21': {'ma_kind': 'EMA', 'ma_period': '21'}},
        outcome_spec={o: ('boolean', '=', 'one')
                      for o in ('rising_first_held', 'rising_later_held',
                                'rising_broke', 'falling_first_rejected',
                                'falling_later_rejected', 'falling_reclaimed',
                                'none')}),
    # ---- batch 27 continued (ruling part 4 #39-#42, approved 2026-11-01):
    # stack-flip age, 52w rejection, current-level touch fate, wick
    # evolution. ----
    'days_since_partial_flip': dict(
        binding='mixed',
        l1_l3=(('moving_averages', 'MA_group(10/20/50/200)'),),
        recipe='native_days_since_partial_flip_v1',
        unit='bars_since_ma_group_stack_state_last_changed_bucket',
        outcomes=('lt5', 'b5_20', 'gt20', 'none'), cutoff_id=None,
        baked_cutoff_ids=('S_age_recent_bars', 'S_age_old_bars'),
        baked_map={'S_age_recent_bars': 'age_recent',
                   'S_age_old_bars': 'age_old'},
        outcome_spec={o: ('boolean', '=', 'one')
                      for o in ('lt5', 'b5_20', 'gt20', 'none')}),
    'rejection': dict(
        binding='mixed', l1_l3=(('extremes', '52w_range'),),
        recipe='native_rejection_v1',
        unit='window_touch_of_trailing_reference_high_then_atr_fall_boolean',
        outcomes=('yes', 'no'), cutoff_id=None,
        baked_cutoff_ids=('S_break_atr_2', 'C215_rejection__scalar252'),
        baked_map={'S_break_atr_2': 'break_atr',
                   'C215_rejection__scalar252': 'hist_bars'},
        outcome_spec={'yes': ('boolean', '=', 'one'),
                      'no': ('boolean', '=', 'one')}),
    'current_level_touches': dict(
        binding='mixed',
        l1_l3=(('support_resistance', 'prior_pivots'),),
        recipe='native_current_level_touches_v1',
        unit='window_touches_of_current_level_and_their_fate_buckets',
        outcomes=('none', '1-2_held', '3+_held', 'broke_up_after_1-2',
                  'broke_up_after_3+', 'broke_down_after_1-2',
                  'broke_down_after_3+'), cutoff_id=None,
        baked_cutoff_ids=('S_retest_tol_atr',
                          'C264_current_level_touches__scalar2',
                          'C265_current_level_touches__scalar3',
                          'C266_current_level_touches__atr1',
                          'C267_current_level_touches__bars3'),
        baked_map={'S_retest_tol_atr': 'retest_tol',
                   'C264_current_level_touches__scalar2': 'count_edge',
                   'C267_current_level_touches__bars3': 'fate_bars'},
        outcome_spec={o: ('boolean', '=', 'one') for o in
                      ('none', '1-2_held', '3+_held', 'broke_up_after_1-2',
                       'broke_up_after_3+', 'broke_down_after_1-2',
                       'broke_down_after_3+')}),
    'wick_evolution': dict(
        binding='mixed', l1_l3=(('candles', 'OHLC'),),
        recipe='native_wick_evolution_v1',
        unit='segment_wick_and_body_evolution_vs_window_extreme',
        outcomes=('lower_wicks_longer_near_low', 'upper_wicks_longer_near_high',
                  'bodies_shrinking_near_extreme', 'none'), cutoff_id=None,
        baked_cutoff_ids=('C024_wick_evolution__bars5',),
        baked_map={'C024_wick_evolution__bars5': 'segment_bars'},
        outcome_spec={o: ('boolean', '=', 'one') for o in
                      ('lower_wicks_longer_near_low',
                       'upper_wicks_longer_near_high',
                       'bodies_shrinking_near_extreme', 'none')}),
    'spike': dict(
        binding='mixed', l1_l3=(('volume', 'RVOL20'),),
        recipe='native_volume_spike_v1',
        unit='earliest_volume_spike_over_baseline_median',
        outcomes=('yes_early', 'yes_late', 'no'),
        cutoff_id=None,
        baked_cutoff_ids=('C031_spike__bars50', 'S_vol_spike_mult'),
        baked_map={'C031_spike__bars50': 'spike_baseline_bars',
                   'S_vol_spike_mult': 'spike_mult'},
        outcome_spec={'yes_early': ('boolean', '=', 'one'),
                      'yes_late': ('boolean', '=', 'one'),
                      'no': ('boolean', '=', 'one')}),
    'maxvol_wick': dict(
        binding='mixed', l1_l3=(('volume', 'RVOL20'),),
        recipe='native_maxvol_wick_v1',
        unit='wick_size_on_max_volume_bar_over_atr14',
        outcomes=('bull_wick', 'bear_wick', 'small'), cutoff_id=None,
        baked_cutoff_ids=('C047_maxvol_wick__atr1',),
        baked_map={'C047_maxvol_wick__atr1': 'maxvol_wick_atr'},
        outcome_spec={'bull_wick': ('boolean', '=', 'one'),
                      'bear_wick': ('boolean', '=', 'one'),
                      'small': ('boolean', '=', 'one')}),
    'pullback_vs_run_volume': dict(
        binding='splitband', mirror=True, l1_l3=(('volume', 'RVOL20'),),
        recipe='native_pullback_run_volume_ratio_v1',
        unit='mean_pullback_volume_over_mean_leg_volume',
        outcomes=('bull_lighter', 'bull_similar', 'bull_heavier',
                  'bear_lighter', 'bear_similar', 'bear_heavier'),
        cutoff_id='S_ratio_band_1p3',
        feature_key_by_outcome={
            'bull_lighter': 'bull_ratio', 'bull_similar': 'bull_ratio',
            'bull_heavier': 'bull_ratio', 'bear_lighter': 'bear_ratio',
            'bear_similar': 'bear_ratio', 'bear_heavier': 'bear_ratio'},
        transform_by_outcome={
            'bull_lighter': 'identity', 'bull_similar': 'mirror_min',
            'bull_heavier': 'identity', 'bear_lighter': 'identity',
            'bear_similar': 'mirror_min', 'bear_heavier': 'identity'},
        comparator_by_outcome={
            'bull_lighter': '<', 'bull_similar': '>=', 'bull_heavier': '>',
            'bear_lighter': '<', 'bear_similar': '>=', 'bear_heavier': '>'}),
    'rsi_floor': dict(
        binding='mixed',
        l1_l3=tuple(('overbought_oversold', 'RSI' + str(n)) for n in (6, 12, 14, 24)),
        recipe='native_rsi_floor_v1', unit='minimum_window_rsi_threshold_code',
        outcomes=('below_extreme', 'low_band', 'mid_band', 'high_band'),
        cutoff_id=None,
        baked_cutoff_ids=('S_rsi_extreme_low', 'C221_rsi_floor__scalar40',
                          'C222_rsi_floor__scalar50'),
        baked_map={'S_rsi_extreme_low': 'rsi_t1',
                   'C221_rsi_floor__scalar40': 'rsi_t2',
                   'C222_rsi_floor__scalar50': 'rsi_t3'},
        l3_map={'RSI6': {'rsi_period': '6'}, 'RSI12': {'rsi_period': '12'},
                'RSI14': {'rsi_period': '14'}, 'RSI24': {'rsi_period': '24'}},
        outcome_spec={'below_extreme': ('integer_count', '=', 'code0'),
                      'low_band': ('integer_count', '=', 'code1'),
                      'mid_band': ('integer_count', '=', 'code2'),
                      'high_band': ('integer_count', '=', 'code3')}),
    'rsi_ceiling': dict(
        binding='mixed',
        l1_l3=tuple(('overbought_oversold', 'RSI' + str(n)) for n in (6, 12, 14, 24)),
        recipe='native_rsi_ceiling_v1', unit='maximum_window_rsi_threshold_code',
        outcomes=('above_extreme', 'high_band', 'mid_band', 'low_band'),
        cutoff_id=None,
        baked_cutoff_ids=('S_rsi_extreme_high', 'C224_rsi_ceiling__scalar60',
                          'C225_rsi_ceiling__scalar50'),
        baked_map={'S_rsi_extreme_high': 'rsi_t1',
                   'C224_rsi_ceiling__scalar60': 'rsi_t2',
                   'C225_rsi_ceiling__scalar50': 'rsi_t3'},
        l3_map={'RSI6': {'rsi_period': '6'}, 'RSI12': {'rsi_period': '12'},
                'RSI14': {'rsi_period': '14'}, 'RSI24': {'rsi_period': '24'}},
        outcome_spec={'above_extreme': ('integer_count', '=', 'code3'),
                      'high_band': ('integer_count', '=', 'code2'),
                      'mid_band': ('integer_count', '=', 'code1'),
                      'low_band': ('integer_count', '=', 'code0')}),
    'fresh_cross': dict(
        binding='mixed',
        l1_l3=(('moving_averages', 'SMA20'), ('moving_averages', 'SMA50'),
               ('moving_averages', 'SMA200'), ('moving_averages', 'EMA21')),
        recipe='native_ma_cross_v1', unit='close_ma_cross_events_in_window',
        outcomes=('up', 'down', 'both', 'none'), cutoff_id=None,
        l3_map={'SMA20': {'ma_kind': 'SMA', 'ma_period': '20'},
                'SMA50': {'ma_kind': 'SMA', 'ma_period': '50'},
                'SMA200': {'ma_kind': 'SMA', 'ma_period': '200'},
                'EMA21': {'ma_kind': 'EMA', 'ma_period': '21'}},
        outcome_spec={'up': ('boolean', '=', 'one'), 'down': ('boolean', '=', 'one'),
                      'both': ('boolean', '=', 'one'), 'none': ('boolean', '=', 'one')}),
    'slope': dict(
        binding='band', mirror=False,
        l1_l3=(('moving_averages', 'SMA20'), ('moving_averages', 'SMA50'),
               ('moving_averages', 'SMA200'), ('moving_averages', 'EMA21')),
        recipe='native_ma_slope_v1',
        unit='ma_pct_change_from_window_first_bar_to_last_bar',
        outcomes=('up', 'down', 'flat'), cutoff_id='C091_slope__pct1',
        l3_map={'SMA20': {'ma_kind': 'SMA', 'ma_period': '20'},
                'SMA50': {'ma_kind': 'SMA', 'ma_period': '50'},
                'SMA200': {'ma_kind': 'SMA', 'ma_period': '200'},
                'EMA21': {'ma_kind': 'EMA', 'ma_period': '21'}},
        transform_by_outcome={'up': 'identity', 'down': 'identity', 'flat': 'abs'},
        comparator_by_outcome={'up': '>', 'down': '<', 'flat': '<='}),
    'cross_event': dict(
        binding='mixed',
        l1_l3=(('overbought_oversold', 'RSI6'), ('overbought_oversold', 'RSI12'),
               ('overbought_oversold', 'RSI14'), ('overbought_oversold', 'RSI24'),
               ('overbought_oversold', 'Stoch14_3'),
               ('overbought_oversold', 'WilliamsR14'),
               ('momentum', 'MACD12_26_9'), ('momentum', 'ROC20')),
        recipe='native_osc_cross_v1', unit='oscillator_midline_or_signal_cross_in_window',
        outcomes=('up', 'down', 'both', 'none'), cutoff_id=None,
        l3_map={'RSI6': {'osc_kind': 'RSI', 'osc_period': '6', 'cross_line': '50',
                         'osc_warmup': '7'},
                'RSI12': {'osc_kind': 'RSI', 'osc_period': '12', 'cross_line': '50',
                          'osc_warmup': '13'},
                'RSI14': {'osc_kind': 'RSI', 'osc_period': '14', 'cross_line': '50',
                          'osc_warmup': '15'},
                'RSI24': {'osc_kind': 'RSI', 'osc_period': '24', 'cross_line': '50',
                          'osc_warmup': '25'},
                'Stoch14_3': {'osc_kind': 'STOCH', 'osc_period': '14', 'osc_slow': '3',
                              'cross_line': '50', 'osc_warmup': '16'},
                'WilliamsR14': {'osc_kind': 'WILLR', 'osc_period': '14',
                                'cross_line': '-50', 'osc_warmup': '14'},
                'MACD12_26_9': {'osc_kind': 'MACD', 'osc_fast': '12', 'osc_slow': '26',
                                'osc_signal': '9', 'cross_line': 'signal',
                                'osc_warmup': '34'},
                'ROC20': {'osc_kind': 'ROC', 'osc_period': '20', 'cross_line': '0',
                          'osc_warmup': '21'}},
        outcome_spec={'up': ('boolean', '=', 'one'), 'down': ('boolean', '=', 'one'),
                      'both': ('boolean', '=', 'one'), 'none': ('boolean', '=', 'one')}),
    'cross_count': dict(
        binding='mixed',
        l1_l3=(('moving_averages', 'SMA20'), ('moving_averages', 'SMA50'),
               ('moving_averages', 'SMA200'), ('moving_averages', 'EMA21')),
        recipe='native_ma_cross_count_v1', unit='price_ma_cross_count_window_bucket_code',
        outcomes=('zero', 'low_band', 'mid_band', 'high_band'), cutoff_id=None,
        baked_cutoff_ids=('C087_cross_count__scalar2', 'C089_cross_count__scalar5'),
        baked_map={'C087_cross_count__scalar2': 'cross_low_edge',
                   'C089_cross_count__scalar5': 'cross_high_edge'},
        l3_map={'SMA20': {'ma_kind': 'SMA', 'ma_period': '20'},
                'SMA50': {'ma_kind': 'SMA', 'ma_period': '50'},
                'SMA200': {'ma_kind': 'SMA', 'ma_period': '200'},
                'EMA21': {'ma_kind': 'EMA', 'ma_period': '21'}},
        outcome_spec={'zero': ('integer_count', '=', 'code0'),
                      'low_band': ('integer_count', '=', 'code1'),
                      'mid_band': ('integer_count', '=', 'code2'),
                      'high_band': ('integer_count', '=', 'code3')}),
    'shock': dict(
        binding='mixed', l1_l3=(('volatility', 'ATR14'),),
        recipe='native_shock_v1',
        unit='biggest_window_range_over_baseline_median_range_bucket_and_timing',
        outcomes=('none', 'mid_early', 'mid_late', 'big_early', 'big_late'),
        cutoff_id=None,
        baked_cutoff_ids=('S_baseline_bars', 'C242_shock__scalar3',
                          'C243_shock__mult5'),
        baked_map={'S_baseline_bars': 'baseline_bars',
                   'C242_shock__scalar3': 'shock_low_mult',
                   'C243_shock__mult5': 'shock_high_mult'},
        outcome_spec={'none': ('boolean', '=', 'one'),
                      'mid_early': ('boolean', '=', 'one'),
                      'mid_late': ('boolean', '=', 'one'),
                      'big_early': ('boolean', '=', 'one'),
                      'big_late': ('boolean', '=', 'one')}),
    # ---- batch 20 (ruling part 6 #48/#49, approved 2026-11-01): LIST of
    # sub-specs. Sub-spec 1 is the batch 5-7 oscillator-zone-share family
    # (canonical per-oscillator zones). Sub-specs 2-4 extend time_in_zone to
    # trend/volume series: percentile-kind rows classify each window bar
    # against its own trailing history (documented 252-bar constant for
    # MACD/ROC; the S_baseline_bars dial for AD/OBV), band-kind MFI14 uses
    # the S_osc_zone dials. Same majority-share partition as sub-spec 1. ----
    'time_in_zone': [
        dict(
            binding='mixed',
            l1_l3=(('overbought_oversold', 'RSI6'), ('overbought_oversold', 'RSI12'),
                   ('overbought_oversold', 'RSI14'), ('overbought_oversold', 'RSI24'),
                   ('overbought_oversold', 'Stoch14_3'),
                   ('overbought_oversold', 'WilliamsR14')),
            recipe='native_osc_zone_share_v1', unit='window_zone_share_majority_bucket',
            outcomes=('mostly_high', 'mostly_low', 'mostly_mid', 'mixed'), cutoff_id=None,
            baked_cutoff_ids=('S_majority_share_pct',),
            baked_map={'S_majority_share_pct': 'majority_pct'},
            l3_map={'RSI6': {'osc_kind': 'RSI', 'osc_period': '6', 'cross_line': '50',
                             'osc_warmup': '7', 'zone_high': '70', 'zone_low': '30'},
                    'RSI12': {'osc_kind': 'RSI', 'osc_period': '12', 'cross_line': '50',
                              'osc_warmup': '13', 'zone_high': '70', 'zone_low': '30'},
                    'RSI14': {'osc_kind': 'RSI', 'osc_period': '14', 'cross_line': '50',
                              'osc_warmup': '15', 'zone_high': '70', 'zone_low': '30'},
                    'RSI24': {'osc_kind': 'RSI', 'osc_period': '24', 'cross_line': '50',
                              'osc_warmup': '25', 'zone_high': '70', 'zone_low': '30'},
                    'Stoch14_3': {'osc_kind': 'STOCH', 'osc_period': '14', 'osc_slow': '3',
                                  'cross_line': '50', 'osc_warmup': '16',
                                  'zone_high': '80', 'zone_low': '20'},
                    'WilliamsR14': {'osc_kind': 'WILLR', 'osc_period': '14',
                                    'cross_line': '-50', 'osc_warmup': '14',
                                    'zone_high': '-20', 'zone_low': '-80'}},
            outcome_spec={'mostly_high': ('boolean', '=', 'one'),
                          'mostly_low': ('boolean', '=', 'one'),
                          'mostly_mid': ('boolean', '=', 'one'),
                          'mixed': ('boolean', '=', 'one')}),
        dict(
            binding='mixed', recipe='native_time_in_zone_v1',
            unit='window_zone_share_majority_bucket_percentile_zones',
            outcomes=('mostly_high', 'mostly_low', 'mostly_mid', 'mixed'), cutoff_id=None,
            baked_cutoff_ids=('S_majority_share_pct',),
            baked_map={'S_majority_share_pct': 'majority_pct'},
            const_extra={'percentile_bars': '252'},
            l1_l3=(('momentum', 'MACD12_26_9'), ('momentum', 'ROC20')),
            l3_map={'MACD12_26_9': {'series_kind': 'MACD_HIST', 'osc_fast': '12',
                                    'osc_slow': '26', 'osc_signal': '9',
                                    'series_warmup': '33', 'zone_kind': 'percentile'},
                    'ROC20': {'series_kind': 'ROC', 'osc_period': '20',
                              'series_warmup': '20', 'zone_kind': 'percentile'}},
            outcome_spec={'mostly_high': ('boolean', '=', 'one'),
                          'mostly_low': ('boolean', '=', 'one'),
                          'mostly_mid': ('boolean', '=', 'one'),
                          'mixed': ('boolean', '=', 'one')}),
        dict(
            binding='mixed', recipe='native_time_in_zone_v1',
            unit='window_zone_share_majority_bucket_percentile_zones',
            outcomes=('mostly_high', 'mostly_low', 'mostly_mid', 'mixed'), cutoff_id=None,
            baked_cutoff_ids=('S_majority_share_pct', 'S_baseline_bars',
                              'S_osc_zone_high', 'S_osc_zone_low'),
            baked_map={'S_majority_share_pct': 'majority_pct',
                       'S_baseline_bars': 'percentile_bars',
                       'S_osc_zone_high': 'zone_high_ctx',
                       'S_osc_zone_low': 'zone_low_ctx'},
            l1_l3=(('volume', 'AD_line'), ('volume', 'OBV')),
            l3_map={'AD_line': {'series_kind': 'AD', 'series_warmup': '0',
                                'zone_kind': 'percentile'},
                    'OBV': {'series_kind': 'OBV', 'series_warmup': '0',
                            'zone_kind': 'percentile'}},
            outcome_spec={'mostly_high': ('boolean', '=', 'one'),
                          'mostly_low': ('boolean', '=', 'one'),
                          'mostly_mid': ('boolean', '=', 'one'),
                          'mixed': ('boolean', '=', 'one')}),
        dict(
            binding='mixed', recipe='native_time_in_zone_v1',
            unit='window_zone_share_majority_bucket_band_zones',
            outcomes=('mostly_high', 'mostly_low', 'mostly_mid', 'mixed'), cutoff_id=None,
            baked_cutoff_ids=('S_majority_share_pct', 'S_osc_zone_high',
                              'S_osc_zone_low', 'S_baseline_bars'),
            baked_map={'S_majority_share_pct': 'majority_pct',
                       'S_osc_zone_high': 'zone_high',
                       'S_osc_zone_low': 'zone_low',
                       'S_baseline_bars': 'baseline_bars_ctx'},
            l1_l3=(('volume', 'MFI14'),),
            l3_map={'MFI14': {'series_kind': 'MFI', 'osc_period': '14',
                              'series_warmup': '13', 'zone_kind': 'band'}},
            outcome_spec={'mostly_high': ('boolean', '=', 'one'),
                          'mostly_low': ('boolean', '=', 'one'),
                          'mostly_mid': ('boolean', '=', 'one'),
                          'mixed': ('boolean', '=', 'one')}),
    ],
    # ---- batch 20 (ruling part 6 #49, approved 2026-11-01): strict
    # endpoint-change price/indicator divergence. bull = price down while
    # indicator up; bear = price up while indicator down; none = same sign;
    # either endpoint change exactly 0 -> NE. MACD reads the MACD LINE
    # (documented; the _B19 map carries the histogram for speed templates);
    # up_down_volume reads net up-minus-down volume over the window. ----
    'price_divergence': [
        dict(
            binding='mixed', recipe='native_price_divergence_v1',
            unit='endpoint_change_price_vs_indicator_divergence',
            outcomes=('bull', 'bear', 'none'), cutoff_id=None,
            l1_l3=(('momentum', 'MACD12_26_9'), ('momentum', 'ROC20'),
                   ('overbought_oversold', 'RSI6'), ('overbought_oversold', 'RSI12'),
                   ('overbought_oversold', 'RSI14'), ('overbought_oversold', 'RSI24'),
                   ('overbought_oversold', 'Stoch14_3'),
                   ('overbought_oversold', 'WilliamsR14'),
                   ('volume', 'up_down_volume')),
            l3_map={'MACD12_26_9': {'series_kind': 'MACD_LINE', 'osc_fast': '12',
                                    'osc_slow': '26', 'osc_signal': '9',
                                    'series_warmup': '33'},
                    'ROC20': {'series_kind': 'ROC', 'osc_period': '20',
                              'series_warmup': '20'},
                    'RSI6': {'series_kind': 'RSI', 'osc_period': '6', 'series_warmup': '6'},
                    'RSI12': {'series_kind': 'RSI', 'osc_period': '12', 'series_warmup': '12'},
                    'RSI14': {'series_kind': 'RSI', 'osc_period': '14', 'series_warmup': '14'},
                    'RSI24': {'series_kind': 'RSI', 'osc_period': '24', 'series_warmup': '24'},
                    'Stoch14_3': {'series_kind': 'STOCH', 'osc_period': '14',
                                  'osc_slow': '3', 'series_warmup': '16'},
                    'WilliamsR14': {'series_kind': 'WILLR', 'osc_period': '14',
                                    'series_warmup': '13'},
                    'up_down_volume': {'series_kind': 'UPDOWN_NET', 'series_warmup': '0'}},
            outcome_spec={'bull': ('boolean', '=', 'one'),
                          'bear': ('boolean', '=', 'one'),
                          'none': ('boolean', '=', 'one')}),
        dict(
            binding='mixed', recipe='native_price_divergence_v1',
            unit='endpoint_change_price_vs_indicator_divergence',
            outcomes=('bull', 'bear', 'none'), cutoff_id=None,
            baked_cutoff_ids=('S_baseline_bars', 'S_osc_zone_high', 'S_osc_zone_low'),
            baked_map={'S_baseline_bars': 'baseline_bars_ctx',
                       'S_osc_zone_high': 'zone_high_ctx',
                       'S_osc_zone_low': 'zone_low_ctx'},
            l1_l3=(('volume', 'AD_line'), ('volume', 'MFI14'), ('volume', 'OBV')),
            l3_map={'AD_line': {'series_kind': 'AD', 'series_warmup': '0'},
                    'MFI14': {'series_kind': 'MFI', 'osc_period': '14',
                              'series_warmup': '13'},
                    'OBV': {'series_kind': 'OBV', 'series_warmup': '0'}},
            outcome_spec={'bull': ('boolean', '=', 'one'),
                          'bear': ('boolean', '=', 'one'),
                          'none': ('boolean', '=', 'one')}),
    ],
    'full_stack_streak': dict(
        binding='mixed',
        l1_l3=(('moving_averages', 'MA_group(10/20/50/200)'),),
        recipe='native_full_stack_streak_v1',
        unit='longest_run_of_full_ma_order_window_bars_bucket',
        outcomes=('bull_zero', 'bull_low', 'bull_mid', 'bull_high',
                  'bear_zero', 'bear_low', 'bear_mid', 'bear_high'),
        cutoff_id=None,
        baked_cutoff_ids=('C101_full_stack_streak__scalar4',
                          'C102_full_stack_streak__scalar5',
                          'C103_full_stack_streak__scalar19',
                          'C104_full_stack_streak__scalar20'),
        baked_map={'C101_full_stack_streak__scalar4': 'streak_low_edge',
                   'C102_full_stack_streak__scalar5': 'streak_mid_lo',
                   'C103_full_stack_streak__scalar19': 'streak_mid_hi',
                   'C104_full_stack_streak__scalar20': 'streak_high_edge'},
        outcome_spec={o: ('boolean', '=', 'one')
                      for o in ('bull_zero', 'bull_low', 'bull_mid', 'bull_high',
                                'bear_zero', 'bear_low', 'bear_mid', 'bear_high')}),
    'ma30_side_streak': dict(
        binding='mixed',
        l1_l3=(('moving_averages', 'MA_group(10/20/50/200)'),),
        recipe='native_ma30_side_streak_v1',
        unit='current_sma30_side_run_bucket_vs_own_history_record',
        outcomes=tuple(s + '_' + b + r for s in ('above', 'below')
                       for b in ('short', 'mid', 'long')
                       for r in ('_record', '_not')),
        cutoff_id=None,
        baked_cutoff_ids=('C107_ma30_side_streak__scalar10',
                          'C108_ma30_side_streak__scalar30',
                          'S_long_history_bars'),
        baked_map={'C107_ma30_side_streak__scalar10': 'streak_short_edge',
                   'C108_ma30_side_streak__scalar30': 'streak_long_edge',
                   'S_long_history_bars': 'long_history_bars'},
        outcome_spec={o: ('boolean', '=', 'one')
                      for o in tuple(s + '_' + b + r for s in ('above', 'below')
                                     for b in ('short', 'mid', 'long')
                                     for r in ('_record', '_not'))}),
    'flip': dict(
        binding='mixed', l1_l3=(('volume', 'up_down_volume'),),
        recipe='native_volume_dominance_flip_v1',
        unit='up_down_volume_dominance_flip_in_window',
        outcomes=('to_up', 'to_down', 'none'), cutoff_id=None,
        outcome_spec={'to_up': ('boolean', '=', 'one'),
                      'to_down': ('boolean', '=', 'one'),
                      'none': ('boolean', '=', 'one')}),
    # ---- batch 9: oscillator swing speed + two-segment compare. The
    # segment_compare family holds a LIST of sub-specs: one L4 analysis name
    # with three different (L1,L3) recipes; bind picks the sub-spec whose
    # l1_l3 matches the tree row. ----
    'osc_swing_speed': dict(
        binding='mixed',
        l1_l3=(('overbought_oversold', 'RSI6'),),
        recipe='native_osc_swing_speed_v1',
        unit='latest_complete_rsi6_cross_zone_swing_length_bucket',
        outcomes=('bull_short', 'bull_mid', 'bull_long', 'bull_none',
                  'bear_short', 'bear_mid', 'bear_long', 'bear_none'),
        cutoff_id=None,
        baked_cutoff_ids=('S_osc_zone_high', 'S_osc_zone_low',
                          'C228_osc_swing_speed__scalar5',
                          'C229_osc_swing_speed__scalar6',
                          'C230_osc_swing_speed__scalar15'),
        baked_map={'S_osc_zone_high': 'zone_high',
                   'S_osc_zone_low': 'zone_low',
                   'C228_osc_swing_speed__scalar5': 'swing_low_edge',
                   'C229_osc_swing_speed__scalar6': 'swing_mid_lo',
                   'C230_osc_swing_speed__scalar15': 'swing_mid_hi'},
        l3_map={'RSI6': {'osc_kind': 'RSI', 'osc_period': '6', 'cross_line': '50',
                         'osc_warmup': '7'}},
        outcome_spec={o: ('boolean', '=', 'one')
                      for o in ('bull_short', 'bull_mid', 'bull_long', 'bull_none',
                                'bear_short', 'bear_mid', 'bear_long', 'bear_none')}),
    'segment_compare': [
        dict(
            binding='band', mirror=True,
            l1_l3=(('volume', 'RVOL20'),),
            recipe='native_segment_volume_compare_v1',
            unit='mean_rally_volume_over_mean_decline_volume',
            outcomes=('rally_heavier', 'decline_heavier', 'similar'),
            cutoff_id='S_ratio_band_1p25',
            transform_by_outcome={'rally_heavier': 'identity',
                                  'decline_heavier': 'identity',
                                  'similar': 'mirror_min'},
            comparator_by_outcome={'rally_heavier': '>', 'decline_heavier': '<',
                                   'similar': '>='}),
        dict(
            binding='band', mirror=True,
            l1_l3=(('return_path', 'daily_returns'),),
            recipe='native_segment_return_compare_v1',
            unit='rally_magnitude_over_decline_magnitude',
            outcomes=('rally_steeper', 'decline_steeper', 'similar'),
            cutoff_id='S_ratio_band_1p5',
            transform_by_outcome={'rally_steeper': 'identity',
                                  'decline_steeper': 'identity',
                                  'similar': 'mirror_min'},
            comparator_by_outcome={'rally_steeper': '>', 'decline_steeper': '<',
                                   'similar': '>='}),
        dict(
            binding='band', mirror=False,
            l1_l3=(('volatility', 'ATR14'),),
            recipe='native_segment_atr_compare_v1',
            unit='signed_pct_expansion_of_mean_atr14_rally_over_decline',
            outcomes=('expanded', 'contracted', 'similar'),
            cutoff_id='C244_segment_compare__pct20',
            transform_by_outcome={'expanded': 'identity', 'contracted': 'identity',
                                  'similar': 'abs'},
            comparator_by_outcome={'expanded': '>', 'contracted': '<',
                                   'similar': '<='}),
    ],
    # ---- batch 10: absorption day + capitulation/blow-off bar (both use the
    # registered 50-bar-median RVOL rule; S_vol_spike_mult is the multiple).
    # Two thresholds (wick >= 2x body and >= 0.5*ATR14 for long_reversal_wick,
    # window-max for record_vol, flat-lookback -> none) are DOCUMENTED
    # INTERPRETATIONS of the dial text, flagged for James in PR #177. ----
    'absorption_day': dict(
        binding='mixed', l1_l3=(('volume', 'RVOL20'),),
        recipe='native_absorption_day_v1',
        unit='latest_rvol_spike_tiny_move_day_direction_and_age',
        outcomes=tuple(d + '_' + a for d in ('after_decline', 'after_rise')
                       for a in ('ageR', 'ageM', 'ageO')) + ('none',),
        cutoff_id=None,
        baked_cutoff_ids=('S_vol_spike_mult', 'C039_absorption_day__atr0p5',
                          'C041_absorption_day__scalar6',
                          'S_age_recent_bars', 'S_age_old_bars'),
        baked_map={'S_vol_spike_mult': 'spike_mult',
                   'C039_absorption_day__atr0p5': 'atr_frac',
                   'C041_absorption_day__scalar6': 'dir_lookback',
                   'S_age_recent_bars': 'age_recent',
                   'S_age_old_bars': 'age_old'},
        outcome_spec={o: ('boolean', '=', 'one')
                      for o in tuple(d + '_' + a
                                     for d in ('after_decline', 'after_rise')
                                     for a in ('ageR', 'ageM', 'ageO')) + ('none',)}),
    'capitulation_bar': dict(
        binding='mixed', l1_l3=(('extremes', 'drawdown'),),
        recipe='native_capitulation_bar_v1',
        unit='latest_capitulation_or_blowoff_bar_age_size_record_shape',
        outcomes=tuple(d + '_age' + b + '_' + s + '_' + r + '_' + sh
                       for d in ('capitulation', 'blowoff')
                       for b in ('R', 'M', 'O')
                       for s in ('sizeS', 'sizeL')
                       for r in ('recY', 'recN')
                       for sh in ('end', 'mid', 'wk')) + ('none',),
        cutoff_id=None,
        baked_cutoff_ids=('S_vol_spike_mult', 'S_shock_atr',
                          'C156_capitulation_bar__pct20',
                          'C160_capitulation_bar__atr5',
                          'S_age_recent_bars', 'S_age_old_bars'),
        baked_map={'S_vol_spike_mult': 'spike_mult',
                   'S_shock_atr': 'shock_atr',
                   'C156_capitulation_bar__pct20': 'close_pct',
                   'C160_capitulation_bar__atr5': 'big_atr',
                   'S_age_recent_bars': 'age_recent',
                   'S_age_old_bars': 'age_old'},
        outcome_spec={o: ('boolean', '=', 'one')
                      for o in tuple(d + '_age' + b + '_' + s + '_' + r + '_' + sh
                                     for d in ('capitulation', 'blowoff')
                                     for b in ('R', 'M', 'O')
                                     for s in ('sizeS', 'sizeL')
                                     for r in ('recY', 'recN')
                                     for sh in ('end', 'mid', 'wk')) + ('none',)}),
    'hl_base_breakout': dict(
        binding='mixed', l1_l3=(('extremes', 'new_highs_lows'),),
        recipe='native_hl_base_breakout_v1',
        unit='higher_low_base_breakout_direction_age_rsi_extreme',
        outcomes=tuple(d + '_' + b + '_' + r for d in ('up', 'down')
                       for b in ('lt5', 'b5_20', 'gt20')
                       for r in ('extreme', 'not')) + ('none',),
        cutoff_id=None,
        baked_cutoff_ids=('S_pivot_k_min', 'S_pivot_k_divisor',
                          'S_age_recent_bars', 'S_age_old_bars',
                          'S_rsi_extreme_high', 'S_rsi_extreme_low'),
        baked_map={'S_pivot_k_min': 'pivot_k_min',
                   'S_pivot_k_divisor': 'pivot_k_divisor',
                   'S_age_recent_bars': 'age_recent',
                   'S_age_old_bars': 'age_old',
                   'S_rsi_extreme_high': 'rsi_high',
                   'S_rsi_extreme_low': 'rsi_low'},
        outcome_spec={o: ('boolean', '=', 'one')
                      for o in tuple(d + '_' + b + '_' + r
                                     for d in ('up', 'down')
                                     for b in ('lt5', 'b5_20', 'gt20')
                                     for r in ('extreme', 'not')) + ('none',)}),
    'high_then_low': dict(
        binding='mixed', l1_l3=(('extremes', 'new_highs_lows'),),
        recipe='native_high_then_low_v1',
        unit='window_high_low_first_occurrence_order',
        outcomes=('high_first', 'low_first'),
        cutoff_id=None, baked_cutoff_ids=(), baked_map={},
        outcome_spec={'high_first': ('boolean', '=', 'one'),
                      'low_first': ('boolean', '=', 'one')}),
    'intraday_change': dict(
        binding='band', mirror=False, l1_l3=(('candles', 'OHLC'),),
        recipe='native_intraday_change_mean_v1',
        unit='mean_intraday_body_fraction_pct',
        outcomes=('up', 'down', 'flat'), cutoff_id='C001_intraday_change__pct1',
        transform_by_outcome={'up': 'identity', 'down': 'identity', 'flat': 'abs'},
        comparator_by_outcome={'up': '>', 'down': '<', 'flat': '<='}),
    'interday_change': dict(
        binding='band', mirror=False, l1_l3=(('candles', 'OHLC'),),
        recipe='native_interday_change_total_v1',
        unit='window_close_to_close_change_pct',
        outcomes=('up', 'down', 'flat'), cutoff_id='C002_interday_change__pct5',
        transform_by_outcome={'up': 'identity', 'down': 'identity', 'flat': 'abs'},
        comparator_by_outcome={'up': '>', 'down': '<', 'flat': '<='}),
    'run_structure': dict(
        binding='mixed', l1_l3=(('candles', 'OHLC'),),
        recipe='native_run_structure_v1',
        unit='longest_same_colour_body_run_comparison',
        outcomes=('green_longer', 'red_longer', 'equal'),
        cutoff_id=None, baked_cutoff_ids=(), baked_map={},
        outcome_spec={'green_longer': ('boolean', '=', 'one'),
                      'red_longer': ('boolean', '=', 'one'),
                      'equal': ('boolean', '=', 'one')}),
    # ---- batch 14: big_picture weekly families + oscillator extreme
    # position. weekly_* measure the k-day candle stream (5x = the spec's
    # "weekly"); extreme_position reuses the documented Wilder-RSI series. ----
    'weekly_trend': dict(
        binding='mixed', l1_l3=(('extremes', 'big_picture'),),
        recipe='native_weekly_trend_v1',
        unit='window_kday_close_slope_pct_bucket',
        outcomes=('rising', 'falling', 'flat'),
        cutoff_id=None, baked_cutoff_ids=(), baked_map={},
        outcome_spec={'rising': ('boolean', '=', 'one'),
                      'falling': ('boolean', '=', 'one'),
                      'flat': ('boolean', '=', 'one')}),
    'weekly_stack': dict(
        binding='mixed', l1_l3=(('extremes', 'big_picture'),),
        recipe='native_weekly_stack_v1',
        unit='kday_close_vs_two_baked_sma_stack_order',
        outcomes=('bull', 'bear', 'mixed'),
        cutoff_id=None,
        baked_cutoff_ids=('C174_weekly_stack__scalar10',
                          'C175_weekly_stack__scalar40'),
        baked_map={'C174_weekly_stack__scalar10': 'ma_fast',
                   'C175_weekly_stack__scalar40': 'ma_slow'},
        outcome_spec={'bull': ('boolean', '=', 'one'),
                      'bear': ('boolean', '=', 'one'),
                      'mixed': ('boolean', '=', 'one')}),
    'extreme_position': dict(
        binding='mixed',
        l1_l3=(('overbought_oversold', 'RSI6'), ('overbought_oversold', 'RSI12'),
               ('overbought_oversold', 'RSI14'), ('overbought_oversold', 'RSI24')),
        recipe='native_extreme_position_v1',
        unit='window_oscillator_max_min_half_position',
        outcomes=('max_early_min_late', 'min_early_max_late',
                  'both_early', 'both_late'),
        cutoff_id=None, baked_cutoff_ids=(), baked_map={},
        l3_map={'RSI6': {'osc_kind': 'RSI', 'osc_period': '6', 'cross_line': '50',
                         'osc_warmup': '7'},
                'RSI12': {'osc_kind': 'RSI', 'osc_period': '12', 'cross_line': '50',
                          'osc_warmup': '13'},
                'RSI14': {'osc_kind': 'RSI', 'osc_period': '14', 'cross_line': '50',
                          'osc_warmup': '15'},
                'RSI24': {'osc_kind': 'RSI', 'osc_period': '24', 'cross_line': '50',
                          'osc_warmup': '25'}},
        outcome_spec={o: ('boolean', '=', 'one')
                      for o in ('max_early_min_late', 'min_early_max_late',
                                'both_early', 'both_late')}),
    # ---- batch 15: RSI zone exit + per-bar series slope. Both consume the
    # registered native indicator state (TA-Lib parity, full supplied prefix)
    # exactly like the batch-9..14 oscillator recipes. ----
    'exit_os': dict(
        binding='mixed',
        l1_l3=(('overbought_oversold', 'RSI6'), ('overbought_oversold', 'RSI12'),
               ('overbought_oversold', 'RSI14'), ('overbought_oversold', 'RSI24')),
        recipe='native_exit_os_v1',
        unit='window_rsi_zone_exit_event',
        outcomes=('exit_os', 'exit_ob', 'none'),
        cutoff_id=None, baked_cutoff_ids=(), baked_map={},
        l3_map={'RSI6': {'osc_kind': 'RSI', 'osc_period': '6', 'cross_line': '50',
                         'zone_high': '70', 'zone_low': '30', 'osc_warmup': '7'},
                'RSI12': {'osc_kind': 'RSI', 'osc_period': '12', 'cross_line': '50',
                          'zone_high': '70', 'zone_low': '30', 'osc_warmup': '13'},
                'RSI14': {'osc_kind': 'RSI', 'osc_period': '14', 'cross_line': '50',
                          'zone_high': '70', 'zone_low': '30', 'osc_warmup': '15'},
                'RSI24': {'osc_kind': 'RSI', 'osc_period': '24', 'cross_line': '50',
                          'zone_high': '70', 'zone_low': '30', 'osc_warmup': '25'}},
        outcome_spec={'exit_os': ('boolean', '=', 'one'),
                      'exit_ob': ('boolean', '=', 'one'),
                      'none': ('boolean', '=', 'one')}),
    'trend': dict(
        binding='mixed',
        l1_l3=(('volatility', 'ATR14'), ('volume', 'RVOL20'),
               ('volume', 'dollar_volume')),
        recipe='native_series_trend_v1',
        unit='window_series_slope_pct_bucket',
        outcomes=('expanding', 'contracting', 'flat'),
        cutoff_id=None, baked_cutoff_ids=(), baked_map={},
        l3_map={'ATR14': {'trend_kind': 'ATR14'},
                'RVOL20': {'trend_kind': 'RVOL20'},
                'dollar_volume': {'trend_kind': 'DOLLAR'}},
        outcome_spec={'expanding': ('boolean', '=', 'one'),
                      'contracting': ('boolean', '=', 'one'),
                      'flat': ('boolean', '=', 'one')}),
    # ---- batch 16: OLS path direction + MA-distance route. path_dir is a
    # band binding on the S_trend_t_stat dial (t > +v / t < -v / |t| <= v:
    # an exact partition, so no undocumented constant). distance_route uses
    # one documented 0.5-ATR constant (same standing as the trend 5% and
    # weekly 1% constants); VWAP_anchored has no registered anchor
    # definition and stays honestly unbound pending a ruling. ----
    'path_dir': [dict(
        binding='band', mirror=False,
        l1_l3=(('momentum', 'MACD12_26_9'), ('momentum', 'ROC20'),
               ('overbought_oversold', 'RSI6'), ('overbought_oversold', 'RSI12'),
               ('overbought_oversold', 'RSI14'), ('overbought_oversold', 'RSI24'),
               ('overbought_oversold', 'Stoch14_3'),
               ('overbought_oversold', 'WilliamsR14')),
        recipe='native_path_dir_v1',
        unit='window_path_series_ols_slope_t_statistic',
        outcomes=('rising', 'falling', 'flat'), cutoff_id='S_trend_t_stat',
        l3_map={'MACD12_26_9': {'path_kind': 'MACD_HIST', 'osc_fast': '12',
                                'osc_slow': '26', 'osc_signal': '9'},
                'ROC20': {'path_kind': 'ROC', 'osc_period': '20'},
                'RSI6': {'path_kind': 'RSI', 'osc_period': '6'},
                'RSI12': {'path_kind': 'RSI', 'osc_period': '12'},
                'RSI14': {'path_kind': 'RSI', 'osc_period': '14'},
                'RSI24': {'path_kind': 'RSI', 'osc_period': '24'},
                'Stoch14_3': {'path_kind': 'STOCH', 'osc_period': '14',
                              'osc_slow': '3'},
                'WilliamsR14': {'path_kind': 'WILLR', 'osc_period': '14'}},
        transform_by_outcome={'rising': 'identity', 'falling': 'identity',
                              'flat': 'abs'},
        comparator_by_outcome={'rising': '>', 'falling': '<', 'flat': '<='}),
        dict(
        binding='band', mirror=False,
        l1_l3=(('volume', 'AD_line'), ('volume', 'MFI14'), ('volume', 'OBV')),
        recipe='native_path_dir_v1',
        unit='window_path_series_ols_slope_t_statistic',
        outcomes=('rising', 'falling', 'flat'), cutoff_id='S_trend_t_stat',
        # The volume-kind questions also register S_baseline_bars /
        # S_osc_zone_high / S_osc_zone_low on the grid; the OLS t-stat path
        # definition consumes none of them (an exact partition needs no
        # zones or baseline), so they are declared-but-unmapped rather than
        # invented a role. Flagged for James in PR #177.
        baked_cutoff_ids=('S_baseline_bars', 'S_osc_zone_high',
                          'S_osc_zone_low'),
        baked_map={},
        l3_map={'AD_line': {'path_kind': 'AD'},
                'MFI14': {'path_kind': 'MFI', 'osc_period': '14'},
                'OBV': {'path_kind': 'OBV'}},
        transform_by_outcome={'rising': 'identity', 'falling': 'identity',
                              'flat': 'abs'},
        comparator_by_outcome={'rising': '>', 'falling': '<', 'flat': '<='})],
    'distance_route': dict(
        binding='mixed',
        l1_l3=(('moving_averages', 'SMA20'), ('moving_averages', 'SMA50'),
               ('moving_averages', 'SMA200'), ('moving_averages', 'EMA21')),
        recipe='native_distance_route_v1',
        unit='window_price_ma_distance_atr_change_bucket',
        outcomes=('stretching', 'reverting', 'stable'),
        cutoff_id=None, baked_cutoff_ids=(), baked_map={},
        l3_map={'SMA20': {'ma_kind': 'SMA', 'ma_period': '20'},
                'SMA50': {'ma_kind': 'SMA', 'ma_period': '50'},
                'SMA200': {'ma_kind': 'SMA', 'ma_period': '200'},
                'EMA21': {'ma_kind': 'EMA', 'ma_period': '21'}},
        outcome_spec={'stretching': ('boolean', '=', 'one'),
                      'reverting': ('boolean', '=', 'one'),
                      'stable': ('boolean', '=', 'one')}),
    # ---- batch 17: MA side-share. One documented 0.6/0.4 partition constant
    # (same standing as the trend 5% / distance 0.5-ATR constants); strict
    # C > MA rule (equality is NOT above). VWAP_anchored stays honestly
    # unbound (no registered anchor definition). ----
    'above_share': dict(
        binding='mixed',
        l1_l3=(('moving_averages', 'SMA20'), ('moving_averages', 'SMA50'),
               ('moving_averages', 'SMA200'), ('moving_averages', 'EMA21')),
        recipe='native_above_share_v1',
        unit='window_close_above_ma_share_bucket',
        outcomes=('mostly_above', 'mostly_below', 'mixed'),
        cutoff_id=None, baked_cutoff_ids=(), baked_map={},
        l3_map={'SMA20': {'ma_kind': 'SMA', 'ma_period': '20'},
                'SMA50': {'ma_kind': 'SMA', 'ma_period': '50'},
                'SMA200': {'ma_kind': 'SMA', 'ma_period': '200'},
                'EMA21': {'ma_kind': 'EMA', 'ma_period': '21'}},
        outcome_spec={'mostly_above': ('boolean', '=', 'one'),
                      'mostly_below': ('boolean', '=', 'one'),
                      'mixed': ('boolean', '=', 'one')}),
    # ---- batch 18: return-path statistics + MA golden/death cross.
    # efficiency is dial-exact (C302/C303 chop edges); skew (0.5) and
    # autocorr (0.2) carry documented constants with no dial registered,
    # same standing as the trend 5% constant; stack_flip uses the
    # documented golden/death convention pair SMA50/SMA200 with the
    # latest-cross rule (exit_os precedent). None of these families was in
    # the parts 1-4 ruling queue. ----
    'efficiency': dict(
        binding='mixed', l1_l3=(('return_path', 'daily_returns'),),
        recipe='native_efficiency_v1',
        unit='window_chop_ratio_bucket',
        outcomes=('smooth', 'mid', 'choppy'),
        cutoff_id=None,
        baked_cutoff_ids=('C302_efficiency__scalar2',
                          'C303_efficiency__scalar5'),
        baked_map={'C302_efficiency__scalar2': 'chop_smooth_edge',
                   'C303_efficiency__scalar5': 'chop_choppy_edge'},
        outcome_spec={'smooth': ('boolean', '=', 'one'),
                      'mid': ('boolean', '=', 'one'),
                      'choppy': ('boolean', '=', 'one')}),
    'skew': dict(
        binding='mixed', l1_l3=(('return_path', 'daily_returns'),),
        recipe='native_skew_v1',
        unit='window_return_skewness_bucket',
        outcomes=('pos', 'neg', 'neutral'),
        cutoff_id=None, baked_cutoff_ids=(), baked_map={},
        outcome_spec={'pos': ('boolean', '=', 'one'),
                      'neg': ('boolean', '=', 'one'),
                      'neutral': ('boolean', '=', 'one')}),
    'autocorr': dict(
        binding='mixed', l1_l3=(('return_path', 'daily_returns'),),
        recipe='native_autocorr_v1',
        unit='window_return_lag1_autocorr_bucket',
        outcomes=('trending', 'mean_reverting', 'none'),
        cutoff_id=None, baked_cutoff_ids=(), baked_map={},
        outcome_spec={'trending': ('boolean', '=', 'one'),
                      'mean_reverting': ('boolean', '=', 'one'),
                      'none': ('boolean', '=', 'one')}),
    'stack_flip': dict(
        binding='mixed',
        l1_l3=(('moving_averages', 'MA_group(10/20/50/200)'),),
        recipe='native_stack_flip_v1',
        unit='window_sma50_sma200_cross_latest',
        outcomes=('golden', 'death', 'none'),
        cutoff_id=None, baked_cutoff_ids=(), baked_map={},
        l3_map={'MA_group(10/20/50/200)': {'ma_fast': '50',
                                           'ma_slow': '200'}},
        outcome_spec={'golden': ('boolean', '=', 'one'),
                      'death': ('boolean', '=', 'one'),
                      'none': ('boolean', '=', 'one')}),
}

def _iter_specs():
    """Flatten FACETS values: a facet holds one spec dict, or a LIST of
    sub-specs when one L4 analysis name maps to several (L1,L3) recipes
    (segment_compare: volume/returns/ATR)."""
    for facet, entry in FACETS.items():
        specs = entry if isinstance(entry, list) else (entry,)
        for spec in specs:
            yield facet, spec


for _facet, _spec in _iter_specs():
    _spec.setdefault('l1_l3', (('candles', 'OHLC'),))
    _spec.setdefault('baked_cutoff_ids', ())
    _spec.setdefault('baked_map', {})

# Categorical facets whose outcomes form an EXACT partition of evaluable
# windows: every evaluable window answers exactly one outcome YES (zero-YES
# can only occur when every outcome is NOT_EVALUABLE). Checked by property
# test tests/test_binary_master_partition.py on seeded random-regime tapes.
# Facets are excluded here when their outcomes are independent booleans
# (ma30_side_streak), per-direction independent measurements
# (full_stack_streak, osc_swing_speed), or priority/overlay schemes that can
# legitimately fire more than once (inside_outside, dry_up_at_low,
# hl_base_breakout), or when bucket contiguity depends on the OAT dial
# pairing being verified elsewhere (rsi_floor/rsi_ceiling codeN buckets).
EXACT_PARTITION_FACETS = {
    # batch 1: mirror-band balance facets
    'red_green_balance', 'last_green_vs_red', 'down_vs_up_moves', 'wick_body',
    # batch 2: fate partitions
    'gap_up', 'gap_down', 'run_biggest_move',
    # batch 3/4: band mirrors and fate partitions
    'dominance', 'vs_own_past', 'spike', 'maxvol_wick',
    'pullback_vs_run_volume',   # one side evaluable -> its band answers once
    'flip',
    # batch 5-7: mutually exclusive event partitions
    'fresh_cross', 'slope', 'cross_event', 'cross_count', 'shock', 'time_in_zone',
    # batch 9-11: mirror bands and crossed partitions
    'segment_compare', 'absorption_day', 'capitulation_bar',
    # batch 12-13: order and run partitions
    'high_then_low', 'intraday_change', 'interday_change', 'run_structure',
    # batch 14-18
    'weekly_trend', 'weekly_stack', 'extreme_position', 'exit_os', 'trend',
    'path_dir', 'distance_route', 'above_share',
    'efficiency', 'skew', 'autocorr', 'stack_flip',
    # batch 27 (ruling part 4 #35-#42): latest-decides fate partitions and
    # exact bucket partitions
    'run_unusual', 'gap_given_back', 'cross_round', 'touch_order',
    'days_since_partial_flip', 'rejection', 'current_level_touches',
    'wick_evolution',
    # batch 19 (ruling parts 6-8): cross-L3 speed partition
    'speed',
    # batch 20 (ruling part 6 #48/#49): zone-share and divergence partitions
    'price_divergence',
    # batch 21 (ruling part 1): 3ATR leg partitions, flag, cup_handle
    'last_phase', 'phase_count', 'phase_seq3', 'len_vs_prev', 'size_vs_prev',
    'speed_vs_prev', 'vol_vs_prev', 'pump_fade_cycles', 'flag', 'cup_handle',
    # batch 22 (ruling part 2 #4-#8): extremes, gaps, magnet, follow-through
    'touch_52w', 'new_extreme', 'gap_side', 'gap_age', 'partial_fill',
    'magnet', 'follow_through',
    # batch 23 (ruling part 3 #9-#15): Bollinger/Donchian/ATR partitions
    'reentry', 'band_walk', 'pctb_path', 'time_upper',
    'fail_shape', 'range_max_position', 'vol_direction_link',
    # batch 24 (ruling part 3 #16-#26): ADX/DI and Ichimoku partitions
    'adx_slope', 'di_cross', 'peak_turn', 'time_trending',
    'trend_strength_route', 'tk_cross', 'cloud_twist', 'cloud_route',
    'time_above', 'kijun_tests', 'chikou_route',
    # batch 25 (ruling part 4 #27-#31): Donchian remainder, tails, counts
    'time_top', 'midline_cross', 'failed_break', 'tail_event', 'count',
    # batch 26 (ruling part 4 #32-#34): patterns, location route, size
    'pattern_1d_mix', 'pattern_2d_mix', 'pattern_3d_seen',
    'close_location_route', 'size_vs_chart',
    # batch 27 (ruling part 4 #35-#38): runs, give-back, crosses, touches
    'run_unusual', 'gap_given_back', 'cross_round', 'touch_order',
}

NOT_EVALUABLE = ('Fewer completed native sessions than lookback*candle_days (+1 prior candle where a '
                 'candle pair is required), an uninitialized required native indicator value, a missing/late '
                 'native bar, a non-positive or non-finite price, a zero total body on both sides '
                 '(colour-balance facets), a missing green or red bar (last_green_vs_red, down_vs_up_moves), '
                 'an all-zero-range window (wick_body), no monochromatic body run (run_biggest_move), '
                 'or a 0/0 ratio (zero body AND zero ATR14) -> NOT_EVALUABLE (excluded, never NO). '
                 'Volume facets add: a missing/negative/non-finite native volume or dollar field, '
                 'all-zero window volume on both sides (dominance), a zero 50-bar median volume '
                 '(dry_up_at_low), or a zero baseline mean with zero window mean (vs_own_past). '
                 'Swing/segment facets add: a non-contiguous OAT scalar pairing '
                 '(swing_mid_lo != swing_low_edge+1), no complete cross-zone swing in the window '
                 '(both *_none outcomes answer NO; the question is still evaluable), an inverted literal '
                 'ratio interval (registered hi < 1 so 1/hi > hi; retained, never reordered), or a zero '
                 'decline-leg mean with zero rally-leg mean (all three segment recipes).')
KNOWABLE = ('Uses only native candles with available_from <= setup date D and end < D '
            '(last completed candle = D-1); D open is execution only. Bars are strict '
            + BAR_DEFINITION + ' slot groups; no day-D candle.')
VIEWPORT = ('Purple recolour of the D-1 native candle if YES; ratio/scalar value printed on the '
            'item pane header; no circles.')


def _ratio_thresholds(spec, v):
    """Exact decimal band thresholds; mirror bands take the lower side as 1/v."""
    if not spec['mirror']:
        high = canonical_number(v)
        return high, '-' + high
    high = canonical_number(v)
    low = canonical_number(str(Decimal(1) / Decimal(v)))
    return high, low


def _closed_band_binding(extra, transform, operator, threshold, high, low):
    """Version the literal-interval contract; never change a registered dial."""
    extra = dict(extra, ratio_band_contract='LITERAL_CLOSED_INTERVAL_V2',
                 ratio_band_lower=low, ratio_band_upper=high)
    if transform == 'mirror_min':
        return extra, 'closed_band_margin', '>=', '0', (
            ';min(ratio-' + low + ',' + high + '-ratio)')
    return extra, transform, operator, threshold, ''


def _definition(spec, timeframe, lookback, outcome, transform, operator, threshold,
                feature_kind, source_variant_id, source_question_id, expression_suffix='',
                feature_extra=None):
    scalar = dict(recipe=spec['recipe'], candle_days=timeframe, lookback=lookback,
                  transform=transform, bar_definition=BAR_DEFINITION,
                  price_basis=PRICE_BASIS, numeric_contract=CONTRACT)
    scalar.update(feature_extra or {})
    # The outcome is part of the question's meaning: several outcomes can share
    # one measurement (same feature, comparator and threshold) yet ask different
    # questions (e.g. fresh_cross up/down/both/none all boolean ==1 on the same
    # cross-event dict). Without it in the semantic identity, the build's
    # question_id dedupe silently kept only the first outcome of such facets.
    semantic = dict(feature=scalar, comparator=operator, comparison_threshold=threshold,
                    outcome=outcome)
    expression = (spec['recipe'] + '(' + str(timeframe) + 'd,N=' + str(lookback) + ')'
                  + expression_suffix)
    # A recipe can return several scalar components. The cache identity must
    # distinguish their expressions and types even when their raw recipe is
    # shared (e.g. inside-run count versus the three boolean sequence outcomes).
    feature_identity=dict(feature=scalar,expression=expression,kind=feature_kind,unit=spec['unit'])
    return dict(
        question_id='BM1-' + identity(semantic), feature_id='BF1-' + identity(feature_identity),
        feature=scalar, feature_expression=expression, feature_kind=feature_kind,
        formula='(' + expression + ') ' + operator + ' ' + threshold,
        answer_set=['NO', 'YES'], comparator=operator, comparison_threshold=threshold,
        feature_unit=spec['unit'], source_question_id=source_question_id,
        source_variant_id=source_variant_id, source_outcome=outcome,
        expression='NOT_YET', missing='tested_master_binding;pending_renderer_and_derive',
        definition_status='BOUND', chart_status='PENDING', derive_status='PENDING',
        mine_status='PENDING')


def _bind_facet(tree_row, variant, spec):
    settings = dict(variant.settings)
    timeframe, lookback = map(int, tree_row['L2_timeframe'].split('x'))
    if timeframe not in range(1, 22) or lookback < 1:
        raise ValueError('registered native timeframe/lookback required')

    # Baked dials are consumed inside the measurement (they shape the feature,
    # not the comparison threshold); every registered dial must be accounted
    # for by exactly one of the threshold dial or the baked map. A None
    # cutoff_id means the facet has no threshold dial (all-boolean outcomes).
    allowed = ({spec['cutoff_id']} | set(spec['baked_cutoff_ids'])) - {None}
    if spec['binding'] == 'bool3':
        if settings:
            raise ValueError('bool3 binding takes no registered cutoff: ' + str(sorted(settings)))
        feature_extra = {}
    elif set(settings) != allowed:
        raise ValueError('master binding cannot silently ignore a cutoff: ' + str(sorted(settings)))
    else:
        feature_extra = {key: settings[dial] for dial, key in spec['baked_map'].items()}
    if 'volume_source_by_l3' in spec:
        feature_extra['volume_source'] = spec['volume_source_by_l3'][tree_row['L3_derivative']]
    if 'l3_map' in spec:
        feature_extra.update(spec['l3_map'][tree_row['L3_derivative']])
    if 'const_extra' in spec:
        # documented constants for rows registering no dial (precedent: the
        # trend 5% / weekly 1% / skew 0.5 documented constants)
        feature_extra = dict(feature_extra)
        feature_extra.update(spec['const_extra'])

    if spec['binding'] == 'bool3':
        return [_definition(spec, timeframe, lookback, outcome, 'identity', '=', '1',
                            'boolean', variant.variant_id, variant.source_question_id,
                            ';' + outcome, feature_extra)
                for outcome in spec['outcomes']]

    if spec['binding'] == 'mixed':
        v = settings[spec['cutoff_id']] if spec['cutoff_id'] is not None else None
        result = []
        for outcome in spec['outcomes']:
            kind, operator, tsource = spec['outcome_spec'][outcome]
            if tsource == 'cutoff':
                threshold = canonical_number(v)
            elif tsource.startswith('code'):
                threshold = tsource[4:]
            else:
                threshold = '1'
            suffix = ';max_inside_run' if tsource == 'cutoff' else ';' + outcome
            result.append(_definition(spec, timeframe, lookback, outcome, 'identity',
                                      operator, threshold, kind, variant.variant_id,
                                      variant.source_question_id, suffix, feature_extra))
        return result

    # binding == 'splitband': one measured dict, two ratio slots (bull/bear);
    # per-outcome ratio_key selects the slot; thresholds mirror the band dial.
    if spec['binding'] == 'splitband':
        v = settings[spec['cutoff_id']]
        high, low = _ratio_thresholds(spec, v)
        result = []
        for outcome in spec['outcomes']:
            transform = spec['transform_by_outcome'][outcome]
            operator = spec['comparator_by_outcome'][outcome]
            if operator == '>':
                threshold = high
            elif operator == '<':
                threshold = low
            else:
                threshold = low if spec['mirror'] else high
            extra = dict(feature_extra)
            extra['ratio_key'] = spec['feature_key_by_outcome'][outcome]
            extra, transform, operator, threshold, suffix = _closed_band_binding(
                extra, transform, operator, threshold, high, low)
            suffix += ';' + extra['ratio_key']
            result.append(_definition(spec, timeframe, lookback, outcome, transform,
                                      operator, threshold, 'continuous', variant.variant_id,
                                      variant.source_question_id, suffix, extra))
        return result

    # binding == 'band'
    v = settings[spec['cutoff_id']]
    high, low = _ratio_thresholds(spec, v)
    result = []
    for outcome in spec['outcomes']:
        transform = spec['transform_by_outcome'][outcome]
        operator = spec['comparator_by_outcome'][outcome]
        if operator == '>':
            threshold = high
        elif operator == '<':
            threshold = low
        else:  # '>=' band edge: ratio facets use the mirror side; signed facets reuse high
            threshold = low if spec['mirror'] else high
        suffix = (';mirror_min' if transform == 'mirror_min'
                  else ';abs' if transform == 'abs' else '')
        extra = feature_extra
        if spec['mirror']:
            extra, transform, operator, threshold, suffix = _closed_band_binding(
                extra, transform, operator, threshold, high, low)
        result.append(_definition(spec, timeframe, lookback, outcome, transform,
                                  operator, threshold, 'continuous', variant.variant_id,
                                  variant.source_question_id, suffix, extra))
    return result


def _facet_spec(tree_row):
    """The sub-spec binding this tree row, or None when the facet does not
    cover the row's (L1, L3) (falls through to the reference price binders)."""
    entry = FACETS.get(tree_row['L4_analysis'])
    if entry is None:
        return None
    specs = entry if isinstance(entry, list) else (entry,)
    key = (tree_row['L1_type'], tree_row['L3_derivative'])
    return next((spec for spec in specs if key in spec['l1_l3']), None)


def bind_master_question(tree_row, variant):
    """Bind a canonical source question+variant to strict binary definitions.

    Kimi candle/volume facets bind here; everything else falls through to the
    reference price binders, which raise NotImplementedError when unbound.
    """
    spec = _facet_spec(tree_row)
    if tree_row['part'] == 'base' and spec is not None:
        if tree_row['question_id'] != variant.source_question_id:
            raise ValueError('source tree and variant question differ')
        return _bind_facet(tree_row, variant, spec)
    return _bind_gpt_price(tree_row, variant)


_MASTER_RECIPES = {spec['recipe'] for _facet, spec in _iter_specs()}
# Recipes that compare each window candle with its predecessor need one extra
# native candle before the window (gaps, inside/outside); the
# 50-bar median volume recipes need 49 prior bars; vs_own_past reads its
# baseline length from the feature (baked S_baseline_bars dial).
_EXTRA_PRIOR = {'native_gap_up_fate_v1': 1, 'native_gap_down_fate_v1': 1,
                'native_inside_outside_seq_v1': 1,
                'native_gap_given_back_v1': 1, 'native_cross_round_v1': 1,
                'native_volume_dry_up_at_low_v1': 49,
                'native_absorption_day_v1': 49, 'native_capitulation_bar_v1': 49,
                'native_hl_base_breakout_v1': 30,
                'native_efficiency_v1': 1, 'native_skew_v1': 1,
                'native_autocorr_v1': 1}
_CATEGORICAL_RECIPES = {'native_gap_up_fate_v1', 'native_gap_down_fate_v1',
                        'native_inside_outside_seq_v1', 'native_volume_dry_up_at_low_v1',
                        'native_max_vol_position_v1', 'native_volume_spike_v1',
                        'native_maxvol_wick_v1', 'native_volume_dominance_flip_v1',
                        'native_ma_cross_v1', 'native_osc_cross_v1',
                        'native_shock_v1', 'native_osc_zone_share_v1',
                        'native_full_stack_streak_v1',
                        'native_ma30_side_streak_v1',
                        'native_osc_swing_speed_v1',
                        'native_absorption_day_v1', 'native_capitulation_bar_v1',
                        'native_hl_base_breakout_v1', 'native_high_then_low_v1',
                        'native_run_structure_v1', 'native_weekly_trend_v1',
                        'native_weekly_stack_v1', 'native_extreme_position_v1',
                        'native_exit_os_v1', 'native_series_trend_v1',
                        'native_distance_route_v1', 'native_above_share_v1',
                        'native_efficiency_v1', 'native_skew_v1',
                        'native_autocorr_v1', 'native_stack_flip_v1',
                        'native_speed_v1', 'native_vs_own_past_v1',
                        'native_drawdown_vs_past_v1', 'native_updown_vs_past_v1',
                        'native_time_in_zone_v1', 'native_price_divergence_v1',
                        'native_legs_last_phase_v1', 'native_legs_phase_seq3_v1',
                        'native_legs_len_vs_prev_v1', 'native_legs_size_vs_prev_v1',
                        'native_legs_speed_vs_prev_v1',
                        'native_flag_v1', 'native_cup_handle_v1',
                        'native_touch_52w_v1', 'native_new_extreme_v1',
                        'native_gap_side_v1', 'native_gap_count_v1',
                        'native_gap_age_v1', 'native_partial_fill_v1',
                        'native_magnet_v1', 'native_follow_through_v1',
                        'native_bb_reentry_v1', 'native_bb_band_walk_v1',
                        'native_bb_pctb_path_v1', 'native_bb_time_upper_v1',
                        'native_donchian_fail_shape_v1',
                        'native_atr_range_max_position_v1',
                        'native_atr_vol_direction_link_v1',
                        'native_adx_slope_v1', 'native_adx_di_cross_v1',
                        'native_adx_peak_turn_v1', 'native_adx_time_trending_v1',
                        'native_adx_trend_strength_route_v1',
                        'native_ichimoku_tk_cross_v1',
                        'native_ichimoku_cloud_twist_v1',
                        'native_ichimoku_cloud_route_v1',
                        'native_ichimoku_time_above_v1',
                        'native_ichimoku_kijun_tests_v1',
                        'native_ichimoku_chikou_route_v1',
                        'native_donchian_time_top_v1',
                        'native_donchian_midline_cross_v1',
                        'native_donchian_failed_break_v1',
                        'native_tail_event_v1', 'native_extreme_count_v1',
                        'native_pattern_1d_mix_v1', 'native_pattern_2d_mix_v1',
                        'native_pattern_3d_seen_v1',
                        'native_close_location_route_v1',
                        'native_size_vs_chart_v1',
                        'native_run_unusual_v1', 'native_gap_given_back_v1',
                        'native_cross_round_v1', 'native_touch_order_v1',
                        'native_days_since_partial_flip_v1',
                        'native_rejection_v1', 'native_current_level_touches_v1',
                        'native_wick_evolution_v1'}


def evaluate_master(definition, bars, setup_date, expected_slot):
    """Evaluate from supplied source history; do not pre-trim MA history to N.

    Native MA state uses all supplied complete candles before setup. The facet
    alone uses N candles. The derivation caller must supply its complete source
    prefix, with the same shared-calendar slots and availability as the world.
    """
    feature = definition['feature']
    if feature['recipe'] in _MASTER_RECIPES:
        if (feature.get('ratio_band_contract') == 'LITERAL_CLOSED_INTERVAL_V2'
                and float(feature['ratio_band_lower']) > float(feature['ratio_band_upper'])):
            # Some registered OAT hi rungs are below 1, so lo=1/hi > hi.
            # Keep those variants in the inventory, but an inverted interval
            # has no defined three-way partition. Do not swap/cap its cutoffs
            # or invent a priority between simultaneously true outer buckets.
            return BinaryAnswer('NOT_EVALUABLE', 'INVERTED_LITERAL_RATIO_BAND')
        extra = _EXTRA_PRIOR.get(feature['recipe'], 0)
        if feature['recipe'] == 'native_volume_vs_own_past_v1':
            extra = int(feature['baseline_bars'])  # baked S_baseline_bars dial
        if feature['recipe'] == 'native_volume_spike_v1':
            extra = int(feature['spike_baseline_bars']) - 1  # baked C031 dial
        if feature['recipe'] in ('native_rsi_floor_v1', 'native_rsi_ceiling_v1'):
            extra = int(feature['rsi_period'])               # RSI seed warmup
        if feature['recipe'] in ('native_osc_cross_v1', 'native_osc_zone_share_v1',
                                 'native_osc_swing_speed_v1',
                                 'native_extreme_position_v1', 'native_exit_os_v1'):
            extra = int(feature['osc_warmup'])               # oscillator seed warmup
        if feature['recipe'] == 'native_shock_v1':
            extra = int(feature['baseline_bars'])            # median-range baseline
        native_osc = (feature['recipe'] in (
            'native_osc_cross_v1', 'native_osc_zone_share_v1',
            'native_osc_swing_speed_v1', 'native_extreme_position_v1',
            'native_exit_os_v1')
            and feature['osc_kind'] in ('RSI', 'MACD', 'STOCH'))
        recursive_rsi = feature['recipe'] in (
            'native_rsi_floor_v1', 'native_rsi_ceiling_v1', 'native_hl_base_breakout_v1')
        native_atr = feature['recipe'] in (
            'native_run_biggest_move_ratio_v1', 'native_maxvol_wick_v1',
            'native_segment_atr_compare_v1', 'native_absorption_day_v1',
            'native_capitulation_bar_v1', 'native_series_trend_v1')
        if native_osc or recursive_rsi or native_atr or feature['recipe'] in ('native_ma_cross_v1', 'native_ma_slope_v1',
                                 'native_ma_cross_count_v1', 'native_full_stack_streak_v1',
                                 'native_ma30_side_streak_v1', 'native_weekly_stack_v1',
                                 'native_path_dir_v1', 'native_distance_route_v1',
                                 'native_above_share_v1', 'native_stack_flip_v1',
                                 'native_speed_v1', 'native_vs_own_past_v1',
                                 'native_drawdown_vs_past_v1', 'native_updown_vs_past_v1',
                                 'native_time_in_zone_v1', 'native_price_divergence_v1',
                                 'native_legs_last_phase_v1', 'native_legs_phase_count_v1',
                                 'native_legs_phase_seq3_v1', 'native_legs_len_vs_prev_v1',
                                 'native_legs_size_vs_prev_v1', 'native_legs_speed_vs_prev_v1',
                                 'native_legs_vol_vs_prev_v1', 'native_legs_pump_fade_cycles_v1',
                                 'native_flag_v1', 'native_cup_handle_v1',
                                 'native_touch_52w_v1', 'native_new_extreme_v1',
                                 'native_gap_side_v1', 'native_gap_count_v1',
                                 'native_gap_age_v1', 'native_partial_fill_v1',
                                 'native_follow_through_v1',
                                 'native_bb_reentry_v1', 'native_bb_band_walk_v1',
                                 'native_bb_pctb_path_v1', 'native_bb_time_upper_v1',
                                 'native_donchian_fail_shape_v1',
                                 'native_adx_slope_v1', 'native_adx_di_cross_v1',
                                 'native_adx_peak_turn_v1', 'native_adx_time_trending_v1',
                                 'native_adx_trend_strength_route_v1',
                                 'native_ichimoku_tk_cross_v1',
                                 'native_ichimoku_cloud_twist_v1',
                                 'native_ichimoku_cloud_route_v1',
                                 'native_ichimoku_time_above_v1',
                                 'native_ichimoku_kijun_tests_v1',
                                 'native_ichimoku_chikou_route_v1',
                                 'native_donchian_time_top_v1',
                                 'native_donchian_midline_cross_v1',
                                 'native_donchian_failed_break_v1',
                                 'native_tail_event_v1', 'native_extreme_count_v1',
                                 'native_run_unusual_v1',
                                 'native_size_vs_chart_v1',
                                 'native_touch_order_v1',
                                 'native_days_since_partial_flip_v1',
                                 'native_rejection_v1',
                                 'native_current_level_touches_v1'):
            # Required facet/history groups must be present; an old halt/IPO
            # partial group is omitted only from indicator initialization.
            required = feature['lookback']
            if feature['recipe'] in ('native_ma_cross_v1', 'native_ma_cross_count_v1',
                                     'native_osc_cross_v1', 'native_exit_os_v1',
                                     'native_stack_flip_v1'):
                required += 1
            if feature['recipe'] == 'native_hl_base_breakout_v1':
                required += _EXTRA_PRIOR[feature['recipe']]
            if feature['recipe'] in ('native_absorption_day_v1', 'native_capitulation_bar_v1'):
                required += _EXTRA_PRIOR[feature['recipe']]  # 50-bar volume-median baseline
            if feature['recipe'] == 'native_ma30_side_streak_v1':
                required += int(feature['long_history_bars'])
            if feature['recipe'] == 'native_speed_v1':
                required += int(feature['series_warmup']) + 1
            if feature['recipe'] == 'native_vs_own_past_v1':
                required += int(feature['baseline_bars']) + int(feature['series_warmup'])
            if feature['recipe'] == 'native_drawdown_vs_past_v1':
                required += int(feature['history_bars']) + 1
            if feature['recipe'] == 'native_updown_vs_past_v1':
                required += 250  # documented baseline constant (no dial registered)
            if feature['recipe'] == 'native_time_in_zone_v1':
                required += int(feature['series_warmup'])
                if feature['zone_kind'] == 'percentile':
                    required += int(feature['percentile_bars'])
            if feature['recipe'] == 'native_price_divergence_v1':
                required += int(feature['series_warmup']) + 1
            if feature['recipe'] in ('native_legs_last_phase_v1',
                                     'native_legs_phase_count_v1',
                                     'native_legs_phase_seq3_v1',
                                     'native_legs_len_vs_prev_v1',
                                     'native_legs_size_vs_prev_v1',
                                     'native_legs_speed_vs_prev_v1',
                                     'native_legs_vol_vs_prev_v1',
                                     'native_legs_pump_fade_cycles_v1',
                                     'native_flag_v1', 'native_cup_handle_v1'):
                # 15 aggregated bars seed ATR14 on the recipe's own stream +
                # 1 prior aggregated close (first window bar's shock/pole
                # base close).
                required += 16
            if feature['recipe'] == 'native_touch_52w_v1':
                required += int(feature['hist_bars'])
            if feature['recipe'] == 'native_new_extreme_v1':
                required += int(feature['ref_bars'])
            if feature['recipe'] in ('native_gap_side_v1', 'native_gap_count_v1',
                                     'native_gap_age_v1', 'native_partial_fill_v1'):
                required += int(feature['scan_bars']) + 1  # the t-1 edge bar
            if feature['recipe'] == 'native_follow_through_v1':
                required += 252  # documented new-high history constant (no dial registered)
            if feature['recipe'] in ('native_bb_reentry_v1', 'native_bb_band_walk_v1',
                                     'native_bb_pctb_path_v1', 'native_bb_time_upper_v1',
                                     'native_donchian_fail_shape_v1'):
                required += 20  # Bollinger SMA20/stddev seed or Donchian20 channel
            if feature['recipe'] in ('native_adx_slope_v1', 'native_adx_di_cross_v1',
                                     'native_adx_peak_turn_v1',
                                     'native_adx_time_trending_v1',
                                     'native_adx_trend_strength_route_v1'):
                required += 27  # registered ADX14/DI Wilder seed warmup
            if feature['recipe'] in ('native_ichimoku_tk_cross_v1',
                                     'native_ichimoku_cloud_twist_v1',
                                     'native_ichimoku_cloud_route_v1',
                                     'native_ichimoku_time_above_v1',
                                     'native_ichimoku_kijun_tests_v1',
                                     'native_ichimoku_chikou_route_v1'):
                required += 78  # 52 senkouB seed + 26 projection offset
            if feature['recipe'] in ('native_donchian_time_top_v1',
                                     'native_donchian_midline_cross_v1',
                                     'native_donchian_failed_break_v1'):
                required += 20  # Donchian20 channel
            if feature['recipe'] == 'native_tail_event_v1':
                required += 61  # 60 prior completed returns (+1 price bar)
            if feature['recipe'] == 'native_extreme_count_v1':
                required += 252  # documented new-high history constant
            if feature['recipe'] == 'native_size_vs_chart_v1':
                required += 252  # documented "all prior history" convention
            if feature['recipe'] == 'native_run_unusual_v1':
                required += 252  # documented run-distribution baseline
            if feature['recipe'] == 'native_touch_order_v1':
                required += int(feature['ma_period'])  # MA seed warmup
            if feature['recipe'] == 'native_days_since_partial_flip_v1':
                required += 200  # SMA200 seed warmup (stack state computable)
            if feature['recipe'] == 'native_rejection_v1':
                required += int(feature['hist_bars']) + 14  # C215 ref + ATR14 seed
            if feature['recipe'] == 'native_current_level_touches_v1':
                required += 15  # ATR14 seed (tolerance at the last bar)
            # gap_given_back / cross_round need one prior bar (t-1 edge):
            # handled by _EXTRA_PRIOR on the simple path
            # pattern_1d/2d/3d_mix and close_location_route: window-only,
            # they stay on the simple path (extra 0, like batch 23's
            # range_max_position/vol_direction_link)
            window = _tf_window(bars, setup_date, expected_slot,
                                required, feature['candle_days'])
            candles = None if window is None else _native_indicator_history(
                bars, setup_date, expected_slot, feature['candle_days'])
        else:
            lookback = feature['lookback'] + extra
            candles = _tf_window(bars, setup_date, expected_slot, lookback, feature['candle_days'])
        measured = None if candles is None else _measure(feature['recipe'], candles, feature)
        if feature['recipe'] in _CATEGORICAL_RECIPES:
            if measured is None:
                value = None
            else:
                outcome = definition['source_outcome']
                if feature['recipe'] == 'native_inside_outside_seq_v1' and outcome == 'inside_cluster_ge':
                    value = measured['inside_max_run']
                else:
                    value = bool(measured[outcome])
            return evaluate_binary(value, definition['comparator'],
                                   definition['comparison_threshold'],
                                   feature_kind=definition['feature_kind'])
        raw = measured
        if 'ratio_key' in feature:
            raw = None if measured is None else measured[feature['ratio_key']]
        value = None if raw is None else _apply_transform(raw, feature['transform'], feature)
        return evaluate_binary(value, definition['comparator'],
                               definition['comparison_threshold'],
                               feature_kind=definition['feature_kind'])
    # GPT integration fix (PR #179, ported): the reference fallback measures
    # native candles on the fixed slot//k calendar, not daily slots; adapt.
    if feature['recipe'] not in ('native_intraday_change_fraction_v1',
                                 'native_interday_change_fraction_v1',
                                 'native_close_streak_balance_v1'):
        raise NotImplementedError('unbound canonical master feature: ' + feature['recipe'])
    needed = feature['lookback'] + (feature['recipe'] == 'native_close_streak_balance_v1')
    candles = _tf_window(bars, setup_date, expected_slot, needed, feature['candle_days'])
    if candles is None:
        return evaluate_binary(None, definition['comparator'],
                               definition['comparison_threshold'],
                               feature_kind=definition['feature_kind'])
    last_native = (expected_slot + 1) // feature['candle_days'] - 1
    native = {last_native - len(candles) + 1 + i: bar for i, bar in enumerate(candles)}
    return _eval_gpt_price(definition, native, setup_date, last_native)
