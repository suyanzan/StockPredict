"""The scheduled job must never publish partial, stale, or unfinished closes."""

import hashlib
import json
import os
import re
import subprocess
import sys
from copy import deepcopy
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

import stockpredict.refresh_market_data as refresh_job
from stockpredict.data import DataSourceError, parse_csv

NOW = datetime.fromisoformat("2026-10-30T16:30:00-04:00")


def observations(end=date(2026, 10, 30)):
    days = []
    day = end
    while len(days) < 70:
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    return [
        {"date": day.isoformat(), "close": 100.0 + index / 10}
        for index, day in enumerate(reversed(days))
    ]


def fake_provider(monkeypatch, *, end=date(2026, 10, 30), metadata=None):
    calls, sleeps = [], []
    points = observations(end)

    def fetch(symbol, **_):
        calls.append(symbol)
        return deepcopy(points), {
            "currency": "USD",
            "exchange_timezone": "America/New_York",
            **(metadata or {}),
        }

    monkeypatch.setattr(refresh_job, "yahoo_data", fetch)
    monkeypatch.setattr(refresh_job, "_sleep", sleeps.append)
    return calls, sleeps


def tree_bytes(root):
    return {
        str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()
    }


@pytest.mark.parametrize(
    ("text", "status"),
    [
        ("2026-10-30T16:14:59-04:00", "waiting"),
        ("2026-12-04T20:30:00+00:00", "waiting"),  # 15:30 NY in standard time.
        ("2026-10-31T17:00:00-04:00", "no_session"),
        ("2026-11-01T17:00:00-05:00", "no_session"),
    ],
)
def test_before_close_or_weekend_never_fetches_or_mutates_files(
    monkeypatch, tmp_path, text, status
):
    monkeypatch.setattr(
        refresh_job, "yahoo_data", lambda *_, **__: pytest.fail("Unexpected request")
    )
    output = tmp_path / "not-created"
    result = refresh_job.refresh(output, now=datetime.fromisoformat(text))
    assert result["status"] == status
    assert not output.exists()


def test_complete_snapshot_has_exact_dates_hashes_and_immutable_paths(monkeypatch, tmp_path):
    calls, sleeps = fake_provider(monkeypatch)
    result = refresh_job.refresh(tmp_path, now=NOW)
    assert result["status"] == "updated"
    assert calls == list(refresh_job.SYMBOLS)
    assert sleeps == [3.0] * 4
    manifest = json.loads((tmp_path / "manifest.json").read_bytes())
    assert manifest["session_date"] == "2026-10-30"
    assert manifest["generated_at"] == "2026-10-30T20:30:00+00:00"
    assert manifest["source"] == refresh_job.SOURCE
    assert set(manifest["files"]) == set(refresh_job.SYMBOLS)
    assert re.fullmatch(r"2026-10-30-[a-f0-9]{16}", manifest["snapshot_id"])
    contents = {}
    for symbol, record in manifest["files"].items():
        assert record["path"] == f"snapshots/{manifest['snapshot_id']}/{symbol}.csv"
        raw = (tmp_path / record["path"]).read_bytes()
        assert raw.startswith(b"Date,Close\n") and b"\r" not in raw
        assert hashlib.sha256(raw).hexdigest() == record["sha256"]
        parsed = parse_csv(raw.decode())
        assert len(parsed) == record["rows"] == 70
        assert parsed[-1]["date"] == record["last_date"] == "2026-10-30"
        assert parsed[0]["date"] == record["first_date"]
        contents[symbol] = raw
    digest = hashlib.sha256()
    for symbol in refresh_job.SYMBOLS:
        digest.update((symbol + "\n").encode())
        digest.update(contents[symbol])
    assert manifest["snapshot_id"] == "2026-10-30-" + digest.hexdigest()[:16]


def test_intact_current_snapshot_skips_second_cron_without_requests(monkeypatch, tmp_path):
    fake_provider(monkeypatch)
    first = refresh_job.refresh(tmp_path, now=NOW)
    before = tree_bytes(tmp_path)
    monkeypatch.setattr(
        refresh_job, "yahoo_data", lambda *_, **__: pytest.fail("Duplicate request")
    )
    monkeypatch.setattr(refresh_job, "_sleep", lambda _: pytest.fail("Unexpected pacing"))
    result = refresh_job.refresh(tmp_path, now=NOW + timedelta(hours=1))
    assert result == {**first, "status": "already_current"}
    assert tree_bytes(tmp_path) == before


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schema_version", True),
        ("generated_at", "2026-10-30T16:14:59-04:00"),
        ("generated_at", "2026-10-30T20:35:01+00:00"),
        ("generated_at", "2026-10-30T20:30:00"),
    ],
)
def test_invalid_current_manifest_is_rebuilt_instead_of_skipping(
    monkeypatch, tmp_path, field, value
):
    fake_provider(monkeypatch)
    refresh_job.refresh(tmp_path, now=NOW)
    path = tmp_path / "manifest.json"
    manifest = json.loads(path.read_bytes())
    manifest[field] = value
    path.write_text(json.dumps(manifest))
    calls, _ = fake_provider(monkeypatch)
    result = refresh_job.refresh(tmp_path, now=NOW)
    assert result["status"] == "updated" and calls == list(refresh_job.SYMBOLS)
    repaired = json.loads(path.read_bytes())
    assert type(repaired["schema_version"]) is int and repaired["schema_version"] == 1
    assert repaired["generated_at"] == "2026-10-30T20:30:00+00:00"


def test_new_york_date_not_utc_date_controls_snapshot(monkeypatch, tmp_path):
    fake_provider(monkeypatch)
    result = refresh_job.refresh(tmp_path, now=datetime.fromisoformat("2026-10-31T00:30:00+00:00"))
    assert result["session_date"] == "2026-10-30" and result["status"] == "updated"


@pytest.mark.parametrize("end", [date(2026, 10, 29), date(2026, 11, 2)])
def test_previous_or_future_session_cannot_be_published(monkeypatch, tmp_path, end):
    calls, _ = fake_provider(monkeypatch, end=end)
    output = tmp_path / "data"
    with pytest.raises(DataSourceError):
        refresh_job.refresh(output, now=NOW)
    assert calls == ["UMC"] and not output.exists()


@pytest.mark.parametrize("metadata", [{"currency": "TWD"}, {"exchange_timezone": "UTC"}])
def test_wrong_currency_or_timezone_cannot_be_published(monkeypatch, tmp_path, metadata):
    fake_provider(monkeypatch, metadata=metadata)
    with pytest.raises(DataSourceError):
        refresh_job.refresh(tmp_path, now=NOW)
    assert not (tmp_path / "manifest.json").exists()


def test_late_symbol_failure_preserves_previous_snapshot_and_stops(monkeypatch, tmp_path):
    fake_provider(monkeypatch, end=date(2026, 10, 29))
    refresh_job.refresh(tmp_path, now=NOW - timedelta(days=1))
    before = tree_bytes(tmp_path)
    calls, sleeps = [], []

    def fetch(symbol, **_):
        calls.append(symbol)
        if symbol == "TSM":
            raise DataSourceError(
                "No retry", code="us_rate_limited", http_status=429, retry_after=900
            )
        return observations(), {"currency": "USD", "exchange_timezone": "America/New_York"}

    monkeypatch.setattr(refresh_job, "yahoo_data", fetch)
    monkeypatch.setattr(refresh_job, "_sleep", sleeps.append)
    with pytest.raises(DataSourceError) as caught:
        refresh_job.refresh(tmp_path, now=NOW)
    assert caught.value.code == "us_rate_limited" and caught.value.retry_after == 900
    assert calls == ["UMC", "TSM"] and sleeps == [3.0]
    assert tree_bytes(tmp_path) == before


def test_bad_hash_is_not_treated_as_current_or_overwritten_under_same_id(monkeypatch, tmp_path):
    fake_provider(monkeypatch)
    refresh_job.refresh(tmp_path, now=NOW)
    manifest = json.loads((tmp_path / "manifest.json").read_bytes())
    (tmp_path / manifest["files"]["UMC"]["path"]).write_text("corrupt")
    before = tree_bytes(tmp_path)
    calls, _ = fake_provider(monkeypatch)
    with pytest.raises(ValueError, match="incompatible"):
        refresh_job.refresh(tmp_path, now=NOW)
    assert calls == list(refresh_job.SYMBOLS)
    assert tree_bytes(tmp_path) == before


def test_untrusted_manifest_path_is_not_read_and_is_rebuilt(monkeypatch, tmp_path):
    fake_provider(monkeypatch)
    refresh_job.refresh(tmp_path, now=NOW)
    manifest = json.loads((tmp_path / "manifest.json").read_bytes())
    manifest["files"]["UMC"]["path"] = "../../outside.csv"
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    calls, _ = fake_provider(monkeypatch)
    result = refresh_job.refresh(tmp_path, now=NOW)
    assert result["status"] == "updated" and calls == list(refresh_job.SYMBOLS)
    repaired = json.loads((tmp_path / "manifest.json").read_bytes())
    assert repaired["files"]["UMC"]["path"].startswith("snapshots/")


def test_prunes_only_safe_snapshot_directories_and_keeps_five_prior(monkeypatch, tmp_path):
    snapshots = tmp_path / "snapshots"
    snapshots.mkdir()
    for day in range(20, 28):
        old = snapshots / f"2026-10-{day:02}-{'a' * 16}"
        old.mkdir()
        (old / "old.csv").write_text("old")
    unsafe = snapshots / "leave-this-alone"
    unsafe.mkdir()
    (unsafe / "value").write_text("keep")
    fake_provider(monkeypatch)
    result = refresh_job.refresh(tmp_path, now=NOW)
    valid = [
        path for path in snapshots.iterdir() if refresh_job.SNAPSHOT_PATTERN.fullmatch(path.name)
    ]
    assert len(valid) == 6
    assert (snapshots / result["snapshot_id"]).is_dir()
    assert (unsafe / "value").read_text() == "keep"


def test_symlink_output_directory_rejected_before_network(monkeypatch, tmp_path):
    destination = tmp_path / "destination"
    destination.mkdir()
    link = tmp_path / "link"
    link.symlink_to(destination, target_is_directory=True)
    monkeypatch.setattr(
        refresh_job, "yahoo_data", lambda *_, **__: pytest.fail("Unexpected request")
    )
    with pytest.raises(ValueError, match="symbolic"):
        refresh_job.refresh(link, now=NOW)
    assert list(destination.iterdir()) == []


def test_cli_error_reports_only_safe_fields(monkeypatch, capsys, tmp_path):
    def unavailable(*args, **kwargs):
        raise DataSourceError(
            "do-not-print-provider-body", code="us_rate_limited", http_status=429, retry_after=600
        )

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(refresh_job, "refresh", unavailable)
    monkeypatch.setattr(sys, "argv", ["refresh", "--output-dir", str(tmp_path)])
    assert refresh_job.main() == 1
    output = capsys.readouterr().out
    assert "do-not-print" not in output
    assert json.loads(output) == {
        "status": "unavailable",
        "reason": "us_rate_limited",
        "http_status": 429,
        "retry_after_seconds": 600,
    }


@pytest.mark.parametrize(
    ("error", "level", "title_text"),
    [
        (DataSourceError("x", code="us_rate_limited", http_status=429), "warning", "限流"),
        (DataSourceError("x", code="us_unavailable"), "warning", "尚未提供"),
        (DataSourceError("x", code="us_unavailable", http_status=503), "warning", "HTTP 503"),
        (DataSourceError("x", code="us_connection_failed"), "warning", "無法連線"),
        (DataSourceError("x", code="us_invalid_data"), "error", "需要確認"),
        (ValueError("x"), "error", "程式或環境錯誤"),
    ],
)
def test_github_actions_failure_names_its_cause(
    monkeypatch, capsys, tmp_path, error, level, title_text
):
    def failing(*args, **kwargs):
        raise error

    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(refresh_job, "refresh", failing)
    monkeypatch.setattr(sys, "argv", ["refresh", "--output-dir", str(tmp_path / "out")])
    assert refresh_job.main() == 1
    lines = capsys.readouterr().out.splitlines()
    assert json.loads(lines[0])["status"] == "unavailable"
    command = lines[1]
    assert command.startswith(f"::{level} title=") and title_text in command
    title = command.split("::")[1].removeprefix(f"{level} title=")
    assert ":" not in title and "," not in title
    assert title_text in summary.read_text(encoding="utf-8")


def test_failure_labels_are_silent_outside_github_actions(monkeypatch, capsys, tmp_path):
    def limited(*args, **kwargs):
        raise DataSourceError("x", code="us_rate_limited", http_status=429)

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(refresh_job, "refresh", limited)
    monkeypatch.setattr(sys, "argv", ["refresh", "--output-dir", str(tmp_path)])
    assert refresh_job.main() == 1
    assert len(capsys.readouterr().out.splitlines()) == 1


def _workflow_shell(name):
    workflow = Path(__file__).resolve().parents[1] / ".github/workflows/update-market-data.yml"
    lines = workflow.read_text().splitlines()
    start = lines.index("      - name: " + name)
    run = next(index for index in range(start + 1, len(lines)) if lines[index] == "        run: |")
    end = run + 1
    while end < len(lines) and (lines[end].startswith("          ") or not lines[end]):
        end += 1
    return "\n".join(line[10:] for line in lines[run + 1 : end])


def _git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def test_every_workflow_run_block_has_valid_shell_syntax():
    for name in (
        "Prepare a separate data-branch worktree",
        "Generate a complete snapshot",
        "Publish only validated CSV data",
    ):
        subprocess.run(
            ["bash", "-n"], input=_workflow_shell(name), text=True, check=True, capture_output=True
        )


def test_workflow_new_and_existing_data_branch_never_touch_main(monkeypatch, tmp_path):
    """Execute the workflow's actual shell against a local bare remote."""
    remote, source, runner = tmp_path / "remote.git", tmp_path / "source", tmp_path / "runner"
    runner.mkdir()
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "main", str(source)], check=True, capture_output=True)
    _git(source, "config", "user.name", "Test")
    _git(source, "config", "user.email", "test@example.invalid")
    (source / "main-only.txt").write_text("Do not publish app files to the data branch.")
    _git(source, "add", "main-only.txt")
    _git(source, "commit", "-m", "Initial main")
    _git(source, "remote", "add", "origin", str(remote))
    _git(source, "push", "-u", "origin", "main")
    python = source / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    head, status = _git(source, "rev-parse", "HEAD"), _git(source, "status", "--porcelain")
    environment = {**os.environ, "RUNNER_TEMP": str(runner), "GITHUB_WORKSPACE": str(source)}
    calls, _ = fake_provider(monkeypatch)
    previous_remote_head = None
    for iteration in range(2):
        output = runner / f"output-{iteration}"
        environment["GITHUB_OUTPUT"] = str(output)
        subprocess.run(
            ["bash", "-c", _workflow_shell("Prepare a separate data-branch worktree")],
            cwd=source,
            env=environment,
            check=True,
            capture_output=True,
        )
        data_dir = Path(output.read_text().strip().split("=", 1)[1])
        result = refresh_job.refresh(data_dir, now=NOW)
        assert result["status"] == ("updated" if iteration == 0 else "already_current")
        environment["CSV_DATA_DIR"] = str(data_dir)
        subprocess.run(
            ["bash", "-c", _workflow_shell("Publish only validated CSV data")],
            cwd=source,
            env=environment,
            check=True,
            capture_output=True,
        )
        remote_head = _git(remote, "rev-parse", "refs/heads/market-data")
        if iteration:
            assert remote_head == previous_remote_head
        previous_remote_head = remote_head
        paths = _git(remote, "ls-tree", "-r", "--name-only", "refs/heads/market-data").splitlines()
        assert len(paths) == 6 and "manifest.json" in paths
        assert all(path == "manifest.json" or path.startswith("snapshots/") for path in paths)
        assert _git(source, "rev-parse", "HEAD") == head
        assert _git(source, "status", "--porcelain") == status
        assert (source / "main-only.txt").is_file()
    assert calls == list(refresh_job.SYMBOLS)


def test_delayed_close_recovers_without_refetching_successful_symbols(
    monkeypatch, tmp_path, capsys
):
    calls, sleeps = [], []

    def fetch(symbol, **_):
        calls.append(symbol)
        end = date(2026, 10, 29) if calls == ["UMC"] else date(2026, 10, 30)
        return observations(end), {"currency": "USD", "exchange_timezone": "America/New_York"}

    monkeypatch.setattr(refresh_job, "yahoo_data", fetch)
    monkeypatch.setattr(refresh_job, "_sleep", sleeps.append)
    assert refresh_job.refresh(tmp_path, now=NOW, attempts=3)["status"] == "updated"
    assert calls == ["UMC", *refresh_job.SYMBOLS]
    assert sleeps == [60, 3, 3, 3, 3]
    diagnostic = json.loads(capsys.readouterr().err)
    assert diagnostic["symbol"] == "UMC"
    assert diagnostic["expected_session"] == "2026-10-30"
    assert diagnostic["actual_session"] == "2026-10-29"
    assert diagnostic["status"] == "retrying"


def test_exhausted_retries_preserve_previous_snapshot(monkeypatch, tmp_path, capsys):
    fake_provider(monkeypatch, end=date(2026, 10, 29))
    refresh_job.refresh(tmp_path, now=NOW - timedelta(days=1))
    before = tree_bytes(tmp_path)
    calls, sleeps = fake_provider(monkeypatch, end=date(2026, 10, 29))
    with pytest.raises(DataSourceError):
        refresh_job.refresh(tmp_path, now=NOW, attempts=3)
    assert calls == ["UMC"] * 3 and sleeps == [60, 60]
    assert tree_bytes(tmp_path) == before
    logs = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert [log["status"] for log in logs] == ["retrying", "retrying", "unavailable"]


@pytest.mark.parametrize(
    ("code", "status", "cooldown", "expected_calls", "expected_sleeps"),
    [
        ("us_connection_failed", None, None, 3, [60, 60]),
        ("us_unavailable", 503, 90, 3, [90, 90]),
        ("us_rate_limited", 429, 120, 3, [120, 120]),
        ("us_rate_limited", 429, 900, 1, []),
        ("us_unavailable", 404, None, 1, []),
        ("us_access_denied", 403, None, 1, []),
        ("us_invalid_data", None, None, 1, []),
    ],
)
def test_retry_policy_honors_cooldown_and_stops_permanent_errors(
    monkeypatch, tmp_path, capsys, code, status, cooldown, expected_calls, expected_sleeps
):
    calls, sleeps = [], []

    def fetch(symbol, **_):
        calls.append(symbol)
        raise DataSourceError(
            "private-provider-body", code=code, http_status=status, retry_after=cooldown
        )

    monkeypatch.setattr(refresh_job, "yahoo_data", fetch)
    monkeypatch.setattr(refresh_job, "_sleep", sleeps.append)
    with pytest.raises(DataSourceError):
        refresh_job.refresh(tmp_path, now=NOW, attempts=3)
    assert calls == ["UMC"] * expected_calls
    assert sleeps == expected_sleeps
    assert not (tmp_path / "manifest.json").exists()
    assert "private-provider-body" not in capsys.readouterr().err


@pytest.mark.parametrize(
    "options",
    [{"end": date(2026, 11, 2)}, {"metadata": {"currency": "TWD"}}],
)
def test_invalid_snapshot_is_not_retried(monkeypatch, tmp_path, options):
    calls, sleeps = fake_provider(monkeypatch, **options)
    with pytest.raises(DataSourceError):
        refresh_job.refresh(tmp_path, now=NOW, attempts=3)
    assert calls == ["UMC"] and sleeps == []


@pytest.mark.parametrize(
    ("checked_at", "expected"),
    [
        ("2026-11-13T12:15:00+00:00", "2026-11-12"),  # Before open.
        ("2026-11-14T12:15:00+00:00", "2026-11-13"),  # Weekend.
        ("2026-11-27T18:14:59+00:00", "2026-11-25"),  # Early close not ready yet.
        ("2026-11-27T18:15:00+00:00", "2026-11-27"),  # Early close + 15 minutes.
        ("2026-11-26T23:00:00+00:00", "2026-11-25"),  # Thanksgiving.
        ("2026-11-13T00:30:00+00:00", "2026-11-12"),  # After close, UTC next date.
    ],
)
def test_recovery_uses_latest_completed_exchange_session(
    monkeypatch, tmp_path, checked_at, expected
):
    fake_provider(monkeypatch, end=date.fromisoformat(expected))
    now = datetime.fromisoformat(checked_at)
    result = refresh_job.refresh(tmp_path, now=now, latest_completed=True)
    assert result["status"] == "updated" and result["session_date"] == expected
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert datetime.fromisoformat(manifest["generated_at"]) == now
    monkeypatch.setattr(
        refresh_job, "yahoo_data", lambda *_, **__: pytest.fail("Duplicate request")
    )
    assert (
        refresh_job.refresh(tmp_path, now=now, latest_completed=True)["status"] == "already_current"
    )


def test_recovery_still_refuses_stale_data(monkeypatch, tmp_path):
    fake_provider(monkeypatch, end=date(2026, 11, 10))
    with pytest.raises(DataSourceError):
        refresh_job.refresh(
            tmp_path, now=datetime.fromisoformat("2026-11-13T12:15:00+00:00"), latest_completed=True
        )
    assert not (tmp_path / "manifest.json").exists()


# 2026-12-16 09:15 UTC: latest completed New York session is 2026-12-15.
DELAYED_AT = datetime.fromisoformat("2026-12-16T09:15:00+00:00")


def _published(root, session_date):
    root.mkdir(parents=True, exist_ok=True)
    (root / "manifest.json").write_text(json.dumps({"session_date": session_date}))


def _run_cli(monkeypatch, root, error, *extra):
    def failing(*args, **kwargs):
        raise error

    monkeypatch.setattr(refresh_job, "refresh", failing)
    monkeypatch.setattr(refresh_job, "_utcnow", lambda: DELAYED_AT)
    monkeypatch.setattr(sys, "argv", ["refresh", "--output-dir", str(root), *extra])
    return refresh_job.main()


@pytest.mark.parametrize(
    ("published", "expected"),
    [("2026-12-15", 0), ("2026-12-14", 1), ("2026-12-11", 2), ("2026-12-10", 3)],
)
def test_missed_sessions_counts_exchange_sessions_not_weekdays(tmp_path, published, expected):
    _published(tmp_path, published)
    assert refresh_job.missed_sessions(tmp_path, DELAYED_AT) == expected


def test_missed_sessions_is_none_without_a_readable_snapshot(tmp_path):
    assert refresh_job.missed_sessions(tmp_path, DELAYED_AT) is None
    (tmp_path / "manifest.json").write_text("not json")
    assert refresh_job.missed_sessions(tmp_path, DELAYED_AT) is None


@pytest.mark.parametrize("code", ["us_unavailable", "us_rate_limited", "us_connection_failed"])
def test_transient_delay_within_tolerance_is_not_a_failure(monkeypatch, capsys, tmp_path, code):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    root = tmp_path / "out"
    _published(root, "2026-12-14")
    error = DataSourceError("x", code=code)
    assert _run_cli(monkeypatch, root, error, "--max-missed-sessions", "1") == 0
    lines = capsys.readouterr().out.splitlines()
    assert json.loads(lines[0]) == {"status": "deferred", "reason": code, "missed_sessions": 1}
    assert lines[1].startswith("::notice title=")
    assert "不需處理" in summary.read_text(encoding="utf-8")


def test_delay_beyond_tolerance_still_fails_and_says_data_is_stale(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    root = tmp_path / "out"
    _published(root, "2026-12-11")
    error = DataSourceError("x", code="us_unavailable")
    assert _run_cli(monkeypatch, root, error, "--max-missed-sessions", "1") == 1
    out = capsys.readouterr().out
    assert "::error title=" in out and "落後 2 個交易日" in out


@pytest.mark.parametrize(
    ("error", "published", "extra"),
    [
        (
            DataSourceError("x", code="us_invalid_data"),
            "2026-12-14",
            ("--max-missed-sessions", "1"),
        ),
        (
            DataSourceError("x", code="us_access_denied", http_status=403),
            "2026-12-14",
            ("--max-missed-sessions", "1"),
        ),
        (DataSourceError("x", code="us_unavailable"), None, ("--max-missed-sessions", "1")),
        (DataSourceError("x", code="us_unavailable"), "2026-12-14", ()),
    ],
)
def test_real_problems_and_default_cli_still_fail(monkeypatch, tmp_path, error, published, extra):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    root = tmp_path / "out"
    if published:
        _published(root, published)
    assert _run_cli(monkeypatch, root, error, *extra) == 1


def test_workflow_tolerates_one_missed_session_and_has_catch_up_slots():
    workflow = (
        Path(__file__).resolve().parents[1] / ".github/workflows/update-market-data.yml"
    ).read_text(encoding="utf-8")
    assert "--max-missed-sessions 1" in workflow
    assert 'cron: "17 1,5,9,13 * * 2-6"' in workflow
