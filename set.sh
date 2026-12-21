#!/usr/bin/env bash
# Change settings in .env:   bash set.sh KEY=VALUE [KEY=VALUE ...]   then restart with: bash run.sh
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV="$DIR/.env"
touch "$ENV"
for kv in "$@"; do
  k="${kv%%=*}"; v="${kv#*=}"; k="$(echo "$k" | tr a-z A-Z)"
  case "$k" in *[!A-Z0-9_]*|"") echo "skipped: $kv"; continue;; esac
  if grep -q "^$k=" "$ENV"; then
    sed -i "s|^$k=.*|$k=$v|" "$ENV"
  else
    echo "$k=$v" >> "$ENV"
  fi
  echo "set $k=$v"
done
