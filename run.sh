#!/usr/bin/env sh
set -eu

cd -- "$(dirname -- "$0")"
for directory in .venv venv; do
    if [ -x "$directory/bin/python" ]; then
        exec "$directory/bin/python" run.py "$@"
    fi
done
exec python3 run.py "$@"
