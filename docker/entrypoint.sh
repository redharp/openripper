#!/bin/sh
set -eu

if [ "${1:-}" = "openripper" ]; then
  alembic upgrade head
fi
exec "$@"
