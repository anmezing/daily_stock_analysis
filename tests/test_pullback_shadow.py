"""回踩影子规则的离线控制变量测试，不调用哨兵、数据库或推送。"""

import json
from copy import deepcopy

import pytest

from src.core.pullback_shadow import evaluate_pullback_shadow


def _snap(*, ohlc=(101, 110, 100, 108), pattern="solid_bull", reversal=True,
          current=120, peers=(80, 90, 100, 110, 120), macd="golden_cross", rvol=1.0, ema=106, vwap=107):
    opening, high, low, close = ohlc
    bar = {
        "start_et": "12:05", "feed": "iex", "volume": current,
        "open": opening, "high": high, "low": low, "close": close,
        "clv": round((close - low) / (high - low), 2),
        "body_ratio": abs(close - opening) / (high - low),
        "pattern": pattern, "bullish_reversal": reversal,
    }
    return {"pullback_evidence": {
        "version": 1, "source": "alpaca_iex", "asof_et": "2026-12-29T12:11:49-05:00",
        "bar": bar,
        "tail": {
            "start_et": "12:10", "partial": True, "feed": "iex", "volume": 20,
            "open": close, "high": close, "low": close, "close": close,
        },
        "volume": {"current": current, "peers": list(peers), "ratio": round(current / (sum(peers) / len(peers)), 2)},
        "indicators": {"macd_state": macd, "rvol": rvol, "ema20": ema, "vwap": vwap},
    }}


def _shadow(snap, price=108, setup="support_stabilized"):
    before = deepcopy(snap)
    result = evaluate_pullback_shadow(snap, price=price, setup=setup)
    assert snap == before
    assert result["version"] == 1
    assert result["reasons"] and all(isinstance(reason, str) for reason in result["reasons"])
    assert json.loads(json.dumps(result, allow_nan=False)) == result
    return result


@pytest.mark.parametrize("current", [9, 120])
def test_probe_tiny_body_is_not_solid_even_with_normal_volume(current):
    # 复盘中的合成反例，固定金叉和双线之上，隔离实体力度与成交量。
    snap = _snap(ohlc=(1381.33, 1381.48, 1381.12, 1381.34), current=current, ema=1381, vwap=1381)
    result = _shadow(snap, price=1381.34)
    assert result["stage"] == "observe"
    assert "body_shorter_than_wick" in result["reasons"]
    assert result["metrics"]["body_ratio"] == pytest.approx(1 / 36)
    assert ("bar_below_median" in result["reasons"]) == (current == 9)


@pytest.mark.parametrize(("pattern", "ohlc", "reversal", "expected"), [
    ("solid_bull", (101, 110, 100, 108), True, "confirmed"),
    ("bullish_engulfing", (104, 110, 100, 107), True, "confirmed"),
    ("hammer", (108, 110, 100, 107), True, "confirmed"),
    ("shooting_star", (104, 110, 100, 101), False, "observe"),
    ("neutral", (105, 110, 100, 105), False, "observe"),
    ("solid_bull", (101, 110, 100, 108), False, "observe"),
])
def test_completed_pattern_and_flag_both_matter(pattern, ohlc, reversal, expected):
    snap = _snap(pattern=pattern, ohlc=ohlc, reversal=reversal)
    assert _shadow(snap)["stage"] == expected


@pytest.mark.parametrize(("macd", "expected"), [
    ("converging_up", "candidate"),
    ("golden_cross", "confirmed"),
    ("bullish", "confirmed"),
    ("stabilizing", "observe"),
    ("bullish_fading", "observe"),
    ("bearish_accelerating", "observe"),
])
def test_macd_negative_histogram_shrinking_is_not_a_cross(macd, expected):
    result = _shadow(_snap(macd=macd))
    assert result["stage"] == expected
    assert macd in result["reasons"]


def test_support_turn_below_both_anchors_can_be_a_candidate():
    snap = _snap(pattern="bullish_engulfing", macd="converging_up", vwap=111, ema=110, rvol=0.8)
    result = _shadow(snap)
    assert result["stage"] == "candidate"
    assert {"price_below_vwap", "price_below_ema20", "rvol_below_normal"} <= set(result["reasons"])
    assert _shadow(snap, setup="dip_reclaim")["stage"] == "observe"
    assert _shadow(snap, price=99)["stage"] == "observe"


def test_confirmation_uses_both_completed_close_and_live_price():
    snap = _snap(vwap=109)
    assert _shadow(snap)["stage"] == "confirmed"  # 支撑企稳只需守住 EMA20
    assert _shadow(snap, setup="dip_reclaim")["stage"] == "observe"
    assert _shadow(snap, price=109, setup="dip_reclaim")["stage"] == "candidate"
    assert _shadow(_snap(), setup="dip_reclaim")["stage"] == "confirmed"
    snap["pullback_evidence"]["indicators"].update(ema20=108, ema20_raw=108.004)
    assert _shadow(snap)["stage"] == "candidate"


def test_low_volume_is_neither_automatically_support_nor_a_blanket_veto():
    for rvol in (0.5, 2.0):
        result = _shadow(_snap(current=70, rvol=rvol))
        assert result["stage"] == "observe"
        assert "bar_below_median" in result["reasons"]
    assert _shadow(_snap(current=120, rvol=0.5))["stage"] == "candidate"
    # 单根巨量抬高均值，典型水平仍能进入候选。复算不使用显示时舍入的 1.00。
    result = _shadow(_snap(current=100, peers=(90, 100, 410)))
    assert result["stage"] == "candidate"
    assert result["metrics"]["peer_median"] == 100
    assert result["metrics"]["peer_mean"] == 200
    result = _shadow(_snap(current=100, peers=(100, 100, 101)))
    assert result["metrics"]["bar_ratio"] == 1.0
    assert result["metrics"]["raw_bar_ratio"] < 1
    assert result["stage"] == "candidate"


def test_iex_basis_takes_precedence_over_bar_volume_and_clipped_ratio():
    snap = _snap(current=2)
    evidence = snap["pullback_evidence"]
    evidence["bar"]["volume"] = 5000
    evidence["volume"].update(column="_iex_vol", ratio=0.05)
    result = _shadow(snap)
    assert result["stage"] == "observe"
    assert result["metrics"]["raw_bar_ratio"] == 0.02


def test_precision_at_equal_wicks_and_completed_tail():
    snap = _snap(ohlc=(100.1, 100.5, 100.0, 100.3), ema=100.2, vwap=100.3)
    evidence = snap["pullback_evidence"]
    evidence["tail"] = dict(evidence["bar"], partial=False)
    assert _shadow(snap, price=100.3)["stage"] == "confirmed"


@pytest.mark.parametrize(("section", "key", "value"), [
    ("bar", "open", None), ("bar", "high", 105), ("bar", "clv", 0.2),
    ("bar", "bullish_reversal", "true"), ("bar", "body_ratio", None),
    ("bar", "body_ratio", 0.03), ("bar", "pattern", "unrecognized"),
    ("volume", "current", None), ("volume", "peers", [100, 100]),
    ("volume", "peers", [100, 0, 100]), ("volume", "ratio", 0.1),
    ("volume", "ratio", None), ("indicators", "macd_state", None),
    ("indicators", "macd_state", "new_state"), ("indicators", "vwap", float("inf")),
    ("indicators", "ema20", False), ("indicators", "rvol", float("nan")),
    ("tail", "start_et", "12:05"),
])
def test_missing_malformed_or_conflicting_inputs_are_unknown(section, key, value):
    snap = _snap()
    snap["pullback_evidence"][section][key] = value
    result = _shadow(snap)
    assert result["stage"] == "unknown"
    assert "evaluation_error" not in result["reasons"]


def test_old_snapshots_and_unknown_setups_never_use_live_fallbacks():
    for snap in (None, {}, {"pullback_evidence": None}, {"pullback_evidence": {"version": 2}},
                 {"last_bar_pattern_5m": "solid_bull", "last_bar_bullish_reversal": True}):
        assert _shadow(snap)["stage"] == "unknown"
    assert _shadow(_snap(), setup="other")["stage"] == "unknown"
    assert _shadow(_snap(), price=None)["stage"] == "unknown"
    snap = _snap()
    expected = _shadow(snap)
    evidence = snap["pullback_evidence"]
    evidence["tail"].update(open=110, close=100, volume=1)
    assert _shadow(snap) == expected
    del evidence["bar"]
    assert _shadow(snap)["stage"] == "unknown"


def test_internal_failure_has_a_distinct_unknown_reason(monkeypatch):
    def fail(_values):
        raise ArithmeticError("synthetic failure")

    monkeypatch.setattr("src.core.pullback_shadow.median", fail)
    assert _shadow(_snap()) == {"version": 1, "stage": "unknown", "reasons": ["evaluation_error"]}
