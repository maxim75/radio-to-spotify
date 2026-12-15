# Radio to Spotify

Scrapes the daily playlists of radio stations, stores them as CSV files in S3, and adds the tracks to Spotify playlists, one playlist per station. A Flask backend serves a React/TypeScript frontend.

## How it works

Every night at 23:40 (UTC in the container) the app:

1. scrapes the previous day's playlist of every configured station, from [radiotut](https://radiotut.com) or [Radoxo](https://radoxo.com) depending on the station;
2. uploads each playlist to the `radio-playlists` S3 bucket as a CSV;
3. adds the new tracks to the station's Spotify playlist, creating it the first time and skipping tracks it already holds.

Stations are configured on the **Stations** page, which edits `station_playlists.json`. Nothing about which stations are scraped is hardcoded.

### When a scrape goes wrong

The Stations page shows when each station was last scraped and how many tracks came back. It flags a station when:

- **its last scrape failed**, with the error (for example a `403` when the site blocks the scraper);
- **Radoxo returned exactly 100 tracks**, which means the day was cut short and the rest of it is missing;
- **it hasn't been scraped for more than 36 hours**, which means the nightly run was missed.

A banner at the top counts the stations that need attention. The results are kept in `scrape_status.json` on the data volume, so a station shows "Not scraped yet" until its first run after a fresh install.

To check past nights from the CSVs already in S3, run `scripts/check_radoxo.py` inside the container; its opening comment explains how.

## Requirements

- [uv](https://docs.astral.sh/uv/), which manages Python 3.13 and every Python dependency
- Node.js 22 and npm
- Docker, for production
- A Spotify app (from the [developer dashboard](https://developer.spotify.com/dashboard)) and AWS credentials that can read and write the bucket

## Running locally

```bash
cp .env.template .env        # then fill in the values; the template explains each one
uv sync
cd static && npm install && npm run build && cd ..
BASIC_AUTH_DISABLED=true PLAYLIST_DATA_DIR=./data uv run flask run --debug -p 8001
```

Open http://localhost:8001 and use **Connect Spotify** to log in.

- **There is no frontend dev server.** Flask serves the built bundle, so after changing anything in `static/ts/`, run `npm run build` in `static/` and reload the page.
- `PLAYLIST_DATA_DIR` is where scraped CSVs and the stored Spotify token go. It defaults to `/var/data`, which only exists in the container.
- Add `http://localhost:8001/callback` as a redirect URI of your Spotify app.

### Dependencies

```bash
uv add <package>       # Python: updates pyproject.toml and uv.lock
uv lock --upgrade      # Python: move everything to the latest versions
cd static && npm install <package>@latest
```

uWSGI is only needed in production and compiles from source, so it is in the optional `prod` group: `uv sync --group prod` installs it.

## Tests

```bash
uv run pytest
cd static && npx tsc --noEmit    # type-check the frontend
```

CI runs on every pull request and every push to `main`: the Python tests, the frontend build, and a Docker build whose container must start and serve pages.

## Production

```bash
docker-compose up --build -d
```

The image builds the frontend, installs the locked Python dependencies and runs the app under uWSGI on port 8001. It mounts `./data` as `/var/data` for the CSVs, the station configuration and the Spotify token, so they survive a rebuild. `docker-compose.yaml` lists every environment variable the container needs, because `.env` is not copied into the image.

uWSGI must run **one process** (`-p 1 --threads 8`). Progress of running jobs is kept in memory, so with several processes the browser polls a worker that never saw the job.

## Authentication

Every route sits behind HTTP Basic Auth, apart from `/health`, which the container health check uses.

| Variable | Purpose |
| --- | --- |
| `BASIC_AUTH_USERNAME`, `BASIC_AUTH_PASSWORD` | Required. Without them every request is refused with `503`. |
| `BASIC_AUTH_DISABLED=true` | Turns authentication off, for local development only |
| `BASIC_AUTH_REALM` | Optional. The name shown in the browser's login prompt |

Basic Auth and the session cookie, which carries the Spotify token, both rely on HTTPS. The cookie is marked `Secure`, and browsers treat `http://localhost` as secure, so local development still works. Set `SESSION_COOKIE_SECURE=false` only to serve plain HTTP on another host.

## Pages and endpoints

| Path | What it does |
| --- | --- |
| `/` | The scraped CSVs in S3: make a Spotify playlist from one, or add a date range of a station's files to its playlist |
| `/spotify` | Your Spotify playlists, with a merge |
| `/stations` | Add, edit and remove stations, and see each one's last scrape and any warnings |
| `/load_playlist` | Run the scrape now instead of waiting for the night |
| `/health` | Liveness check; no login needed |

Run `BASIC_AUTH_DISABLED=true uv run flask routes` for the full list, including the JSON API the pages use.

## Project layout

```
app.py                  routes, the nightly job and Basic Auth
load_playlist.py        the radiotut and Radoxo scrapers
playlist_upload.py      S3 upload, download and listing
spotify_playlist.py     Spotify login, track search and playlist writes
playlist_batch.py       adding stored CSVs to a station's playlist
station_playlists.py    the station configuration
scrape_status.py        each station's last scrape and the warnings shown for it
spotify_token_store.py  the stored token the nightly job logs in with
scripts/                one-off diagnostics, e.g. check_radoxo.py
static/ts/              the React frontend
templates/              the page shell Flask serves for every frontend route
tests/                  pytest tests
```

`CLAUDE.md` has the deeper notes on how the pieces fit and why.
