from flask import Flask, Response, request, redirect, session, url_for, render_template, flash
import logging
import subprocess
import os
import hmac
import re
from apscheduler.schedulers.background import BackgroundScheduler
import atexit
import load_playlist
import playlist_upload
import pandas as pd
import datetime
import spotify_playlist
import playlist_batch
import station_playlists
import scrape_status
from urllib.parse import urlencode
from io import StringIO
import uuid
import threading

AWS_ACCESS_KEY_ID = os.environ.get("AWS_ACCESS_KEY_ID")

# HTTP Basic Auth credentials. Read after `import spotify_playlist`, which is what
# calls load_dotenv() and populates the environment from .env.
BASIC_AUTH_USERNAME = os.environ.get("BASIC_AUTH_USERNAME")
BASIC_AUTH_PASSWORD = os.environ.get("BASIC_AUTH_PASSWORD")
BASIC_AUTH_REALM = os.environ.get("BASIC_AUTH_REALM", "Radio to Spotify")
# Opt out entirely (local development only) with BASIC_AUTH_DISABLED=true.
BASIC_AUTH_DISABLED = os.environ.get("BASIC_AUTH_DISABLED", "").strip().lower() in (
    "1", "true", "yes", "on"
)


def session_cookie_secure(value):
    """
    Whether the session cookie gets the Secure flag, from SESSION_COOKIE_SECURE.

    The cookie carries the Spotify token, so it is Secure unless the variable says
    otherwise in plain words: unset, empty or a typo all stay Secure. Production is
    served over HTTPS (Spotify requires an https:// redirect URI off localhost); only
    plain-HTTP local development needs SESSION_COOKIE_SECURE=false.
    """
    return (value or "").strip().lower() not in ("0", "false", "no", "off")


SESSION_COOKIE_SECURE = session_cookie_secure(os.environ.get("SESSION_COOKIE_SECURE"))

# Set up logging
console_handler = logging.StreamHandler()
console_handler.setLevel(logging.DEBUG)

# Determine log directory based on environment
log_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'logs')
os.makedirs(log_dir, exist_ok=True)

# Create file handler
file_handler = logging.FileHandler(os.path.join(log_dir, 'app.log'))
file_handler.setLevel(logging.DEBUG)

# Create formatters and add it to the handlers
formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
console_handler.setFormatter(formatter)
file_handler.setFormatter(formatter)

# Configure root logger
logging.basicConfig(
    level=logging.DEBUG,
    handlers=[console_handler, file_handler]
)

logging.info('app.py script started')

# Before anything reads the config: in production STATION_PLAYLISTS_CONFIG points at
# the mounted volume, which starts out empty, and an empty config now means nothing is
# scraped at all rather than merely nothing being pushed to Spotify.
station_playlists.bootstrap_config()

app = Flask(__name__, static_url_path='/static', static_folder='static/dist')
# `or` rather than a get() default: docker compose substitutes an unset variable as an
# empty string, and an empty secret key makes Flask refuse to open or save any session.
app.secret_key = os.environ.get('FLASK_SECRET_KEY') or 'dev-secret-key'
if not os.environ.get('FLASK_SECRET_KEY'):
    logging.warning(
        "FLASK_SECRET_KEY is not set - falling back to a default key that is public in "
        "this repository. Anyone can forge a session cookie, including the Spotify token "
        "it carries. Set FLASK_SECRET_KEY to a random value in production."
    )

# Configure session settings for security
app.config.update(
    # Never sent over plain HTTP: the cookie holds the Spotify token. See
    # session_cookie_secure for the local-development opt-out.
    SESSION_COOKIE_SECURE=SESSION_COOKIE_SECURE,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    PERMANENT_SESSION_LIFETIME=datetime.timedelta(hours=1)  # Session expires after 1 hour
)

if not SESSION_COOKIE_SECURE:
    logging.warning(
        "SESSION_COOKIE_SECURE is false - the session cookie, which carries the Spotify "
        "token, is sent over plain HTTP. Use this for local development only."
    )

if BASIC_AUTH_DISABLED:
    logging.warning("HTTP Basic Auth is DISABLED via BASIC_AUTH_DISABLED - do not use this in production")
elif not (BASIC_AUTH_USERNAME and BASIC_AUTH_PASSWORD):
    logging.error(
        "BASIC_AUTH_USERNAME/BASIC_AUTH_PASSWORD are not set - all requests will be "
        "rejected with 503. Set them in .env, or set BASIC_AUTH_DISABLED=true for local development."
    )

def check_basic_auth(auth):
    """Constant-time comparison of supplied Basic Auth credentials against the configured ones"""
    if not auth or auth.type != 'basic':
        return False

    # Compare both fields unconditionally (no short-circuit) so a wrong username and a
    # wrong password take the same amount of time.
    username_ok = hmac.compare_digest(
        (auth.username or '').encode('utf-8'), BASIC_AUTH_USERNAME.encode('utf-8')
    )
    password_ok = hmac.compare_digest(
        (auth.password or '').encode('utf-8'), BASIC_AUTH_PASSWORD.encode('utf-8')
    )
    return username_ok & password_ok

# Paths reachable without credentials. The container orchestrator (Coolify/Docker)
# probes the health endpoint without any way to send Basic Auth, so it is exempt.
# Keep the set minimal and keep those responses free of anything sensitive.
PUBLIC_PATHS = frozenset({'/health'})

# Returned when a route needs Spotify but the session holds no token. Without this the
# request reached spotipy, which fell back to its interactive console flow and died with
# "EOF when reading a line", surfacing as an opaque 500.
SPOTIFY_AUTH_REQUIRED = {
    'status': 'error',
    'message': 'Not authenticated with Spotify. Connect your account and try again.',
    'auth_url': '/spotify/auth',
}

@app.before_request
def require_basic_auth():
    """Require HTTP Basic Auth for every request, including static files and the OAuth callback"""
    if request.path in PUBLIC_PATHS:
        return None

    if BASIC_AUTH_DISABLED:
        return None

    # Fail closed: without configured credentials the app serves nothing rather than
    # silently running unprotected.
    if not (BASIC_AUTH_USERNAME and BASIC_AUTH_PASSWORD):
        return Response(
            'Server is not configured: BASIC_AUTH_USERNAME and BASIC_AUTH_PASSWORD must be set.',
            503,
            {'Content-Type': 'text/plain; charset=utf-8'}
        )

    if check_basic_auth(request.authorization):
        return None

    logging.warning(f"Rejected unauthenticated request to {request.path} from {request.remote_addr}")
    return Response(
        'Authentication required.',
        401,
        {
            'WWW-Authenticate': f'Basic realm="{BASIC_AUTH_REALM}", charset="UTF-8"',
            'Content-Type': 'text/plain; charset=utf-8'
        }
    )

def scrape_one_station(station, scrape_date):
    """
    Scrape a single configured station. Returns a DataFrame of its tracks.

    The source field decides which scraper runs; load_stations has already rejected
    any value that is not one of them, so there is no fallback branch to get wrong.
    """
    station_id = station["station_id"]

    if station["source"] == "radiotut":
        # day=2 is yesterday in radiotut's offset scheme, matching the date the Radoxo
        # branch asks for - the nightly job runs at 23:40 and wants a complete day.
        return load_playlist.get_playlist_from_radiotut(station_id, 2)

    return load_playlist.get_playlist_from_radoxo(station_id, scrape_date)


def scrape_and_upload_playlists():
    """
    Scrape every configured station and upload the results to S3.

    The station list comes from station_playlists.json - the same file the /stations
    page edits - so adding a station takes an edit rather than a deploy.

    A playlist is only uploaded when it actually contains tracks: an empty scrape is a
    bug in the scraper or a retired station, and writing it produced the 877 one-byte
    CSVs that accumulated after raddio.net became Radoxo. One failing station does not
    abort the others.

    Returns (uploaded, failures) where failures is a list of (source, reason).
    """
    uploaded = []
    failures = []
    # One entry per station, for the Stations page; see scrape_status.
    results = {}

    stations = station_playlists.load_stations()
    if not stations:
        # Silence here would look identical to a clean run, and an empty config now
        # stops the scrape as well as the Spotify push.
        logging.error("No stations are configured - nothing to scrape")
        return uploaded, [("config", "no stations are configured - nothing to scrape")]

    current_datetime = datetime.datetime.now()
    scrape_date = (current_datetime - datetime.timedelta(days=1)).strftime("%Y-%m-%d")

    for station in stations:
        station_id = station["station_id"]
        try:
            playlist_df = scrape_one_station(station, scrape_date)

            # Guard the upload itself as well, so a future scraper change that returns an
            # empty frame instead of raising still cannot write a junk file to S3.
            if playlist_df.empty:
                failures.append((station_id, "scrape produced no tracks - not uploaded"))
                results[station_id] = scrape_status.make_entry(
                    False, 0, "scrape produced no tracks"
                )
                logging.error(f"Station {station_id} produced no tracks - skipping upload")
                continue

            track_count = len(playlist_df)
            if scrape_status.is_suspect_count(station["source"], track_count):
                logging.warning(
                    f"{station_id}: exactly {track_count} tracks from {station['source']} - "
                    f"the day was probably cut short"
                )

            timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            filename = os.path.join(load_playlist.DATA_DIR, f"playlist_{station_id}_{timestamp}.csv")
            # Track names are Cyrillic; never rely on the platform default encoding,
            # which is ASCII in the container.
            playlist_df.to_csv(filename, index=False, encoding="utf-8")
            object_name = filename.split("/")[-1]
            logging.info(
                f"{station_id}: scraped {track_count} tracks from {station['source']}"
            )
            # upload_file_to_s3 swallows its exceptions, so this return value is the only
            # sign the object never landed. Appending regardless reported a playlist as
            # uploaded when S3 had rejected it, in the cron log and in /load_playlist alike.
            if playlist_upload.upload_file_to_s3(filename, "radio-playlists", object_name):
                uploaded.append(object_name)
                results[station_id] = scrape_status.make_entry(True, track_count)
            else:
                failures.append((station_id, f"upload to S3 failed for {object_name}"))
                results[station_id] = scrape_status.make_entry(
                    False, track_count, "upload to S3 failed"
                )
        except Exception as e:
            failures.append((station_id, str(e)))
            results[station_id] = scrape_status.make_entry(False, None, str(e))
            logging.error(f"Error scraping station {station_id}: {e}")

    # record_results logs its own failure; a status that could not be saved must not
    # turn a good scrape into a reported failure.
    scrape_status.record_results(results)

    return uploaded, failures

def my_scheduled_job():
    """
    Scheduled job: scrape into S3, then push anything not yet in Spotify.

    The two halves are independently guarded. A Spotify outage must not hide the
    scrape's result, and files uploaded on an earlier night may still be waiting,
    so a failing scrape must not skip the push.
    """
    try:
        uploaded, failures = scrape_and_upload_playlists()
        if failures:
            logging.error(
                f"Scheduled playlist loading finished with {len(failures)} failure(s): {failures}"
            )
        logging.info(f"Scheduled playlist loading uploaded {len(uploaded)} playlist(s)")
    except Exception as e:
        logging.error(f"Error in scheduled playlist loading: {e}")

    try:
        outcome = playlist_batch.process_new_playlists()
        if outcome['failures']:
            logging.error(
                f"Nightly Spotify push finished with {len(outcome['failures'])} "
                f"failure(s): {outcome['failures']}"
            )
        logging.info(
            f"Nightly Spotify push processed {len(outcome['processed'])} playlist file(s)"
        )
    except Exception as e:
        logging.error(f"Error in the nightly Spotify push: {e}")

@app.route('/spotify/auth')
def spotify_auth():
    """Initiate Spotify OAuth flow"""
    try:
        auth_url = spotify_playlist.get_auth_url()
        # get_auth_url returns None when the SPOTIPY_* credentials are unset. Passing that
        # to redirect() raised inside the except below and surfaced as a generic 500,
        # which reads as "Spotify is down" rather than "this deployment has no client id".
        if not auth_url:
            return (
                "Spotify is not configured on this server: the SPOTIPY_CLIENT_ID, "
                "SPOTIPY_CLIENT_SECRET and SPOTIPY_REDIRECT_URI environment variables "
                "must be set for the OAuth flow to start.",
                500
            )
        return redirect(auth_url)
    except Exception as e:
        logging.error(f"Error initiating Spotify auth: {e}")
        return f"Error initiating Spotify authentication: {str(e)}", 500

@app.route('/callback')
def spotify_callback():
    """Handle Spotify OAuth callback"""
    try:
        # Get the authorization code from the request
        code = request.args.get('code')
        error = request.args.get('error')

        if error:
            logging.error(f"Spotify auth error: {error}")
            return f"Authentication error: {error}", 400

        if not code:
            logging.error("No authorization code received from Spotify")
            return "No authorization code received", 400

        # Exchange the code for access token
        # Pass the live session, not dict(session): the token is written through the
        # cache handler into this mapping and must survive the response.
        success = spotify_playlist.handle_oauth_callback(code, session)

        if success:
            return "Successfully authenticated with Spotify! You can close this window."
        else:
            return "Failed to complete authentication", 400

    except Exception as e:
        logging.error(f"Error in Spotify callback: {e}")
        return f"Error processing callback: {str(e)}", 500

@app.route('/spotify/logout')
def spotify_logout():
    """Logout from Spotify and clear token"""
    try:
        success = spotify_playlist.clear_spotify_token(session)
        if success:
            flash("Successfully logged out from Spotify", 'success')
        else:
            flash("No active Spotify session to logout", 'info')
        return redirect(url_for('list_playlists'))
    except Exception as e:
        logging.error(f"Error in Spotify logout: {e}")
        flash(f"Error logging out: {str(e)}", 'error')
        return redirect(url_for('list_playlists'))

@app.route('/spotify/status')
def spotify_status():
    """Check Spotify authentication status"""
    try:
        is_auth = spotify_playlist.is_authenticated(session)
        return {
            'authenticated': is_auth,
            'message': 'Authenticated with Spotify' if is_auth else 'Not authenticated with Spotify'
        }
    except Exception as e:
        logging.error(f"Error checking Spotify status: {e}")
        return {
            'authenticated': False,
            'message': f'Error checking status: {str(e)}'
        }, 500


def should_start_scheduler():
    """
    Decide whether this process owns the daily cron job.

    Under uWSGI the app is loaded with --lazy-apps, so every worker imports this module
    and would otherwise start its own scheduler and run the job N times. Pin it to
    worker 1. Outside uWSGI (flask run, python app.py) there is a single process.
    """
    try:
        import uwsgi
    except ImportError:
        return True
    return uwsgi.worker_id() == 1

# NOTE: this must not run before uWSGI forks its workers. A BackgroundScheduler thread
# started pre-fork leaves its locks (and the logging module's) held forever in the
# children, which deadlocks every worker on its first request. --lazy-apps in the
# Dockerfile is what guarantees this module is imported after the fork.
scheduler = None
if should_start_scheduler():
    scheduler = BackgroundScheduler()
    scheduler.add_job(func=my_scheduled_job, trigger="cron", hour="23", minute="40")
    scheduler.start()
    atexit.register(lambda: scheduler.shutdown())
    logging.info("Started background scheduler in this process")
else:
    logging.info("Skipping background scheduler in this worker")

@app.route('/')
def index():
    """Serve the main React application"""
    return render_template('playlists.html', title="Radio to Spotify")

@app.route('/spotify')
def spotify_page():
    """Serve the React application for Spotify playlists page"""
    return render_template('playlists.html', title="Spotify Playlists")

@app.route('/stations')
@app.route('/stations/<path:subpath>')
def stations_page(subpath=None):
    """
    Serve the React application for the station configuration page.

    The <path:subpath> variant exists so a hard reload on /stations/<station_id> still
    reaches the app rather than 404ing: react-router owns everything below /stations.
    """
    return render_template('playlists.html', title="Stations")

@app.route('/load_playlist')
def load_playlist_route():
    uploaded, failures = scrape_and_upload_playlists()

    return {
        'status': 'error' if failures and not uploaded else 'success',
        'uploaded': uploaded,
        'failures': [{'source': s, 'reason': r} for s, r in failures],
    }, (500 if failures and not uploaded else 200)

@app.route('/health')
def health():
    """
    Liveness probe for Coolify/Docker.

    Deliberately unauthenticated (see PUBLIC_PATHS) and deliberately dumb: it reports
    that this uWSGI worker can accept and answer a request, nothing more. It does not
    touch S3 or Spotify, so an outage in either does not get the container restarted.
    """
    return {'status': 'ok'}, 200

@app.route('/config')
def config():
    if AWS_ACCESS_KEY_ID:
        return f"AWS_ACCESS_KEY_ID {AWS_ACCESS_KEY_ID[:4]}"
    else:
        return "AWS_ACCESS_KEY_ID is not set"

@app.route('/playlists')
def list_playlists():
    """Show the playlists page"""
    return render_template('playlists.html')

@app.route('/api/playlists')
def api_list_playlists():
    """API endpoint to get list of playlist files from S3"""
    try:
        files = playlist_upload.list_objects_in_bucket("radio-playlists")
        # Filter only CSV files and sort by name
        csv_files = sorted([f for f in files if f.endswith('.csv')])
        return {'status': 'success', 'playlists': csv_files}
    except Exception as e:
        logging.error(f"Error listing playlists: {e}")
        return {
            'status': 'error',
            'message': str(e)
        }, 500

@app.route('/create_playlist_from_file', methods=['POST'])
def create_playlist_from_file():
    """Create a Spotify playlist from a specific CSV file"""
    try:
        data = request.get_json()
        if not data or 'file_name' not in data:
            return {'status': 'error', 'message': 'No file name provided'}, 400

        file_name = data['file_name']
        # Generate a task ID
        task_id = str(uuid.uuid4())

        # Copy the session here, in the request context. Reading it inside the thread
        # raises "Working outside of request context" once the response has been sent.
        session_data = dict(session)
        if not spotify_playlist.has_cached_token(session_data):
            return SPOTIFY_AUTH_REQUIRED, 401

        # Download CSV content
        csv_content = playlist_upload.download_file_from_s3("radio-playlists", file_name)
        if not csv_content:
            return {
                'status': 'error',
                'message': f'Failed to download file: {file_name}'
            }, 400

        # Create playlist name from file name (remove .csv extension)
        playlist_name = file_name.rsplit('.', 1)[0]

        # Start playlist creation in background thread
        def run_playlist_creation():
            try:
                spotify_playlist.create_playlist_from_csv(csv_content, playlist_name, task_id, session_data)
            except Exception as e:
                logging.error(f"Error in background playlist creation: {e}")
                spotify_playlist.update_task(
                    task_id,
                    status='error',
                    message=f'Error during playlist creation: {str(e)}'
                )
        
        # Start the background thread
        thread = threading.Thread(target=run_playlist_creation)
        thread.daemon = True  # Allow main thread to exit even if this is still running
        thread.start()
        
        return {
            'status': 'success',
            'task_id': task_id,
            'message': 'Started creating playlist'
        }
            
    except Exception as e:
        logging.error(f"Error creating playlist from file: {e}")
        return {
            'status': 'error',
            'message': f'Error creating playlist: {str(e)}'
        }, 500

@app.route('/api/station-playlists')
def api_station_playlists():
    """The configured station -> Spotify playlist name map, for the batch form"""
    return {'status': 'success', 'stations': station_playlists.get_configured_stations()}


# A station id ends up in an S3 object key (playlist_<id>_<date>_<time>.csv) and in a
# URL path, so it is restricted to characters that survive both intact. Underscores are
# allowed: PLAYLIST_KEY_RE anchors on the trailing _YYYYMMDD_HHMMSS.csv, so they parse.
STATION_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]*$')
MAX_STATION_ID_LENGTH = 64
# Spotify rejects a playlist name longer than this, and find_or_create_playlist would
# only discover that on the night of the first run.
MAX_PLAYLIST_NAME_LENGTH = 100


def validate_station(data):
    """(record, None) for a valid body, or (None, message) explaining what is wrong."""
    if not isinstance(data, dict):
        return None, 'A JSON body with station_id, playlist_name and source is required'

    station_id = str(data.get('station_id') or '').strip()
    playlist_name = str(data.get('playlist_name') or '').strip()
    source = str(data.get('source') or '').strip()

    if not station_id:
        return None, 'station_id is required'
    if len(station_id) > MAX_STATION_ID_LENGTH:
        return None, f'station_id must be at most {MAX_STATION_ID_LENGTH} characters'
    if not STATION_ID_RE.match(station_id):
        return None, (
            'station_id may contain only letters, digits, hyphens and underscores, and '
            'must start with a letter or digit'
        )
    if not playlist_name:
        return None, 'playlist_name is required'
    if len(playlist_name) > MAX_PLAYLIST_NAME_LENGTH:
        return None, f'playlist_name must be at most {MAX_PLAYLIST_NAME_LENGTH} characters'
    if source not in station_playlists.SOURCES:
        return None, (
            'source must be one of: ' + ', '.join(station_playlists.SOURCES)
        )

    return {
        'station_id': station_id,
        'playlist_name': playlist_name,
        'source': source,
    }, None


def save_stations_or_500(stations):
    """Persist the list, or the 500 body to return. save_stations never raises."""
    if station_playlists.save_stations(stations):
        return None
    return {
        'status': 'error',
        'message': 'Could not write the station configuration - see the server log'
    }, 500


@app.route('/api/stations')
def api_stations():
    """The configured stations, for the configuration page"""
    return {
        'status': 'success',
        'stations': station_playlists.load_stations(),
        # So the edit form's source dropdown has one source of truth, not two.
        'sources': list(station_playlists.SOURCES),
    }


@app.route('/api/scrape-status')
def api_scrape_status():
    """Each configured station's last scrape and the warnings it raises"""
    status = scrape_status.load_status()
    return {
        'status': 'success',
        'stations': {
            station['station_id']: {
                'last': status.get(station['station_id']),
                'warnings': scrape_status.warnings_for(
                    station, status.get(station['station_id'])
                ),
            }
            for station in station_playlists.load_stations()
        },
    }


@app.route('/api/stations', methods=['POST'])
def api_create_station():
    """Add a station to the configuration"""
    record, message = validate_station(request.get_json(silent=True))
    if message:
        return {'status': 'error', 'message': message}, 400

    # Read, mutate and write under the lock: two concurrent edits otherwise both start
    # from the file as it was and the second one drops the first one's change.
    with station_playlists.config_lock:
        stations = station_playlists.load_stations()
        if any(s['station_id'] == record['station_id'] for s in stations):
            return {
                'status': 'error',
                'message': f"Station {record['station_id']} already exists"
            }, 400

        stations.append(record)
        failure = save_stations_or_500(stations)

    return failure or {'status': 'success', 'station': record}


@app.route('/api/stations/<station_id>', methods=['PUT'])
def api_update_station(station_id):
    """Change a station's id, playlist name or source"""
    record, message = validate_station(request.get_json(silent=True))
    if message:
        return {'status': 'error', 'message': message}, 400

    with station_playlists.config_lock:
        stations = station_playlists.load_stations()
        index = next(
            (i for i, s in enumerate(stations) if s['station_id'] == station_id), None
        )
        if index is None:
            return {
                'status': 'error',
                'message': f'Station {station_id} is not configured'
            }, 404

        renamed = record['station_id'] != station_id
        if renamed and any(s['station_id'] == record['station_id'] for s in stations):
            return {
                'status': 'error',
                'message': f"Station {record['station_id']} already exists"
            }, 400

        # Replace in place rather than delete-and-append: the file is ordered and the
        # page lists it in file order, so an edit must not reshuffle the list.
        stations[index] = record
        failure = save_stations_or_500(stations)

    return failure or {'status': 'success', 'station': record}


@app.route('/api/stations/<station_id>', methods=['DELETE'])
def api_delete_station(station_id):
    """
    Remove a station from the configuration.

    This only stops the station being scraped and pushed. The Spotify playlist and the
    CSVs already in S3 are left exactly as they are.
    """
    with station_playlists.config_lock:
        stations = station_playlists.load_stations()
        remaining = [s for s in stations if s['station_id'] != station_id]
        if len(remaining) == len(stations):
            return {
                'status': 'error',
                'message': f'Station {station_id} is not configured'
            }, 404

        failure = save_stations_or_500(remaining)

    return failure or {'status': 'success', 'station_id': station_id}


@app.route('/create-playlist-batch', methods=['POST'])
def create_playlist_batch():
    """Upsert a station's stored playlists over a date range into its Spotify playlist"""
    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return {
                'status': 'error',
                'message': 'A JSON body with station_id, start_date and end_date is required'
            }, 400

        station_id = str(data.get('station_id') or '').strip()
        start_raw = str(data.get('start_date') or '').strip()
        end_raw = str(data.get('end_date') or '').strip()

        if not (station_id and start_raw and end_raw):
            return {
                'status': 'error',
                'message': 'station_id, start_date and end_date are all required'
            }, 400

        if not station_playlists.get_playlist_name(station_id):
            return {
                'status': 'error',
                'message': f'Station {station_id} is not configured in station_playlists.json'
            }, 400

        try:
            start_date = playlist_batch.parse_iso_date(start_raw)
            end_date = playlist_batch.parse_iso_date(end_raw)
        except ValueError:
            return {
                'status': 'error',
                'message': 'start_date and end_date must be dates in YYYY-MM-DD format'
            }, 400

        if start_date > end_date:
            return {
                'status': 'error',
                'message': 'start_date must not be after end_date'
            }, 400

        # Copy the session here, in the request context. Reading it inside the thread
        # raises "Working outside of request context" once the response has been sent.
        session_data = dict(session)
        if not spotify_playlist.has_cached_token(session_data):
            return SPOTIFY_AUTH_REQUIRED, 401

        task_id = str(uuid.uuid4())

        def run_batch():
            try:
                playlist_batch.run_range_batch(
                    station_id, start_date, end_date, task_id, session_data
                )
            except Exception as e:
                logging.error(f"Error in background playlist batch: {e}")
                spotify_playlist.update_task(
                    task_id, status='error', message=f'Error during batch: {str(e)}'
                )

        thread = threading.Thread(target=run_batch)
        thread.daemon = True
        thread.start()

        return {
            'status': 'success',
            'task_id': task_id,
            'message': f'Started batch for station {station_id}'
        }

    except Exception as e:
        logging.error(f"Error starting playlist batch: {e}")
        return {
            'status': 'error',
            'message': f'Error starting batch: {str(e)}'
        }, 500

@app.route('/playlist_progress/<task_id>')
def playlist_progress(task_id):
    """Get the progress of a playlist creation task"""
    task = spotify_playlist.get_task(task_id)
    if not task:
        return {
            'status': 'error',
            'message': 'Task not found'
        }, 404
    
    return {
        'status': task.get('status', 'processing'),
        'progress': task.get('progress', 0),
        'message': task.get('message', 'Processing...'),
        # Batch runs report counts and the unmatched-track list here. Null for the
        # older create/merge jobs, which have nothing to report beyond a message.
        'result': task.get('result'),
    }

@app.route('/playlist/<playlist_id>/tracks')
def get_playlist_tracks(playlist_id):
    """Get all tracks from a specific playlist"""
    try:
        if not spotify_playlist.has_cached_token(session):
            return SPOTIFY_AUTH_REQUIRED, 401

        tracks = spotify_playlist.get_playlist_tracks_with_session(playlist_id, session)
        
        if tracks is None:
            return {
                'status': 'error',
                'message': 'Failed to retrieve playlist tracks. Make sure you are authenticated with Spotify.'
            }, 500
        
        return {
            'status': 'success',
            'tracks': tracks,
            'total': len(tracks)
        }
        
    except Exception as e:
        logging.error(f"Error getting playlist tracks: {e}")
        return {
            'status': 'error',
            'message': f'Error retrieving playlist tracks: {str(e)}'
        }, 500

@app.route('/merge_playlists', methods=['POST'])
def merge_playlists():
    """Merge tracks from source playlist to target playlist"""
    try:
        data = request.get_json()
        if not data or 'source_playlist_id' not in data or 'target_playlist_id' not in data:
            return {'status': 'error', 'message': 'Source and target playlist IDs are required'}, 400

        source_playlist_id = data['source_playlist_id']
        target_playlist_id = data['target_playlist_id']
        
        # Generate a task ID
        task_id = str(uuid.uuid4())

        # Copy the session here, in the request context. Reading it inside the thread
        # raises "Working outside of request context" once the response has been sent.
        session_data = dict(session)
        if not spotify_playlist.has_cached_token(session_data):
            return SPOTIFY_AUTH_REQUIRED, 401

        # Start playlist merging in background thread
        def run_merge_process():
            try:
                spotify_playlist.merge_playlists(source_playlist_id, target_playlist_id, task_id, session_data)
            except Exception as e:
                logging.error(f"Error in background playlist merging: {e}")
                spotify_playlist.update_task(
                    task_id,
                    status='error',
                    message=f'Error during playlist merging: {str(e)}'
                )
        
        # Start the background thread
        thread = threading.Thread(target=run_merge_process)
        thread.daemon = True  # Allow main thread to exit even if this is still running
        thread.start()
        
        return {
            'status': 'success',
            'task_id': task_id,
            'message': 'Started merging playlists'
        }
            
    except Exception as e:
        logging.error(f"Error merging playlists: {e}")
        return {
            'status': 'error',
            'message': f'Error merging playlists: {str(e)}'
        }, 500

@app.route('/create_playlists')
def create_playlists():
    """Create Spotify playlists from S3 CSV files"""
    try:
        if not spotify_playlist.has_cached_token(session):
            flash("Connect your Spotify account first", 'error')
            return redirect(url_for('list_playlists'))

        spotify_playlist.process_s3_playlists(dict(session))
        flash("Playlists creation process started", 'success')
        return redirect(url_for('list_playlists'))
    except Exception as e:
        logging.error(f"Error in create_playlists route: {e}")
        flash(f"Error creating playlists: {str(e)}", 'error')
        return redirect(url_for('list_playlists'))

@app.route('/spotify_playlists')
def get_spotify_playlists():
    """Get all user playlists from Spotify account as JSON response"""
    try:
        if not spotify_playlist.has_cached_token(session):
            return SPOTIFY_AUTH_REQUIRED, 401

        playlists = spotify_playlist.get_user_playlists_with_session(session)
        
        if playlists is None:
            return {
                'status': 'error',
                'message': 'Failed to retrieve playlists from Spotify. Make sure you are authenticated with Spotify.'
            }, 500
        
        return {
            'status': 'success',
            'playlists': playlists,
            'total': len(playlists)
        }
        
    except Exception as e:
        logging.error(f"Error getting Spotify playlists: {e}")
        return {
            'status': 'error',
            'message': f'Error retrieving Spotify playlists: {str(e)}'
        }, 500

@app.route('/playlists/view/<path:file_name>')
def view_playlist(file_name):
    """View contents of a specific CSV file"""
    try:
        # Download CSV content
        csv_content = playlist_upload.download_file_from_s3("radio-playlists", file_name)
        if csv_content is None:
            flash(f'Failed to download file: {file_name}', 'error')
            return redirect(url_for('list_playlists'))

        # A scrape that found no tracks writes a file holding nothing but a newline, and
        # pd.read_csv raises EmptyDataError on it. Show the page with an empty state
        # rather than bouncing the user back to the list with no explanation.
        if not csv_content.strip():
            return render_template('view_playlist.html',
                                   file_name=file_name,
                                   data=[],
                                   columns=[])

        # Parse CSV content into a DataFrame
        try:
            df = pd.read_csv(StringIO(csv_content))
        except pd.errors.EmptyDataError:
            logging.warning(f"Playlist {file_name} contains no parseable CSV data")
            return render_template('view_playlist.html',
                                   file_name=file_name,
                                   data=[],
                                   columns=[])

        # Convert DataFrame to list of dictionaries for template
        data = df.to_dict('records')
        columns = df.columns.tolist()

        return render_template('view_playlist.html',
                           file_name=file_name,
                           data=data,
                           columns=columns)
    except Exception as e:
        logging.error(f"Error viewing playlist {file_name}: {e}")
        flash(f"Error viewing playlist: {str(e)}", 'error')
        return redirect(url_for('list_playlists'))

if __name__ == '__main__':
    # In development, use flask run command instead
    # This will only be used when running python app.py directly
    app.run(host='0.0.0.0', port=8001, debug=True)
