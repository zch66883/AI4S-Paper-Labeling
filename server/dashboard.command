#!/bin/sh
# Connect through the profile imported in the desktop app.
set -eu
app="${AI4S_APP:-/Applications/AI4S 论文标注.app}"
script="$app/Contents/Resources/client/scripts/portal.py"
if [ ! -f "$script" ]; then script="$(cd "$(dirname "$0")"/../scripts && pwd)/portal.py"; fi
case "${1:-}" in
    --stop) exec python3 -B "$script" disconnect ;;
    --start|"") python3 -B "$script" connect ;;
    *) echo 'Usage: dashboard.command [--start|--stop]' >&2; exit 2 ;;
esac
url=http://127.0.0.1:18080/
printf '%s\n' "$url"
if [ "${1:-}" != "--start" ]; then /usr/bin/open "$url"; fi
