#!/bin/bash
# Starts one part of FORG: run.sh api|web, or a Python tool with the API's settings and
# account: run.sh tool -m <module> ... The supervisor runs it as root. It reads that
# part's settings, then gives up root for good before any code of FORG runs.
set -euo pipefail
name=$1
shift
case $name in
api)
  cd /var/lib/forg
  command=(/opt/forg/current/venv/bin/uvicorn forg_api.main:app --host 127.0.0.1 --port 8000
    --workers 1 --timeout-graceful-shutdown 15)
  ;;
tool)
  # The source tree holds FORG's synthetic repositories, which the installed package does not.
  name=api
  install -d -m 700 -o forg-api -g forg-api /var/lib/forg/tool
  cd /var/lib/forg/tool
  command=(/usr/bin/env HOME=/var/lib/forg/tool PYTHONPATH=/opt/forg/current/apps/api/src
    /opt/forg/current/venv/bin/python "$@")
  ;;
web)
  cd /opt/forg/current/apps/web
  command=(/opt/forg/bin/node ../../node_modules/next/dist/bin/next start -H 0.0.0.0 -p 8080)
  ;;
*) echo "Unknown part." >&2; exit 2 ;;
esac
# Nothing of the supervisor's own environment goes on.
for variable in $(compgen -e); do unset "$variable"; done
export PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 HOME=/nonexistent PYTHONUNBUFFERED=1 \
  PYTHONDONTWRITEBYTECODE=1 NODE_ENV=production NEXT_TELEMETRY_DISABLED=1
set -a
. "/etc/forg/$name.env"
set +a
exec /usr/bin/setpriv --reuid="forg-$name" --regid="forg-$name" --init-groups \
  --no-new-privs --inh-caps=-all --bounding-set=-all -- "${command[@]}"
