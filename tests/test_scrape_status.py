"""
The per-station record of the last scrape, and the warnings derived from it.

Until this existed, a station that stopped scraping, or that Radoxo started cutting
off at 100 tracks, was visible only in the container log - which is how a day of
lost tracks went unnoticed. The warnings are worked out here, server-side, because
the frontend has no test runner.
"""

import datetime
import json
import os

import pytest

os.environ.setdefault("BASIC_AUTH_DISABLED", "true")
os.environ.setdefault("PLAYLIST_DATA_DIR", "/tmp")

import app as flask_app
import scrape_status
import station_playlists

NOW = datetime.datetime(2026, 12, 15, 9, 0, tzinfo=datetime.timezone.utc)
RADOXO = {"station_id": "16134", "playlist_name": "Radio FM", "source": "radoxo"}
RETROFM = {"station_id": "retrofm", "playlist_name": "Retro FM", "source": "radiotut"}


@pytest.fixture
def status_file(tmp_path, monkeypatch):
    path = tmp_path / "scrape_status.json"
    monkeypatch.setenv("SCRAPE_STATUS_PATH", str(path))
    return path


def entry(ok=True, tracks=443, error=None, hours_ago=9):
    return {
        "scraped_at": (NOW - datetime.timedelta(hours=hours_ago)).isoformat(),
        "ok": ok,
        "tracks": tracks,
        "error": error,
    }


# --- the store ---------------------------------------------------------------

def test_a_recorded_run_can_be_read_back(status_file):
    assert scrape_status.record_results({"16134": entry()}) is True

    assert scrape_status.load_status() == {"16134": entry()}


def test_a_run_keeps_the_last_result_of_stations_it_did_not_scrape(status_file):
    scrape_status.record_results({"16134": entry(tracks=1)})
    scrape_status.record_results({"retrofm": entry(tracks=2)})

    assert set(scrape_status.load_status()) == {"16134", "retrofm"}


def test_a_missing_or_corrupt_file_reads_as_no_history(status_file):
    assert scrape_status.load_status() == {}

    status_file.write_text("{not json", encoding="utf-8")
    assert scrape_status.load_status() == {}


def test_a_write_that_cannot_land_reports_false_rather_than_raising(tmp_path, monkeypatch):
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("", encoding="utf-8")
    monkeypatch.setenv("SCRAPE_STATUS_PATH", str(blocker / "scrape_status.json"))

    assert scrape_status.record_results({"16134": entry()}) is False


def test_the_file_is_written_atomically_and_world_readable(status_file):
    scrape_status.record_results({"16134": entry()})

    assert oct(status_file.stat().st_mode & 0o777) == "0o644"
    assert [p.name for p in status_file.parent.iterdir()] == ["scrape_status.json"]


# --- the warnings ------------------------------------------------------------

def test_a_healthy_recent_scrape_has_no_warning():
    assert scrape_status.warnings_for(RADOXO, entry(tracks=452), NOW) == []


def test_a_station_never_scraped_has_no_warning():
    # Just added, or the status file predates it: nothing has gone wrong yet.
    assert scrape_status.warnings_for(RADOXO, None, NOW) == []


def test_a_failed_scrape_is_a_warning_naming_the_error():
    warnings = scrape_status.warnings_for(
        RADOXO, entry(ok=False, tracks=None, error="403 Client Error: Forbidden"), NOW
    )

    assert len(warnings) == 1
    assert "403 Client Error: Forbidden" in warnings[0]


def test_exactly_100_radoxo_tracks_is_a_warning():
    warnings = scrape_status.warnings_for(RADOXO, entry(tracks=100), NOW)

    assert len(warnings) == 1
    assert "100" in warnings[0]


def test_100_tracks_from_a_source_without_that_cap_is_fine():
    assert scrape_status.warnings_for(RETROFM, entry(tracks=100), NOW) == []


def test_no_scrape_for_more_than_a_day_and_a_half_is_a_warning():
    # The job runs nightly, so a gap this long means a night was skipped.
    assert scrape_status.warnings_for(RADOXO, entry(hours_ago=30), NOW) == []

    warnings = scrape_status.warnings_for(RADOXO, entry(hours_ago=40), NOW)
    assert len(warnings) == 1
    assert "missed" in warnings[0]


def test_a_timestamp_that_cannot_be_parsed_is_not_a_crash():
    broken = dict(entry(), scraped_at="yesterday-ish")

    assert scrape_status.warnings_for(RADOXO, broken, NOW) == []


# --- recording from the scrape ------------------------------------------------

@pytest.fixture
def scrape(monkeypatch, status_file, tmp_path):
    import load_playlist
    import pandas as pd

    monkeypatch.setattr(load_playlist, "DATA_DIR", str(tmp_path))
    state = {"stations": [RADOXO, RETROFM], "tracks": 100, "upload_succeeds": True}

    def tracks(*args):
        return pd.DataFrame(
            [{"time": "2026-12-14T10:00:00", "artist_name": "A", "song_name": "S"}]
            * state["tracks"],
            columns=load_playlist.PLAYLIST_COLUMNS,
        )

    def failing_radiotut(*args):
        raise RuntimeError("page layout changed")

    monkeypatch.setattr(station_playlists, "load_stations", lambda *a, **kw: state["stations"])
    monkeypatch.setattr(flask_app.load_playlist, "get_playlist_from_radoxo", tracks)
    monkeypatch.setattr(flask_app.load_playlist, "get_playlist_from_radiotut", failing_radiotut)
    monkeypatch.setattr(
        flask_app.playlist_upload, "upload_file_to_s3", lambda *a: state["upload_succeeds"]
    )
    return state


def test_a_scrape_records_each_stations_outcome(scrape):
    flask_app.scrape_and_upload_playlists()

    status = scrape_status.load_status()
    assert status["16134"]["ok"] is True
    assert status["16134"]["tracks"] == 100
    assert status["retrofm"]["ok"] is False
    assert "page layout changed" in status["retrofm"]["error"]


def test_a_rejected_upload_is_recorded_as_a_failure(scrape):
    scrape["stations"] = [RADOXO]
    scrape["upload_succeeds"] = False

    flask_app.scrape_and_upload_playlists()

    record = scrape_status.load_status()["16134"]
    assert record["ok"] is False
    assert record["tracks"] == 100
    assert "S3" in record["error"]


def test_a_status_file_that_cannot_be_written_does_not_change_the_outcome(scrape, monkeypatch):
    monkeypatch.setattr(scrape_status, "record_results", lambda results: False)
    scrape["stations"] = [RADOXO]

    uploaded, failures = flask_app.scrape_and_upload_playlists()

    assert len(uploaded) == 1
    assert failures == []


def test_a_capped_scrape_is_logged_as_a_warning(scrape, caplog):
    scrape["stations"] = [RADOXO]

    flask_app.scrape_and_upload_playlists()

    assert any(
        r.levelname == "WARNING" and "16134" in r.getMessage() and "100" in r.getMessage()
        for r in caplog.records
    )


# --- the endpoint ------------------------------------------------------------

def test_the_endpoint_lists_every_configured_station_with_its_warnings(scrape):
    scrape_status.record_results({
        "16134": entry(tracks=100),
        "retired": entry(),  # no longer configured: not reported
    })
    flask_app.app.config.update(TESTING=True)

    response = flask_app.app.test_client().get("/api/scrape-status")

    assert response.status_code == 200
    stations = response.json["stations"]
    assert set(stations) == {"16134", "retrofm"}
    assert stations["16134"]["last"]["tracks"] == 100
    assert len(stations["16134"]["warnings"]) == 1
    assert stations["retrofm"] == {"last": None, "warnings": []}
