#!/bin/sh
# Runtime UID/GID adjustment for collector user
# Runs as root, then drops to collector user

set -e

PUID=${PUID:-1000}
PGID=${PGID:-1000}

# Adjust group ID if changed
if [ "$(id -g collector)" != "$PGID" ]; then
    groupmod -o -g "$PGID" collector
fi

# Adjust user ID if changed
if [ "$(id -u collector)" != "$PUID" ]; then
    usermod -o -u "$PUID" collector
fi

# Fix ownership of data directory (in case UID/GID changed)
chown -R collector:collector /data /app

# Drop to collector user and execute the command
exec gosu collector "$@"