"""Offline checks for the exact bars and samples behind a regular-session snapshot."""

import json
import sys
from unittest.mock import Mock, patch

import pandas as pd
import pytest

from src.core import us_intraday_metrics as metrics
from src.core import us_market_intelligence as intelligence


def _et(clock, day="2026-12-29"):
    return pd.Timestamp(f"{day} {clock}", tz="America/New_York").to_pydatetime()


def _bars(start, count, volume=100):
    return pd.DataFrame(
        {"Open": 1382.0, "High": 1383.0, "Low": 1381.0, "Close": 1381.5, "Volume": volume},
        index=pd.date_range(_et(start), periods=count, freq="5min"),
    )


def _parse(frame, clock, **kwargs):
    snap = metrics.analyze_us_intraday_bars(frame, now_et=_et(clock), **kwargs)
    evidence = snap["pullback_evidence"]
    assert evidence["version"] == 1
    assert json.loads(json.dumps(evidence, allow_nan=False)) == evidence
    return snap, evidence


@pytest.mark.parametrize("ohlcv, pattern, body, ratio, reversal", [
    ([1381.33, 1381.48, 1381.12, 1381.34, 9], "solid_bull", 1 / 36, 0.09, True),
    ([1381.16, 1381.48, 1381.12, 1381.44, 110], "solid_bull", 28 / 36, 1.1, True),
    ([1382.27, 1384.00, 1381.06, 1381.34, 51], "shooting_star", 0.93 / 2.94, 0.51, False),
])
def test_small_body_normal_bull_and_weak_close_keep_live_classification(ohlcv, pattern, body, ratio, reversal):
    frame = _bars("11:40", 7)
    frame.iloc[-2] = ohlcv
    frame.iloc[-1] = [1381.34, 1381.50, 1381.21, 1381.315, 9999]
    snap, ev = _parse(frame, "12:11:49.010318")
    assert ev["asof_et"] == "2026-12-29T12:11:49.010318-05:00"
    assert ev["source"] is None and ev["bar"]["feed"] is None
    assert ev["bar"]["start_et"] == "12:05"
    assert ev["bar"]["end_et"] == ev["tail"]["start_et"] == "12:10"
    assert ev["tail"]["partial"] is True and ev["tail"]["close"] == 1381.315
    assert [ev["bar"][k] for k in ("open", "high", "low", "close", "volume")] == ohlcv
    assert ev["bar"]["body_ratio"] == pytest.approx(body)
    assert ev["bar"]["pattern"] == snap["last_bar_pattern_5m"] == pattern
    assert ev["bar"]["clv"] == snap["last_bar_clv"]
    assert ev["bar"]["bullish_reversal"] is snap["last_bar_bullish_reversal"] is reversal
    assert ev["volume"]["current"] == ohlcv[-1]
    assert ev["volume"]["peers"] == [100] * 5
    assert ev["volume"]["ratio"] == snap["last_bar_vol_ratio_5m"] == ratio


def test_gap_revision_and_close_boundary_do_not_invent_an_intervening_bar():
    frame = _bars("10:10", 5).drop(_et("10:25"))
    revision = _bars("10:20", 1)
    revision.iloc[0] = [1381.5, 1382.6, 1381.1, 1382.5, 95]
    frame = pd.concat([frame, revision])
    _, before = _parse(frame, "10:34:59.999999")
    assert before["bar"]["start_et"] == "10:20"
    assert before["bar"]["pattern"] == "bullish_engulfing"
    assert before["bar"]["close"] == 1382.5
    assert before["prev_bar"]["start_et"] == "10:15" and before["prev_bar"]["open"] == 1382.0
    assert before["prev2_bar"]["start_et"] == "10:10"
    assert before["tail"]["partial"] is True and before["tail"]["end_et"] == "10:35"
    _, after = _parse(frame, "10:35")
    assert after["bar"]["start_et"] == after["tail"]["start_et"] == "10:30"
    assert after["tail"]["partial"] is False
    assert after["prev_bar"] == {k: before["bar"][k] for k in after["prev_bar"]}
    assert after["volume"]["peers"] == [100, 100, 95]


def test_opening_partial_is_never_recorded_as_a_completed_bar():
    frame = _bars("09:30", 1)
    snap, ev = _parse(frame, "09:34:59")
    assert snap["last_bar_pattern_5m"] and snap["completed_regular_bars"] == 0
    assert all(v is None for v in ev["bar"].values())
    assert ev["prev_bar"] is ev["prev2_bar"] is None
    assert ev["tail"]["partial"] is True and ev["tail"]["start_et"] == "09:30"
    assert ev["volume"]["current"] is ev["volume"]["ratio"] is None
    assert ev["volume"]["peers"] == []
    assert ev["indicators"]["macd_state"] is ev["indicators"]["ema20"] is None
    frame.iloc[0] = [100, 100, 100, 100, 0]
    _, flat = _parse(frame, "09:35")
    assert flat["bar"]["body_ratio"] is None and flat["bar"]["volume"] == 0


def test_mixed_feed_uses_actual_volume_column_and_last_five_positive_peers():
    frame = _bars("09:30", 9, volume=5000)
    frame["_is_sip"] = [True] * 6 + [False] * 3
    frame["_iex_vol"] = [10, 20, 0, 30, 40, 50, 60, 4, 200]
    _, ev = _parse(frame, "10:11")
    assert ev["bar"]["feed"] == "iex" and ev["bar"]["volume"] == 5000
    assert ev["volume"] == {
        "feed": "iex", "column": "_iex_vol", "current": 4,
        "peers": [20, 30, 40, 50, 60], "ratio": 0.1,
        "peer_starts_et": ["09:35", "09:45", "09:50", "09:55", "10:00"],
    }
    frame.loc[_et("10:05"), "_is_sip"] = True
    _, sip = _parse(frame, "10:11")
    assert sip["bar"]["feed"] == sip["volume"]["feed"] == "sip"
    assert sip["tail"]["feed"] == "iex"
    assert sip["volume"]["current"] == 5000 and sip["volume"]["ratio"] == 1
    assert sip["volume"]["peer_starts_et"] == ["09:35", "09:40", "09:45", "09:50", "09:55"]


def test_missing_iex_volume_never_substitutes_consolidated_volume():
    frame = _bars("09:30", 5)
    frame["_is_sip"] = [True] * 4 + [False]
    frame["_iex_vol"] = [None, 10, 0, 20, None]
    _, ev = _parse(frame, "09:55")
    assert ev["volume"]["current"] is ev["volume"]["ratio"] is None
    assert ev["volume"]["peers"] == [10, 20]
    frame = frame.drop(columns="_iex_vol")
    _, ev = _parse(frame, "09:55")
    assert ev["volume"]["current"] is ev["volume"]["ratio"] is None
    assert ev["volume"]["peers"] == []


def test_iex_rvol_fallback_and_clipped_local_ratio_keep_their_distinct_samples():
    frame = _bars("09:30", 4, volume=10000)
    frame["_is_sip"] = [True, True, True, False]
    frame["_iex_vol"] = [100, 100, 100, 1]
    prior = []
    for day in ("2026-12-23", "2026-12-28"):
        history = frame.copy()
        history.index = pd.date_range(_et("09:30", day), periods=4, freq="5min")
        history["_is_sip"] = False
        history["_iex_vol"] = 50
        prior.append(history)
    snap, ev = _parse(pd.concat([*prior, frame]), "09:50")
    assert ev["volume"]["peers"] == [100, 100, 100] and ev["volume"]["current"] == 1
    assert ev["volume"]["ratio"] == snap["last_bar_vol_ratio_5m"] == 0.05
    assert ev["indicators"]["rvol_basis"] == {
        "feed": "iex", "cutoff_et": "09:45", "current": 301, "peers": [200, 200],
    }
    assert ev["indicators"]["rvol"] == snap["intraday_rvol"] == round(301 / 200, 2)


def test_missing_open_is_not_backfilled_in_evidence():
    frame = _bars("10:35", 1)
    frame.loc[_et("10:35"), "Open"] = float("nan")
    snap, ev = _parse(frame, "10:40:52")
    assert snap["last_completed_bar_close"] == ev["tail"]["close"] == 1381.5
    assert ev["bar"]["open"] is ev["tail"]["open"] is ev["bar"]["body_ratio"] is None
    assert ev["bar"]["pattern"] == snap["last_bar_pattern_5m"]


def test_indicator_history_excludes_live_tail_but_price_and_vwap_include_it():
    today = _bars("09:30", 5, volume=150)
    today.iloc[-1] = [1382, 1401, 1381, 1400, 300]
    prior = []
    for day in ("2026-12-23", "2026-12-28"):
        history = _bars("09:30", 20)
        history.index = pd.date_range(_et("09:30", day), periods=len(history), freq="5min")
        history["Close"] = [1382 - i * 0.04 for i in range(20)]
        prior.append(history)
    frame = pd.concat([*prior, today])
    frame["_is_sip"] = True
    frame.loc[_et("09:45"):, "_is_sip"] = False
    frame["_iex_vol"] = 10
    snap, ev = _parse(frame, "09:52")
    ind = ev["indicators"]
    assert ind["price"] == 1400 and ind["vwap"] == snap["intraday_vwap"] > 1382
    assert ind["rvol"] == snap["intraday_rvol"] == 1.5
    assert ind["rvol_basis"] == {"feed": "sip", "cutoff_et": "09:40", "current": 450, "peers": [300, 300]}
    closes = frame["Close"].iloc[:-1]
    assert ind["ema20_raw"] == closes.ewm(span=20, adjust=False).mean().iloc[-1]
    assert ind["ema20"] == snap["ema20_5m"] == round(ind["ema20_raw"], 2)
    assert ind["above_ema20"] is True
    dif = closes.ewm(span=12, adjust=False).mean() - closes.ewm(span=26, adjust=False).mean()
    dea = dif.ewm(span=9, adjust=False).mean()
    hist = (dif - dea) * 2
    assert ind["macd_state"] == snap["macd_5m_state"] and ind["macd_state"]
    for key, value in (("dif", dif.iloc[-1]), ("dea", dea.iloc[-1]), ("hist", hist.iloc[-1]),
                       ("prev_hist", hist.iloc[-2])):
        assert ind["macd_raw"][key] == value
        assert ind[f"macd_{key}"] == snap[f"macd_5m_{key}"] == round(value, 4)


def test_evidence_error_does_not_change_existing_snapshot():
    frame = _bars("09:30", 6)
    expected, _ = _parse(frame, "09:58")
    expected.pop("pullback_evidence")
    with patch.object(metrics, "_pullback_evidence", side_effect=ValueError("bad metadata")):
        assert metrics.analyze_us_intraday_bars(frame, now_et=_et("09:58")) == expected


@pytest.fixture
def offline_sources(monkeypatch):
    yahoo = Mock()
    monkeypatch.setitem(sys.modules, "yfinance", yahoo)
    monkeypatch.setattr(metrics, "_EXTENDED_CACHE", {})
    monkeypatch.setattr(metrics, "_YF_COOLDOWN_UNTIL", 0.0)
    monkeypatch.setattr(metrics, "_archive_intraday_bars", Mock())
    monkeypatch.setattr(metrics, "datetime", Mock(now=Mock(return_value=_et("10:11"))))
    monkeypatch.setattr(intelligence, "has_alpaca_credentials", lambda: True)
    return yahoo.Ticker


@pytest.mark.parametrize("missing", [True, False])
def test_alpaca_stitch_keeps_missing_volume_distinct_from_zero(offline_sources, missing):
    def response(rows):
        return Mock(status_code=200, json=Mock(return_value={"bars": rows}))

    def raw(minute, volume):
        return {"t": f"2026-12-29T15:{minute}:00Z", "o": 100, "h": 102, "l": 99, "c": 101, "v": volume}

    sip = [dict(raw("00", 500), t=f"2026-12-29T14:{m}:00Z") for m in ("50", "55")]
    iex = [dict(row, v=10) for row in sip] + [raw("00", 10), raw("05", 0), raw("10", 11)]
    if missing:
        iex[-2].pop("v")
    with patch.object(intelligence.requests, "get", side_effect=[response(sip), response(iex)]) as get:
        frame = intelligence.fetch_alpaca_5m_bars("ASML", api_key="test", api_secret="test")
    assert [call.kwargs["params"]["feed"] for call in get.call_args_list] == ["sip", "iex"]
    assert frame["Volume"].tolist() == [500, 500, 10, 0, 11]
    with patch.object(intelligence, "fetch_alpaca_5m_bars", return_value=frame) as fetch:
        snap = metrics.fetch_us_extended_snapshot("ASML")
        ev = snap["pullback_evidence"]
        assert metrics.fetch_us_extended_snapshot("ASML")["pullback_evidence"] == ev
        fetch.assert_called_once_with("ASML")
    offline_sources.assert_not_called()
    assert ev["source"] == snap["source"] == "alpaca_iex"
    assert ev["prev2_bar"]["feed"] == "sip" and ev["prev2_bar"]["volume"] == 500
    assert ev["bar"]["feed"] == ev["tail"]["feed"] == "iex"
    assert ev["bar"]["volume"] == ev["volume"]["current"] == (None if missing else 0)
    assert ev["volume"]["peers"] == [10, 10, 10] and ev["volume"]["ratio"] is None


@pytest.mark.parametrize("merge, source", [(False, "yfinance"), (True, "alpaca_sip+yfinance")])
def test_final_source_after_yahoo_selection_preserves_regular_feed(offline_sources, merge, source):
    alpaca = pd.concat([_bars("08:30", 1), _bars("09:30", 1)])
    alpaca["_is_sip"] = True
    yahoo = pd.concat([_bars("08:30", 1, volume=0 if merge else 10), _bars("09:30", 9)])
    offline_sources.return_value.history.return_value = yahoo
    with patch.object(intelligence, "fetch_alpaca_5m_bars", return_value=alpaca) as fetch:
        snap = metrics.fetch_us_extended_snapshot("ASML")
        fetch.assert_called_once_with("ASML")
    offline_sources.return_value.history.assert_called_once()
    ev = snap["pullback_evidence"]
    assert ev["source"] == snap["source"] == source
    assert ev["bar"]["feed"] == ev["tail"]["feed"] == ev["volume"]["feed"] == "yfinance"
    assert ev["bar"]["start_et"] == "10:05" and ev["tail"]["start_et"] == "10:10"
    assert [call.kwargs["source"] for call in metrics._archive_intraday_bars.call_args_list] == [
        "alpaca_iex", "yfinance",
    ]
