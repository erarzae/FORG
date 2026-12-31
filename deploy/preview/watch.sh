#!/bin/bash
# Ends a part of FORG that runs but no longer answers; the supervisor then starts it again.
# A part that has crashed is started again without this.
set -uo pipefail
declare -A url=([api]=http://127.0.0.1:8000/healthz [web]=http://127.0.0.1:8080/healthz)
declare -A failed=([api]=0 [web]=0)
sleep 60  # Both need time to start.
while true; do
  for name in api web; do
    if curl -fsS -m 10 -o /dev/null "${url[$name]}" 2>/dev/null; then
      failed[$name]=0
    elif ((++failed[$name] >= 3)); then
      echo "forg-$name does not answer and is restarted."
      pkill -TERM -u "forg-$name"
      sleep 20
      pkill -KILL -u "forg-$name"
      failed[$name]=0
    fi
  done
  sleep 20
done
