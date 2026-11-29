#!/bin/sh
set -eu

mkdir -p "${HOME}/.MakeMKV" /config/data
conf="${HOME}/.MakeMKV/settings.conf"
tmp="${conf}.tmp.$$"

(
  umask 077
  if [ -f "$conf" ]; then
    grep -vE '^[[:space:]]*app_DataDir[[:space:]]*=' "$conf" > "$tmp" || true
  else
    : > "$tmp"
  fi
  printf 'app_DataDir = "/config/data"\n' >> "$tmp"

  if [ -n "${OPENRIPPER_MAKEMKV_KEY:-}" ]; then
    tmp2="${conf}.tmp2.$$"
    grep -vE '^[[:space:]]*app_Key[[:space:]]*=' "$tmp" > "$tmp2" || true
    printf 'app_Key = "%s"\n' "$OPENRIPPER_MAKEMKV_KEY" >> "$tmp2"
    mv "$tmp2" "$tmp"
  fi

  chmod 0600 "$tmp"
  mv "$tmp" "$conf"
)

if [ "${1:-}" = "openripper" ]; then
  alembic upgrade head
fi
exec "$@"
