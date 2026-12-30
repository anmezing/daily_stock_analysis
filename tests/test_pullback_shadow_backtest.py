"""Offline pullback audit: synthetic ledger rows and temporary, per-source CSVs only."""

import csv
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from src.core import us_intraday_metrics as metrics
from src.services import intraday_signal_backtest as bt


DAY = "2026-12-29"
PRIOR = [(t, 99, 101, 98, 100, 100) for t in ("11:50", "11:55", "12:00")]
FORMATION = ("12:05", 99, 101, 98, 100, 9)
REVISED = ("12:05", 100, 102, 99, 99.2, 51)
TAIL = ("12:10", 100, 102, 99, 99.2, 500)
FILL = ("12:15", 100, 106, 99, 105, 100)


def _archive(root, rows, source="alpaca_iex"):
    folder = root / DAY
    folder.mkdir(exist_ok=True)
    path = folder / f"XYZ.{source}.csv"
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["ts_et", "open", "high", "low", "close", "volume"])
        writer.writerows([f"{DAY} {t}", *values] for t, *values in rows)
    return path


def _evidence():
    return {
        "version": 1, "source": "alpaca_iex", "asof_et": f"{DAY}T12:11:00-05:00",
        "bar": dict(start_et="12:05", open=99, high=101, low=98, close=100, volume=9, feed="iex",
                    pattern="solid_bull", clv=0.67, body_ratio=1 / 3, bullish_reversal=True),
        "tail": dict(start_et="12:10", partial=True, feed="iex"),
        "volume": dict(current=9, peers=[100, 100, 100], ratio=0.09),
        "indicators": dict(rvol=0.55, macd_state="converging_up"),
    }


def _row(event="a", stage="candidate", *, sent=True, candidate=False, **overrides):
    details = dict(shown_stop=98, shown_target=105, timing_basis="decision", timing_clock="round_call",
                   actionable=not candidate, regular_last_time_et="12:10", tail_bar_is_partial=True)
    if stage is not None:
        details.update(pullback_evidence=_evidence(),
                       pullback_shadow=dict(version=1, stage=stage, reasons=["synthetic"]))
    details.update(overrides)
    return SimpleNamespace(event_id=event, trading_day=DAY, symbol="XYZ", kind="pullback_buy",
                           triggered_at_utc=datetime(2026, 12, 29, 17, 11, 49),
                           record_only=candidate, sent_with_keyboard=sent and not candidate,
                           details_json=json.dumps(details))


def _backtest(root, *rows):
    return bt.backtest_events(bt.collect_events(rows), archive_dir=str(root), cost=0)


def test_exact_bar_per_source_without_tail_or_execution_leakage(tmp_path, monkeypatch):
    _archive(tmp_path, [*PRIOR, REVISED, FORMATION, TAIL])
    _archive(tmp_path, [*PRIOR, REVISED, TAIL, FILL], "yfinance")
    original = metrics.analyze_us_intraday_bars
    calls = []

    def capture(frame, *, now_et):
        calls.append((frame.index[-1].strftime("%H:%M"), now_et.strftime("%H:%M"), len(frame)))
        return original(frame, now_et=now_et)

    monkeypatch.setattr(metrics, "analyze_us_intraday_bars", capture)
    result, = _backtest(tmp_path, _row(stage="observe", sent=False), _row(dispatch_latency_s=2))
    assert calls == [("12:05", "12:10", 4)] * 2
    assert result["attempts"] == 2 and result["pullback_shadow"]["stage"] == "candidate"
    assert result["pullback_evidence"] == _evidence()
    checks = result["pullback_check"]["by_source"]
    assert checks["alpaca_iex"]["status"] == "match"
    assert checks["alpaca_iex"]["volume_ratio"] == 0.09
    assert checks["yfinance"]["pattern"] == "shooting_star"
    assert checks["yfinance"]["volume_ratio"] == 0.51
    assert checks["yfinance"]["pattern_match"] is checks["yfinance"]["ohlc_match"] is False
    assert result["execution_archive_source"] == "yfinance"
    assert (result["entry_time"], result["net_return_pct"]) == ("12:15", 5)
    assert "same_feed" not in checks["alpaca_iex"]


def test_shape_and_prices_independent_even_without_levels(tmp_path):
    _archive(tmp_path, [*PRIOR, ("12:05", 99, 101, 98, 100.01, 9), TAIL, FILL])
    result, = _backtest(tmp_path, _row(shown_target=None))
    assert result["status"] == "missing_levels"
    check = result["pullback_check"]["by_source"]["alpaca_iex"]
    assert check["pattern_match"] and not check["ohlc_match"]
    assert check["status"] == "mismatch"


@pytest.mark.parametrize("rows,reason", [
    (PRIOR, "missing_bar"),
    ([*PRIOR[:-1], FORMATION], "missing_previous_bar"),
    ([*PRIOR, ("12:05", 99, 99.5, 98, 100, 9)], "invalid_ohlc"),
    ([*PRIOR[:-1], ("12:00", 99, 99.5, 98, 100, 9), FORMATION], "invalid_previous_bar"),
])
def test_gaps_and_invalid_bars_cannot_prove_a_pattern(tmp_path, rows, reason):
    _archive(tmp_path, [*rows, TAIL, FILL])
    result, = _backtest(tmp_path, _row())
    assert result["pullback_check"]["status"] == "unverifiable"
    assert result["pullback_check"]["by_source"]["alpaca_iex"]["reason"] == reason
    assert result["status"] == "filled"


def test_ledger_and_snapshot_both_bound_replay_before_dispatch(tmp_path):
    _archive(tmp_path, [*PRIOR, FORMATION, TAIL, FILL])
    crossed = _evidence()
    crossed["asof_et"] = f"{DAY}T12:09:59-05:00"
    future = _evidence()
    future["bar"]["start_et"] = "12:10"
    future["tail"]["partial"] = False
    future["asof_et"] = f"{DAY}T12:15:01-05:00"
    a, b = _backtest(tmp_path, _row(pullback_evidence=crossed),
                     _row("b", pullback_evidence=future, dispatch_latency_s=210))
    for result in (a, b):
        assert result["pullback_check"]["reason"] == "not_completed"
        assert not result["pullback_check"]["by_source"]


def test_missing_fields_partial_tail_and_session_do_not_invent_evidence(tmp_path):
    _archive(tmp_path, [*PRIOR, FORMATION, TAIL, FILL])
    partial = _evidence()
    partial["tail"]["start_et"] = "12:05"
    missing = _evidence()
    missing["bar"]["close"] = None
    rows = [_row(str(i), pullback_evidence=evidence) for i, evidence in enumerate([
        partial, missing, dict(_evidence(), session_date="2026-12-28"), dict(_evidence(), asof_et=None),
    ])]
    results = _backtest(tmp_path, *rows)
    assert [r["pullback_check"]["reason"] for r in results] == [
        "partial_bar", "missing_ohlc", "session_mismatch", "missing_asof",
    ]
    assert all(r["net_return_pct"] == 5 for r in results)


def test_archive_not_required_for_recorded_stage(tmp_path):
    result, = _backtest(tmp_path, _row(stage="confirmed"))
    assert result["status"] == "data_insufficient"
    assert result["pullback_check"]["reason"] == "missing_archive"
    stats = bt.summarize([result])["_pullback_shadow"]["by_role_stage"]["executed/confirmed"]
    assert stats["events"] == 1 and stats["archive_checked"] == stats["usable_returns"] == 0
    assert stats["avg_net_return_pct"] is None


def test_legacy_missing_and_unusable_evidence_preserve_original_results(tmp_path, monkeypatch):
    _archive(tmp_path, [*PRIOR, FORMATION, TAIL, FILL])
    monkeypatch.setattr(metrics, "analyze_us_intraday_bars", lambda *a, **kw: 1 / 0)
    results = _backtest(tmp_path, _row(sent=False), _row(stage=None),
                        _row("b", pullback_shadow={"version": 2, "stage": "confirmed"},
                             pullback_evidence={"version": 1, "bar": [], "volume": "bad"}),
                        _row("c", "unknown"))
    assert results[0]["pullback_evidence"] is results[0]["pullback_shadow"] is None
    assert all(r["pullback_check"]["status"] == "unverifiable" for r in results)
    assert results[-1]["pullback_check"]["by_source"]["alpaca_iex"]["reason"] == "replay_failed"
    summary = bt.summarize(results)
    assert summary["pullback_buy/close/executed"]["avg_net_return_pct"] == 5
    stats = summary["_pullback_shadow"]
    assert (stats["stage_missing"], stats["stage_unknown"]) == (2, 1)
    assert stats["delivered_confirmed_only"]["compared"] == 0
    assert stats["delivered_confirmed_only"]["gain_missed_pts"] is None
    assert "不可核验" in "\n".join(bt._pullback_markdown(stats, results))


def test_empty_delivered_details_never_inherit_failed_attempt(tmp_path):
    _archive(tmp_path, [*PRIOR, FORMATION, TAIL, FILL])
    delivered = _row()
    delivered.details_json = "{}"
    delivered.buttons_mode = "entry_buy"
    result, = _backtest(tmp_path, _row(sent=False, dispatch_latency_s=2), delivered)
    assert result["attempts"] == 2 and result["role"] == "executed"
    assert result["status"] == "missing_levels" and result["timing_uncertain"]
    assert result["dispatch_latency_s"] is result["pullback_evidence"] is result["pullback_shadow"] is None


def test_replay_denominator_excludes_impossible_bars_without_losing_returns(tmp_path):
    _archive(tmp_path, [*PRIOR, FORMATION, TAIL, FILL])
    bad = _evidence()
    bad["bar"]["high"] = 99.5  # below the close
    future = dict(_evidence(), asof_et=f"{DAY}T12:12:00-05:00")
    results = _backtest(tmp_path, _row("a", pullback_evidence=bad), _row("b", pullback_evidence=future),
                        _row("c", pullback_evidence=None), _row("d"))
    assert [r["pullback_check"]["status"] for r in results] == ["unverifiable"] * 3 + ["checked"]
    assert results[1]["pullback_check"]["reason"] == "snapshot_after_decision"
    summary = bt.summarize(results)["_pullback_shadow"]["by_role_stage"]["executed/candidate"]
    assert summary["archive_checked"] == 1 and summary["evidence_missing"] == 2
    assert summary["events"] == summary["usable_returns"] == 4


def test_stage_comparison_keeps_only_known_delivered_decidable_and_verified(tmp_path):
    _archive(tmp_path, [*PRIOR, FORMATION, TAIL, FILL])
    results = _backtest(
        tmp_path, _row("a", "confirmed"), _row("b", "observe", shown_stop=99, shown_target=110),
        _row("c", "candidate"), _row("d", "candidate", candidate=True), _row("e", "candidate", sent=False),
        _row("f", "candidate", timing_clock=None), _row("g", "candidate", shown_stop=99),
        _row("h", "candidate", shown_target=None), _row("i", "unknown"), _row("j", None),
        _row("k", "candidate", actionable=False),
    )
    summary = bt.summarize(results)
    assert summary["pullback_buy/close/executed"]["events"] == 8
    assert summary["_delivery"]["events"] == 10
    stats = summary["_pullback_shadow"]
    groups = stats["by_role_stage"]
    for role in ("candidate", "undelivered", "observe"):
        assert groups[f"{role}/candidate"]["avg_net_return_pct"] == 5
    active = groups["executed/candidate"]
    assert (active["events"], active["usable_returns"], active["excluded_returns"]) == (4, 1, 3)
    assert active["timing_uncertain"] == active["ambiguous"] == 1
    assert groups["executed/missing"]["evidence_missing"] == 1
    assert stats["delivered_confirmed_only"] == {
        "delivered": 8, "compared": 3, "excluded": 5, "kept": 1, "skipped": 2,
        "baseline_avg_net_return_pct": 3, "kept_avg_net_return_pct": 5,
        "losses_avoided": 1, "loss_avoided_pts": 1, "wins_missed": 1, "gain_missed_pts": 5,
    }


def test_readonly_cli_json_and_markdown(tmp_path, monkeypatch, capsys):
    from sqlalchemy import create_engine

    from src import config
    from src.storage import SentinelAlertLog

    db = tmp_path / "ledger.db"
    url = "sqlite:///" + db.as_posix()
    engine = create_engine(url)
    table = SentinelAlertLog.__table__
    table.create(engine)
    with engine.begin() as conn:
        conn.execute(table.insert(), [vars(_row()), vars(_row("legacy", None))])
    engine.dispose()
    path = _archive(tmp_path, [*PRIOR, REVISED, TAIL, FILL])
    prior = db.read_bytes(), path.read_bytes()
    monkeypatch.setattr(config, "setup_env", lambda: None)
    monkeypatch.setattr(config, "get_config", lambda: SimpleNamespace(get_db_url=lambda: url))
    args = ["--since", DAY, "--until", DAY, "--archive-dir", str(tmp_path)]
    capsys.readouterr()
    assert bt.run([*args, "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["summary"]["_pullback_shadow"]["stage_missing"] == 1
    assert payload["events"][0]["pullback_evidence"] == _evidence()
    assert bt.run([*args, "--format", "md"]) == 0
    report = capsys.readouterr().out
    for part in ("pullback_buy/close/executed", "非延后成交策略回测", "12:05", "alpaca_iex/iex",
                 "solid_bull", "0.09", "shooting_star", "OHLC不同", "executed/missing", "不可核验"):
        assert part in report
    assert prior == (db.read_bytes(), path.read_bytes())
