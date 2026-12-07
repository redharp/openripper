#!/bin/sh
set -eu

data_dir="${OPENRIPPER_MAKEMKV_DATA_DIR:-/config/data}"
mkdir -p "${HOME}/.MakeMKV" "$data_dir"
conf="${HOME}/.MakeMKV/settings.conf"
tmp="${conf}.tmp.$$"

(
  umask 077
  if [ -f "$conf" ]; then
    grep -vE '^[[:space:]]*app_DataDir[[:space:]]*=' "$conf" > "$tmp" || true
  else
    : > "$tmp"
  fi
  printf 'app_DataDir = "%s"\n' "$data_dir" >> "$tmp"

  if [ -n "${OPENRIPPER_MAKEMKV_KEY:-}" ]; then
    tmp2="${conf}.tmp2.$$"
    grep -vE '^[[:space:]]*app_Key[[:space:]]*=' "$tmp" > "$tmp2" || true
    printf 'app_Key = "%s"\n' "$OPENRIPPER_MAKEMKV_KEY" >> "$tmp2"
    mv "$tmp2" "$tmp"
  fi

  case "$(printf '%s' "${OPENRIPPER_MAKEMKV_OFFLINE:-}" | tr '[:upper:]' '[:lower:]')" in
    1|true|yes|on)
      tmp3="${conf}.tmp3.$$"
      grep -vE '^[[:space:]]*app_UpdateEnable[[:space:]]*=' "$tmp" > "$tmp3" || true
      printf 'app_UpdateEnable = "0"\n' >> "$tmp3"
      mv "$tmp3" "$tmp"
      ;;
    0|false|no|off)
      tmp3="${conf}.tmp3.$$"
      grep -vE '^[[:space:]]*app_UpdateEnable[[:space:]]*=' "$tmp" > "$tmp3" || true
      printf 'app_UpdateEnable = "1"\n' >> "$tmp3"
      mv "$tmp3" "$tmp"
      ;;
  esac

  chmod 0600 "$tmp"
  mv "$tmp" "$conf"
)

# Expose MakeMKV's Docker data_dir key files where openripper-engine auto-discovers them.
for keyfile in _private_data.tar KEYDB.cfg; do
  if [ -f "${data_dir}/${keyfile}" ] && [ ! -e "${HOME}/.MakeMKV/${keyfile}" ]; then
    ln -s "${data_dir}/${keyfile}" "${HOME}/.MakeMKV/${keyfile}"
  fi
done

if [ "${1:-}" = "openripper" ]; then
  alembic upgrade head
fi
exec "$@"
