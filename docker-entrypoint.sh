#!/bin/sh
set -eu

mkdir -p "$XBM_DATA"
CONFIG="$XBM_DATA/config.toml"
if [ ! -f "$CONFIG" ]; then
  cat > "$CONFIG" <<EOF
[data]
root = "$XBM_DATA/library"

[download]
workers = 2
max_retries = 5
EOF
fi

exec xbm --config "$CONFIG" "$@"
