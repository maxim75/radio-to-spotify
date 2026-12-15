# Stage 1: build the React bundle. static/dist is gitignored, so it must be built
# here rather than copied from the build context.
FROM node:22-slim AS frontend

WORKDIR /build/static

COPY static/package.json static/package-lock.json ./
RUN npm ci

COPY static/tsconfig.json static/tsconfig.node.json static/vite.config.ts ./
COPY static/placeholder-album.png ./
COPY static/ts ./ts
RUN npm run build

# Stage 2: the application image
FROM python:3.13

# Install uv
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /uvx /bin/

WORKDIR /app

# The app runs as this unprivileged user; docker-entrypoint.sh drops to it. A fixed
# uid, so files on the host's ./data volume have a stable owner across rebuilds. The
# home directory is for the latest-user-agents cache, which lives under $HOME.
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --create-home --home-dir /home/app \
       --shell /usr/sbin/nologin app

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    # The image sets no locale, so Python would default to ASCII and choke on the
    # Cyrillic track names the moment anything opens a file without an explicit encoding.
    PYTHONUTF8=1

# Install dependencies first so this layer is cached independently of source changes
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --locked --no-dev --group prod

# Put the project venv on PATH so uwsgi/python resolve without `uv run`
ENV PATH="/app/.venv/bin:$PATH"

# Copy the Python scripts
COPY *.py ./
# The station -> playlist config: *.py above does not match it, and without it
# CONFIG_PATH points at a file that does not exist in the image (station_playlists.py
# then serves an empty mapping and the batch endpoint 400s for every station).
COPY station_playlists.json ./

# Jinja templates and the built frontend the app serves (Flask is configured with
# static_folder='static/dist'). Without these every page 500s with TemplateNotFound.
COPY templates/ ./templates/
COPY --from=frontend /build/static/dist ./static/dist

# The only places the app writes: its log directory and the data volume. /app itself
# stays root-owned and read-only to the app.
RUN mkdir -p /app/logs /var/data && chown app:app /app/logs /var/data

# Keep the station config on the volume even when the container is started without
# docker-compose: /app is not writable by the app user, so the default path there
# could never be saved. docker-compose.yaml sets the same value.
ENV STATION_PLAYLISTS_CONFIG=/var/data/station_playlists.json

COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod 0755 /usr/local/bin/docker-entrypoint.sh
# Starts as root only to hand the volume to "app", then runs CMD as "app".
ENTRYPOINT ["docker-entrypoint.sh"]

# Declare the port so reverse proxies (Traefik/Caddy) can discover the backend
EXPOSE 8001

# Probe through the WSGI stack so a wedged worker is reported unhealthy, not just a
# dead process. Uses python rather than curl so it does not depend on the base image
# shipping one.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8001/health', timeout=4).status == 200 else 1)"

# -p 1 --threads 8: ONE process, many threads. Playlist progress lives in a dict in
#   the worker that started the job (spotify_playlist.py), so with several processes a
#   poll landed on a worker that had never seen the task and answered 404 - the browser
#   read that as "the job failed" while it was in fact running fine next door. One
#   address space is what makes the poll find its task. Threads rather than processes
#   cost nothing here because every job is I/O-bound: it waits on Spotify and S3, never
#   on CPU. Raising -p again reintroduces the bug.
# --lazy-apps: load the app in each worker AFTER forking. Loading pre-fork leaves the
#   APScheduler and logging locks held in the children, which can deadlock workers.
# --enable-threads: the playlist create/merge endpoints run work in threading.Thread.
# --buffer-size / --http-buffer-size: the default request buffer is far too small for
#   this app. uWSGI does not answer an oversized request, it closes the connection, so
#   the proxy in front reports a bare "502 Bad Gateway" with nothing in the app log.
#   Two requests here routinely exceed the default: the Spotify OAuth callback, whose
#   ?code= is several hundred characters on top of normal browser headers, and every
#   request made after authenticating, because the session cookie carries the Spotify
#   token. Both buffers are set: --buffer-size covers the workers, --http-buffer-size
#   the HTTP router that --http spawns, and the router rejects the request first.
# CMD ["python", "app.py"]
CMD ["uwsgi", "--http", "0.0.0.0:8001", "--master", "--lazy-apps", "--enable-threads", \
     "--buffer-size", "32768", "--http-buffer-size", "32768", \
     "-p",  "1", "--threads", "8", "-w", "app:app"]
