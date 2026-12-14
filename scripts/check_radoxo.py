"""
Report whether the nightly Radoxo scrapes are blocked or cut off at 100 tracks.

Read-only. By default it only counts rows in the CSVs already stored in S3 and never
contacts Radoxo. With --live it also sends Radoxo exactly one request.

The image does not contain scripts/, so pipe it into the running container:

    docker exec -i <container> python - < scripts/check_radoxo.py
    docker exec -i <container> python - --live < scripts/check_radoxo.py
"""
import argparse
import csv
import datetime
import io
import re

from dotenv import load_dotenv

# Before playlist_upload, which reads the AWS variables at import. The path is explicit
# because load_dotenv() cannot search for the file when the script arrives on stdin.
load_dotenv(".env")

# Deliberately not `import app`: that would register a second nightly job.
import load_playlist
import playlist_upload
import station_playlists

BUCKET = "radio-playlists"
CAP = 100


def stored_scrapes(keys, station_id, since):
    """Map load date -> newest key stored for that date."""
    pattern = re.compile(rf"playlist_{re.escape(station_id)}_(\d{{8}})_\d{{6}}\.csv")
    by_date = {}
    for key in sorted(keys):
        match = pattern.fullmatch(key)
        if match:
            date = datetime.datetime.strptime(match[1], "%Y%m%d").date()
            if date >= since:
                by_date[date] = key
    return by_date


def check_station(station, keys, since, today):
    print(f"\n{station['playlist_name']} ({station['station_id']})")
    by_date = stored_scrapes(keys, station["station_id"], since)
    if not by_date:
        print(f"  No files since {since}: every scrape failed, or it was added recently.")
        return

    capped = missing = unreadable = 0
    # Start at the first stored file, so nights before the station existed are not
    # reported as failures. Today's job may not have run yet, so it is never "missing".
    day = min(by_date)
    while day <= today:
        if day not in by_date:
            if day < today:
                missing += 1
                print(f"  {day}  MISSING - nothing was stored")
        else:
            content = playlist_upload.download_file_from_s3(BUCKET, by_date[day])
            if content is None:
                unreadable += 1
                print(f"  {day}  could not be downloaded")
            else:
                rows = list(csv.DictReader(io.StringIO(content)))
                times = [row["time"] for row in rows if row.get("time")]
                span = f"{min(times)} to {max(times)}" if times else "no times"
                note = ""
                if len(rows) == CAP:
                    capped += 1
                    note = "  <- exactly 100"
                print(f"  {day}  {len(rows):4} tracks  {span}{note}")
        day += datetime.timedelta(days=1)

    print(
        f"  Summary: {len(by_date)} stored, {capped} with exactly {CAP} tracks, "
        f"{missing} missing, {unreadable} unreadable"
    )


def check_live(station):
    date = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
    print(f"\nLive check: one request for station {station['station_id']}, {date}")
    try:
        tracks = load_playlist.get_playlist_from_radoxo(station["station_id"], date)
        print(f"  OK: {len(tracks)} tracks, {tracks['time'].min()} to {tracks['time'].max()}")
    except Exception as e:
        print(f"  FAILED: {e}")


def main():
    parser = argparse.ArgumentParser(description="Check the Radoxo scrapes")
    parser.add_argument("--days", type=int, default=30, help="how far back to look (default 30)")
    parser.add_argument("--live", action="store_true", help="also send Radoxo one request")
    args = parser.parse_args()

    stations = [s for s in station_playlists.load_stations() if s["source"] == "radoxo"]
    if not stations:
        print("No Radoxo stations are configured.")
        return

    today = datetime.date.today()
    keys = playlist_upload.list_objects_in_bucket(BUCKET)
    if keys:
        for station in stations:
            check_station(station, keys, today - datetime.timedelta(days=args.days), today)
    else:
        print(f"Could not read the {BUCKET} bucket (or it is empty). Check the AWS variables.")

    if args.live:
        check_live(stations[0])


if __name__ == "__main__":
    main()
