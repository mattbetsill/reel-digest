#!/bin/sh
# /tmp is a fresh tmpfs on every start, so create HOME and the cache dir before running.
set -e
mkdir -p "$HOME" "$XDG_CACHE_HOME"
exec reel-digest "$@"
