"""Route shared Render cron ticks without collecting at extra cron intersections."""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from stockpredict.calendar import is_session


def scheduled_phase(now):
    local = now.astimezone(ZoneInfo("Asia/Taipei"))
    if not is_session(local.date()):
        return None
    # Allow delayed container startup while retaining the 09:00 capture gate. The
    # 07:xx ticks spread ADR attempts out so one Yahoo rate limit cannot cover them all.
    if local.hour in (7, 8) and local.minute >= 10:
        return "preopen"
    if local.hour in (15, 17, 21) and 30 <= local.minute < 50:
        return "close"
    # 09:50 follows the 08:50 pre-open grace (09:35); 17:50 follows the 17:30
    # close retry. The GitHub monitor stays as an off-Render backup.
    if local.hour in (9, 17) and local.minute >= 50:
        return "monitor"
    return None


def run_monitor():
    """Read health straight from the database; a sleeping web service cannot mask it."""
    import json

    from stockpredict.monitoring import alerts_failed
    from stockpredict.scoreboard import scoreboard_health

    report = scoreboard_health()
    if not isinstance(report, dict) or report.get("status") != "ready":
        print("Scoreboard monitoring is not available; check database configuration")
        return 1
    alerts = report["alerts"]
    print(json.dumps(alerts, ensure_ascii=False, default=str))
    if alerts_failed(alerts):
        print("Scoreboard collection or closing-price deadline missed; inspect dashboard")
        return 1
    return 0


def main():
    import json

    from stockpredict.monitoring import adr_transient_only, collection_failures
    from stockpredict.scoreboard import run_job

    phase = scheduled_phase(datetime.now(timezone.utc))
    if phase is None:
        print("No collection scheduled for this tick; exiting without upstream requests.")
        return 0
    if phase == "monitor":
        print("Starting scheduled health check", flush=True)
        return run_monitor()
    print(f"Starting scheduled {phase} collection", flush=True)
    checks = run_job(phase=phase)
    print(json.dumps(checks, ensure_ascii=False))
    failed = set(collection_failures(checks))
    # Taiwan is archived and only the ADR provider was briefly limited: the next
    # tick retries, and the 09:50 health check still alerts if it never recovers.
    deferred = {c["symbol"] for c in checks if c["symbol"] in failed and adr_transient_only(c)}
    if deferred:
        print(
            "WARNING: ADR source temporarily unavailable for "
            + ", ".join(sorted(deferred))
            + "; Taiwan forecasts saved, ADR will be retried next tick",
            flush=True,
        )
    return 1 if failed - deferred else 0


if __name__ == "__main__":
    raise SystemExit(main())
