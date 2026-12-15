"""
The outcome of each station's last scrape, and the warnings the Stations page shows.

Before this, a station that stopped scraping - or that Radoxo began cutting off at
100 tracks - was visible only in the container log, so a station could quietly lose
most of every day. scrape_and_upload_playlists records one entry per station after
every run; /api/scrape-status turns them into warnings.

The file lives on the data volume next to the CSVs and the token store, so it
survives a rebuild. Like the other writers here, failure is reported through the
return value and never raised: losing the status must not fail the scrape it
describes.
"""

import datetime
import json
import logging
import os
import tempfile
import threading

import load_playlist

# A source whose day view is capped returns exactly this many tracks when the day
# was cut short. Radoxo's has returned 100 since late 2026; a full day is 400+.
SUSPECT_TRACK_COUNTS = {"radoxo": 100}

# The job runs nightly; longer than this since the last scrape means a night was
# missed (the scheduler stopped, or the container was down at 23:40).
STALE_AFTER = datetime.timedelta(hours=36)

MAX_ERROR_LENGTH = 300

# Guards the read-modify-write: the nightly job and /load_playlist can overlap.
_lock = threading.Lock()


def status_path():
    """Where the status is stored. SCRAPE_STATUS_PATH overrides the volume default."""
    return os.environ.get("SCRAPE_STATUS_PATH") or os.path.join(
        load_playlist.DATA_DIR, "scrape_status.json"
    )


def make_entry(ok, tracks=None, error=None, now=None):
    """One station's outcome, in the shape the file and the endpoint use."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    return {
        "scraped_at": now.isoformat(timespec="seconds"),
        "ok": ok,
        "tracks": tracks,
        "error": error[:MAX_ERROR_LENGTH] if error else None,
    }


def load_status():
    """{station_id: entry}. A missing or unreadable file is no history, not an error."""
    path = status_path()
    try:
        with open(path, encoding="utf-8") as handle:
            status = json.load(handle)
    except FileNotFoundError:
        return {}
    except Exception as e:
        logging.error("Could not read the scrape status at %s: %s", path, e)
        return {}
    return status if isinstance(status, dict) else {}


def record_results(results):
    """
    Merge this run's {station_id: entry} into the file, atomically.

    Stations this run did not scrape keep their previous entry. Returns True when
    the write landed.
    """
    path = status_path()
    tmp_path = None
    with _lock:
        try:
            status = load_status()
            status.update(results)
            directory = os.path.dirname(path) or "."
            os.makedirs(directory, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".scrape_status.", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(status, handle, indent=2, ensure_ascii=False)
            # mkstemp creates 0600; nothing here is secret.
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, path)
            return True
        except Exception as e:
            logging.error("Could not write the scrape status at %s: %s", path, e)
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            return False


def is_suspect_count(source, tracks):
    return tracks is not None and SUSPECT_TRACK_COUNTS.get(source) == tracks


def warnings_for(station, entry, now=None):
    """The warnings to show for one configured station, given its last entry."""
    if not entry:
        return []
    now = now or datetime.datetime.now(datetime.timezone.utc)
    warnings = []

    if not entry.get("ok"):
        warnings.append(f"Last scrape failed: {entry.get('error') or 'unknown error'}")
    elif is_suspect_count(station.get("source"), entry.get("tracks")):
        warnings.append(
            f"Last scrape returned exactly {entry['tracks']} tracks - "
            f"{station.get('source')} probably cut the day short"
        )

    try:
        scraped_at = datetime.datetime.fromisoformat(entry.get("scraped_at", ""))
    except (TypeError, ValueError):
        scraped_at = None
    if scraped_at and scraped_at.tzinfo and now - scraped_at > STALE_AFTER:
        # No date in the text: the page shows the time of the last scrape in the
        # viewer's own timezone right above it, and a UTC date here would disagree.
        warnings.append("No scrape for more than a day - the nightly run was missed")

    return warnings
