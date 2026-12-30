"""Offline live-rule probes. The small-body candle is synthetic, not a historical reconstruction."""

import json
from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from src.core import pullback_shadow
from src.core.us_intraday_metrics import analyze_us_intraday_bars
from src.services import intraday_sentinel_service as sentinel
from src.services import signal_ledger_service as ledger


NOW = datetime(2026, 12, 29, 12, 14, 35, tzinfo=ZoneInfo("America/New_York"))
DAY = NOW.date().isoformat()


def _plan(sym):
    if sym == "GOOGL":
        decision, trigger, low, high, stop, target = "buy", 291.2, 287.10, 288.50, 276.9, 299.5
    else:
        decision, trigger, low, high, stop, target = "hold", 1402.11, 1369.06, 1388.33, 1325.85, 1442.11
    return dict(decision_type=decision, playbook_mode="pullback_buy", breakout_buy=trigger,
                pullback_buy_low=low, pullback_buy_high=high, hard_stop=stop, take_profit_1=target)


def _config(min_rr=1.0):
    return SimpleNamespace(backtest_commission_bps=0, backtest_slippage_bps=5,
                           intraday_min_reward_risk=min_rr, max_risk_per_trade_usd=100)


def _legacy(sym):
    googl = sym == "GOOGL"
    return dict(
        status="ok", session_date=DAY, has_regular=True, regular_price=287.57 if googl else 1381.31,
        regular_high=290.4 if googl else 1395.42, regular_low=287.11 if googl else 1379.69,
        regular_last_time_et="10:35" if googl else "12:10", tail_bar_is_partial=not googl,
        intraday_vwap=288.44 if googl else 1385.23, above_intraday_vwap=False,
        ema20_5m=288.54 if googl else 1383.55, above_ema20_5m=False,
        intraday_rvol=0.63 if googl else 0.55, last_bar_vol_ratio_5m=0.71 if googl else 0.09,
        last_bar_is_green=True, last_bar_clv=0.75, last_bar_pattern_5m="solid_bull",
        last_bar_bullish_reversal=True, macd_5m_state="converging_up",
    )


def _evaluate(sym, snap, *, watch=None, broad_selloff=False):
    return sentinel.IntradaySentinelService()._evaluate_symbol(
        sym=sym, watch=watch or _plan(sym), snap=snap, pos={}, live_positions={}, config=_config(),
        state={"alerts_sent": {}, "anomaly_cooldowns": {}}, broad_selloff=broad_selloff,
        qqq_chg=-0.42, smh_chg=-1.55, anomaly_threshold=3, check_breaking_news=False,
        now_ts=NOW.timestamp(), now_et=NOW,
    )


@pytest.mark.parametrize("changes, expected", [
    ({}, (True, True)),
    (dict(last_bar_vol_ratio_5m=2.0), (True, True)),
    (dict(last_bar_vol_ratio_5m=None), (True, True)),
    (dict(intraday_rvol=1.36), (True, False)),
    (dict(macd_5m_state="stabilizing"), (True, False)),
    (dict(last_bar_clv=0.59), (True, False)),
    (dict(last_bar_is_green=False, last_bar_pattern_5m="shooting_star",
          last_bar_bullish_reversal=False, last_bar_clv=0.10), (False, False)),
])
def test_existing_support_rules_with_legacy_snapshots(changes, expected):
    for sym, fires, rr, path in zip(("GOOGL", "ASML"), expected, (1.06, 1.05),
                                    ("support_standard", "hold_macd_low_volume_turn")):
        snap = {**_legacy(sym), **changes}
        events = _evaluate(sym, snap)
        if not fires:
            assert events == []
            continue
        event, = events
        details = event["details"]
        assert (event["kind"], event["buttons_mode"], details["actionable"]) == ("pullback_buy", "entry_buy", True)
        assert (details["setup"], details["pullback_path"], details["reward_risk"]) == ("support_stabilized", path, rr)
        assert details["pullback_evidence"] is None
        assert details["pullback_shadow"]["stage"] == "unknown"
        msg = event["message"]
        assert "低于 VWAP" in msg and "低于 5m EMA20" in msg and "可按低吸计划试仓" in msg
        assert all(word not in msg for word in ("企稳", "共振", "止跌", "反转", "_"))
        if not changes:
            assert "5m MACD 负柱收缩（尚未金叉）" in msg
            assert f"同刻量比 {snap['intraday_rvol']:.2f}x" in msg
            assert f"单棒量比 {snap['last_bar_vol_ratio_5m']:.2f}x" in msg


def _parsed_snapshot(candle=(1381.33, 1381.48, 1381.12, 1381.34, 90)):
    # Use the actual parser for the completed candle, its five peers and a separate live tail.
    rows = [(1382, 1383, 1381, 1382, 1000)] * 5 + [
        candle,
        (1381.30, 1381.40, 1381.20, 1381.31, 50),
    ]
    df = pd.DataFrame(rows, columns=["Open", "High", "Low", "Close", "Volume"],
                      index=pd.date_range(f"{DAY} 11:40", periods=len(rows), freq="5min", tz=NOW.tzinfo))
    snap = analyze_us_intraday_bars(df, now_et=NOW, source="synthetic")
    # Supply controlled indicators that require longer history than this fixture.
    snap.update(macd_5m_state="converging_up", ema20_5m=1383.55, above_ema20_5m=False, intraday_rvol=0.55)
    snap["pullback_evidence"]["indicators"].update(macd_state="converging_up", ema20=1383.55, rvol=0.55)
    return snap


def test_completed_candle_changes_live_verdict_with_same_partial_tail():
    small = _parsed_snapshot()
    weak = _parsed_snapshot((1382.27, 1384.00, 1381.06, 1381.34, 510))
    assert weak["pullback_evidence"]["tail"] == small["pullback_evidence"]["tail"]
    assert weak["last_bar_pattern_5m"] == "shooting_star"
    assert _evaluate("ASML", weak) == []
    event, = _evaluate("ASML", small)
    assert event["kind"] == "pullback_buy" and event["details"]["actionable"] is True


@pytest.mark.parametrize("macd,rvol,path", [
    ("converging_up", 0.55, "hold_macd_anchor"),
    (None, 1.0, "hold_anchor_rvol_no_macd"),
])
def test_hold_anchor_and_missing_macd_fallback(macd, rvol, path):
    snap = dict(_legacy("ASML"), above_ema20_5m=True, ema20_5m=1380, macd_5m_state=macd, intraday_rvol=rvol)
    event, = _evaluate("ASML", snap)
    assert event["details"]["pullback_path"] == path
    assert _evaluate("ASML", dict(snap, macd_5m_state=None, intraday_rvol=0.99)) == []


def test_live_risk_guards_take_precedence(monkeypatch):
    shadow = Mock()
    monkeypatch.setattr(pullback_shadow, "evaluate_pullback_shadow", shadow)
    snap = _parsed_snapshot()
    assert _evaluate("ASML", snap, broad_selloff=True) == []
    guarded = dict(_plan("ASML"), entry_guard={"kind": "gap_fade", "registered_day": DAY})
    assert _evaluate("ASML", snap, watch=guarded) == []
    assert _evaluate("ASML", dict(snap, live_bar_is_red=True, live_bar_clv=0.1)) == []
    shadow.assert_not_called()


def _sweep(tmp_path, monkeypatch, snap, *, reject=False, reclaim=False, delay=36):
    cfg = _config(1.1 if reject else 1.0)
    cfg.stock_list = ["ASML", "GOOGL"]
    tracker, fetcher = Mock(), Mock()
    tracker.list_positions.return_value = {}
    tracker.get_position.return_value = {}
    fetcher.get_us_macro_and_index_context.return_value = {}
    clock = NOW.timestamp()

    def quote(sym):
        nonlocal clock
        clock += 2 if sym == "ASML" else delay
        return snap if sym == "ASML" else {}

    fetcher.get_us_extended_session.side_effect = quote
    service = sentinel.IntradaySentinelService(state_path=str(tmp_path / "state.json"),
                                               position_tracker=tracker, fetcher_manager=fetcher)
    state = service._load_state(DAY)
    watch = state["watches"]["ASML"] = _plan("ASML")
    if reclaim:
        watch["pullback_buy_high"] = 1381.1
        snap.update(above_intraday_vwap=True, intraday_vwap=1381, above_ema20_5m=True, ema20_5m=1381, intraday_rvol=1)
        snap["pullback_evidence"]["indicators"].update(vwap=1381, ema20=1381, rvol=1, above_vwap=True, above_ema20=True)
    service._save_state(state)
    service._last_news_sweep_ts = clock
    monkeypatch.setattr(sentinel, "time", SimpleNamespace(time=lambda: clock))
    monkeypatch.setattr(sentinel, "get_config", lambda: cfg)
    monkeypatch.setattr(sentinel, "_is_us_regular_open_now", lambda now: True)
    dispatch, record = Mock(), Mock()
    monkeypatch.setattr(service, "_dispatch_alert", dispatch)
    monkeypatch.setattr(ledger, "record_sentinel_alerts", record)
    sent = service.check_once(now_et=NOW)
    assert service.check_once(now_et=NOW) == []  # per-day dedupe, including rejected candidates
    record.assert_called_once()
    event, = record.call_args.args[0]
    if reject:
        dispatch.assert_not_called()
        assert sent == [] and event["record_only"] and event["inline_keyboard"] == []
        assert event["sub_kind"] == "rejected_reward_risk"
    else:
        dispatch.assert_called_once_with(event)
        assert sent == [event]
        eid = event["event_id"]
        assert [b["callback_data"] for row in event["inline_keyboard"] for b in row] == [
            f"pos:buy:ASML:1381.31:{eid}", f"pos:askbuy:ASML:{eid}", "pos:analyze:ASML",
        ]
    row = ledger.build_row(event)
    return row, json.loads(row["details_json"])


@pytest.mark.parametrize("reject", [False, True])
@pytest.mark.parametrize("reclaim", [False, True])
def test_evidence_shadow_and_crossed_close_survive_ledger(tmp_path, monkeypatch, reject, reclaim):
    snap = _parsed_snapshot()
    row, details = _sweep(tmp_path, monkeypatch, snap, reject=reject, reclaim=reclaim)
    setup = "dip_reclaim" if reclaim else "support_stabilized"
    assert details["setup"] == setup and details["actionable"] is not reject
    assert details["pullback_path"] == ("dip_reclaim" if reclaim else "hold_macd_low_volume_turn")
    assert (details["shown_stop"], details["shown_target"], details["reward_risk"]) == (1325.85, 1442.11, 1.05)
    evidence = details["pullback_evidence"]
    assert evidence == snap["pullback_evidence"]
    assert evidence["bar"]["start_et"] == "12:05" and evidence["bar"]["pattern"] == "solid_bull"
    assert evidence["tail"]["start_et"] == "12:10" and evidence["tail"]["partial"] is True
    assert evidence["volume"]["peers"] == [1000] * 5 and evidence["volume"]["ratio"] == 0.09
    assert details["pullback_shadow"] == pullback_shadow.evaluate_pullback_shadow(snap, price=1381.31, setup=setup)
    assert details["pullback_shadow"]["stage"] == "observe"
    assert details["round_started_et"] == NOW.isoformat()
    assert details["quote_fetched_et"] == f"{DAY}T12:14:37-05:00"
    assert details["decided_et"] == f"{DAY}T12:15:13-05:00"
    assert row["triggered_at_utc"] == datetime(2026, 12, 29, 17, 15, 13)
    assert details["timing_clock"] == "round_call" and details["quote_age_min"] == 5
    assert details["partial_tail_crossed_close"] is True and details["tail_bar_is_partial"] is True
    if not reject:
        assert "实体占全幅 2.8%" in row["message"] and "不作买入条件" in row["message"]
        assert "可按低吸计划试仓" in row["message"]


def test_shadow_error_is_isolated_and_dispatch_still_runs(tmp_path, monkeypatch):
    snap = _parsed_snapshot()
    original = deepcopy(snap["pullback_evidence"])

    def broken(snapshot, **kwargs):
        snapshot["pullback_evidence"].clear()
        raise RuntimeError("experimental failure")

    monkeypatch.setattr(pullback_shadow, "evaluate_pullback_shadow", broken)
    _, details = _sweep(tmp_path, monkeypatch, snap, delay=0)
    assert details["pullback_shadow"] == {"version": 1, "stage": "unknown", "reasons": ["shadow_error"]}
    assert details["pullback_evidence"] == snap["pullback_evidence"] == original
    assert details["partial_tail_crossed_close"] is False


@pytest.mark.parametrize("partial", [True, False])
def test_legacy_snapshot_still_dispatches_at_close(tmp_path, monkeypatch, partial):
    snap = dict(_legacy("ASML"), tail_bar_is_partial=partial, regular_last_time_et="12:10" if partial else "12:05")
    _, details = _sweep(tmp_path, monkeypatch, snap, delay=23)
    assert details["pullback_evidence"] is None and details["pullback_shadow"]["stage"] == "unknown"
    assert details["partial_tail_crossed_close"] is partial


def test_incomplete_measurements_and_invalid_shadow_do_not_block(tmp_path, monkeypatch):
    snap = dict(_legacy("ASML"), pullback_evidence={"version": 1, "bar": None}, tail_bar_is_partial=None)
    monkeypatch.setattr(pullback_shadow, "evaluate_pullback_shadow", lambda *args, **kw: {"stage": "confirmed"})
    row, details = _sweep(tmp_path, monkeypatch, snap)
    assert details["pullback_evidence"] == snap["pullback_evidence"]
    assert details["pullback_shadow"]["stage"] == "unknown"
    assert details["partial_tail_crossed_close"] is None
    assert "实体占全幅" not in row["message"]


def test_off_grid_tail_uses_the_parsers_bucket_close():
    frame = pd.DataFrame(
        [(100, 101, 99, 100, 10)], columns=["Open", "High", "Low", "Close", "Volume"],
        index=[NOW.replace(second=0)],
    )
    snap = analyze_us_intraday_bars(frame, now_et=NOW)
    assert snap["pullback_evidence"]["tail"]["end_et"] == "12:15"
    assert sentinel._partial_tail_crossed_close(snap, NOW) is False
    assert sentinel._partial_tail_crossed_close(snap, NOW.replace(minute=15, second=0)) is True


@pytest.mark.parametrize("reclaim", [False, True])
@pytest.mark.parametrize("reject", [False, True])
def test_live_bars_through_delivery_ledger_and_readonly_replay(tmp_path, monkeypatch, capsys, reclaim, reject):
    """Only external inputs are simulated. Use the real cache, archive, dispatcher and SQLite writer."""
    from data_provider.base import DataFetcherManager
    from src import config, storage
    from src.core import us_intraday_metrics as metrics, us_market_intelligence as intelligence
    from src.services import intraday_signal_backtest as bt

    db = tmp_path / "ledger.db"
    cfg = _config(1.1 if reject else 1.0)
    cfg.stock_list = ["ASML"]
    cfg.get_db_url = lambda: "sqlite:///" + db.as_posix()
    monkeypatch.setattr(config, "setup_env", lambda: None)
    for module in (config, sentinel, storage):
        monkeypatch.setattr(module, "get_config", lambda: cfg)
    monkeypatch.setattr(storage.DatabaseManager, "_instance", None)
    monkeypatch.setenv("INTRADAY_BAR_ARCHIVE_DIR", str(tmp_path))
    monkeypatch.setattr(metrics, "_EXTENDED_CACHE", {})
    monkeypatch.setattr(metrics, "_YF_COOLDOWN_UNTIL", float("inf"))
    clock = NOW - timedelta(minutes=2)
    for module in (metrics, sentinel):
        monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: clock.timestamp()))
    monkeypatch.setattr(metrics, "datetime", Mock(now=lambda tz: clock))
    monkeypatch.setattr(intelligence, "has_alpaca_credentials", lambda: True)
    # Two prior sessions provide real EMA, MACD and same-time SIP baselines.
    columns = ["Open", "High", "Low", "Close", "Volume", "_is_sip", "_iex_vol"]
    frames = [
        pd.DataFrame([[1380., 1380.5, 1379., 1380., 5000, True, 1000]] * 33, columns=columns,
                     index=pd.date_range(f"{day} 09:30", periods=33, freq="5min", tz=NOW.tzinfo))
        for day in ("2026-12-23", "2026-12-28", DAY)
    ]
    bars = pd.concat(frames)
    bars.iloc[-2] = [1380, 1381.5, 1379.9, 1381.34, 90, False, 90]
    bars.iloc[-1] = [1381.30, 1381.4, 1381.2, 1381.31, 50, False, 50]
    monkeypatch.setattr(intelligence, "fetch_alpaca_5m_bars", lambda sym: bars)
    fetcher = DataFetcherManager(fetchers=[Mock(priority=1)])
    monkeypatch.setattr(fetcher, "get_us_macro_and_index_context", lambda: {})
    tracker, notifier = Mock(), Mock()
    tracker.list_positions.return_value = tracker.get_position.return_value = {}
    notifier.send_telegram_with_keyboard.side_effect = [False, True]
    notifier.send.return_value = False
    service = sentinel.IntradaySentinelService(
        state_path=str(tmp_path / "state.json"), position_tracker=tracker, fetcher_manager=fetcher, notifier=notifier,
    )
    state = service._load_state(DAY)
    watch = state["watches"]["ASML"] = _plan("ASML")
    if reclaim:
        watch["pullback_buy_high"] = 1381.1
    service._save_state(state)
    service._last_news_sweep_ts = clock.timestamp()
    first = service.check_once(now_et=clock)
    clock = NOW  # past cache TTL, still the same live tail
    bars.iloc[-2, [4, 6]] = 1200
    second = service.check_once(now_et=clock)
    assert service.check_once(now_et=clock) == []
    if reject:
        assert first == second == []
        notifier.send_telegram_with_keyboard.assert_not_called()
        notifier.send.assert_not_called()
    else:
        assert first[0]["retry_scheduled"] and second[0]["sent_with_keyboard"]
        assert first[0]["event_id"] == second[0]["event_id"] and second[0]["attempt"] == 2
        assert first[0]["details"]["pullback_shadow"]["stage"] == "observe"
        assert notifier.send_telegram_with_keyboard.call_count == 2 and notifier.send.call_count == 1
    storage.DatabaseManager.reset_instance()

    # A later archive revision changes the formation, never the original shadow stage.
    bars.iloc[-2] = [1382.27, 1384, 1381.06, 1381.34, 510, False, 510]
    bars.loc[clock.replace(minute=15, second=0)] = [1382, 1445, 1380, 1443, 1000, False, 1000]
    metrics._archive_intraday_bars("ASML", bars, source="alpaca_iex", now_et=clock.replace(minute=21))
    archive = tmp_path / DAY / "ASML.alpaca_iex.csv"
    before = db.read_bytes(), archive.read_bytes()
    capsys.readouterr()
    assert bt.run(["--since", DAY, "--until", DAY, "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert before == (db.read_bytes(), archive.read_bytes())
    event, = payload["events"]
    assert event["setup"] == ("dip_reclaim" if reclaim else "support_stabilized")
    assert event["role"] == ("candidate" if reject else "executed")
    assert event["attempts"] == (1 if reject else 2)
    ev = event["pullback_evidence"]
    assert ev["source"] == "alpaca_iex" and ev["bar"]["feed"] == "iex"
    assert ev["indicators"]["rvol_basis"]["feed"] == "sip"
    assert ev["bar"]["start_et"] == "12:05" and ev["tail"]["start_et"] == "12:10" and ev["tail"]["partial"]
    assert ev["volume"]["ratio"] == (0.09 if reject else 1.2)
    assert event["pullback_shadow"]["stage"] == ("observe" if reject else "confirmed")
    check = event["pullback_check"]["by_source"]["alpaca_iex"]
    assert check["status"] == "mismatch" and check["pattern"] == "shooting_star"
    assert event["entry_time"] == "12:15"
    comparison = payload["summary"]["_pullback_shadow"]["delivered_confirmed_only"]
    assert comparison["compared"] == comparison["kept"] == (0 if reject else 1)
