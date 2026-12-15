#!/bin/sh
# Start the app as the unprivileged "app" user.
#
# The container starts as root only for this step. Images before this one ran the app
# as root, so production's ./data volume holds root-owned files - among them the
# Spotify token, mode 0600 - that "app" could neither read nor replace. Handing the
# volume over on every start fixes those once and keeps fixing anything a root
# `docker exec` leaves behind; on an already-migrated volume it changes nothing.
#
# setpriv then drops to "app" before exec, so uWSGI's master and workers never run as
# root. Started with --user (not as root), the script just runs the command.
set -e

if [ "$(id -u)" = "0" ]; then
    chown -R app:app /var/data /app/logs
    # setpriv keeps the environment, so HOME would still say /root. The
    # latest-user-agents cache lives under HOME and must be writable.
    export HOME=/home/app
    exec setpriv --reuid=app --regid=app --init-groups "$@"
fi

exec "$@"
