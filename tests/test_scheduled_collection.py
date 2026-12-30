from datetime import datetime

import pytest

from stockpredict.scheduled_collection import scheduled_phase


@pytest.mark.parametrize("minute", [10, 30, 50])
def test_preopen_ticks(minute):
    now = datetime.fromisoformat(f"2026-11-11T00:{minute}:00+00:00")
    assert scheduled_phase(now) == "preopen"


@pytest.mark.parametrize("minute", [10, 30, 50])
def test_early_preopen_ticks_use_the_taipei_weekday(minute):
    def phase(day):
        return scheduled_phase(datetime.fromisoformat(f"{day}T23:{minute}:00+00:00"))

    assert phase("2026-11-10") == "preopen"  # Wednesday 07:xx in Taipei
    assert phase("2026-11-08") == "preopen"  # UTC Sunday is Monday in Taipei
    assert phase("2026-11-13") is None  # UTC Friday is Saturday in Taipei


def test_sunday_ticks_added_by_the_weekday_range_stay_idle():
    for hour in (0, 1, 7, 9, 13):
        for minute in (10, 30, 50):
            now = datetime.fromisoformat(f"2026-11-08T{hour:02}:{minute}:00+00:00")
            assert scheduled_phase(now) is None


@pytest.mark.parametrize("hour", [7, 9, 13])
def test_afternoon_intersections(hour):
    for minute in (10, 30, 50):
        now = datetime.fromisoformat(f"2026-11-11T{hour:02}:{minute}:00+00:00")
        expected = "close" if minute == 30 else None
        if hour == 9 and minute == 50:
            expected = "monitor"  # Taipei 17:50, after the 17:30 close retry
        assert scheduled_phase(now) == expected


def test_monitor_ticks_follow_preopen_grace_and_close_retry():
    # UTC 01:xx is Taipei 09:xx; only 09:50 is after the 08:50 slot's 45-minute grace.
    for minute, expected in ((10, None), (30, None), (50, "monitor")):
        now = datetime.fromisoformat(f"2026-11-11T01:{minute}:00+00:00")
        assert scheduled_phase(now) == expected
    assert scheduled_phase(datetime.fromisoformat("2026-11-11T09:52:00+00:00")) == "monitor"
    assert scheduled_phase(datetime.fromisoformat("2026-11-14T01:50:00+00:00")) is None


@pytest.mark.parametrize(
    ("report", "code"),
    [
        ({"status": "ready", "alerts": []}, 0),
        ({"status": "ready", "alerts": [{"code": "x", "severity": "warning"}]}, 0),
        ({"status": "ready", "alerts": [{"code": "no_checks", "severity": "warning"}]}, 1),
        ({"status": "ready", "alerts": [{"code": "source_x", "severity": "critical"}]}, 1),
        ("storage-unavailable-response", 1),
    ],
)
def test_monitor_tick_reads_health_without_collecting(monkeypatch, report, code):
    from stockpredict import scheduled_collection, scoreboard

    monkeypatch.setattr(scheduled_collection, "scheduled_phase", lambda now: "monitor")
    monkeypatch.setattr(scoreboard, "scoreboard_health", lambda: report)
    monkeypatch.setattr(
        scoreboard, "run_job", lambda **kw: pytest.fail("A monitor tick must not collect")
    )
    assert scheduled_collection.main() == code


def test_weekend_holiday_and_late_tick_do_not_capture():
    for value in (
        "2026-11-14T00:10:00+00:00",
        "2026-01-01T00:30:00+00:00",
        "2026-11-11T01:10:00+00:00",
    ):
        assert scheduled_phase(datetime.fromisoformat(value)) is None


def test_delayed_startup_keeps_collection_in_its_window():
    assert scheduled_phase(datetime.fromisoformat("2026-11-11T00:13:00+00:00")) == "preopen"
    assert scheduled_phase(datetime.fromisoformat("2026-11-11T07:34:00+00:00")) == "close"


def test_idle_tick_does_not_connect_or_download(monkeypatch):
    from stockpredict import scheduled_collection, scoreboard

    monkeypatch.setattr(scheduled_collection, "scheduled_phase", lambda now: None)

    def forbidden(**kwargs):
        pytest.fail("An idle tick must not run collection")

    monkeypatch.setattr(scoreboard, "run_job", forbidden)
    assert scheduled_collection.main() == 0


@pytest.mark.parametrize("failed", [False, True])
def test_collection_failure_propagates_to_exit_status(monkeypatch, failed):
    from stockpredict import scheduled_collection, scoreboard

    monkeypatch.setattr(scheduled_collection, "scheduled_phase", lambda now: "close")

    def run_job(*, phase):
        assert phase == "close"
        return [{"symbol": "2303.TW", "status": "unavailable" if failed else "current"}]

    monkeypatch.setattr(scoreboard, "run_job", run_job)
    assert scheduled_collection.main() == int(failed)


@pytest.mark.parametrize(
    ("check", "code"),
    [
        ({"status": "current", "taiwan": "saved", "adr": "us_rate_limited"}, 0),
        ({"status": "current", "taiwan": "already_saved", "adr": "us_connection_failed"}, 0),
        ({"status": "current", "taiwan": "source_unavailable", "adr": "us_rate_limited"}, 1),
        ({"status": "current", "taiwan": "saved", "adr": "invalid_factor_data"}, 1),
        ({"status": "unavailable", "reason": "us_rate_limited"}, 1),
        ({"status": "current", "taiwan": "saved", "preopen_missing": True}, 1),
    ],
)
def test_transient_adr_only_failure_does_not_fail_the_tick(monkeypatch, check, code):
    from stockpredict import scheduled_collection, scoreboard

    monkeypatch.setattr(scheduled_collection, "scheduled_phase", lambda now: "preopen")
    monkeypatch.setattr(scoreboard, "run_job", lambda *, phase: [{"symbol": "2303.TW", **check}])
    assert scheduled_collection.main() == code
