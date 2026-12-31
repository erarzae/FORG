#!/bin/bash
# Runs inside the Sprite as root, one step per call. It sees no secret.
#   setup.sh system | python | packages <release> | web <release> <https origin> | activate <release>
set -euo pipefail
umask 022
export HOME=/root
root=/opt/forg upload=/home/sprite/.forg-upload
step=$1 release=${2:-} origin=${3:-}
if [ -n "$release" ]; then
  [[ $release =~ ^[0-9]{8}-[0-9]{6}$ ]] || { echo "Bad release name." >&2; exit 2; }
  here=$root/releases/$release
fi

as_web() {
  setpriv --reuid=forg-web --regid=forg-web --init-groups --no-new-privs \
    env -i PATH="$root/bin:/usr/bin:/bin" \
    HOME="$here/.build-home" LANG=C.UTF-8 "$@"
}

case $step in
system)
  missing=()
  command -v node >/dev/null && [ "$(node -p 'process.versions.node.split(".")[0]')" -ge 20 ] || missing+=(nodejs npm)
  /usr/bin/python3 -c 'import sys, venv, ensurepip; assert sys.version_info >= (3, 11)' 2>/dev/null \
    || missing+=(python3 python3-venv)
  for tool in curl setpriv; do command -v $tool >/dev/null || missing+=($tool); done
  if [ ${#missing[@]} -gt 0 ]; then
    apt-get update -q && DEBIAN_FRONTEND=noninteractive apt-get install -yq "${missing[@]}"
  fi
  # One account for each process: the web app can read neither the database nor its keys.
  for name in forg-api forg-web; do
    id "$name" >/dev/null 2>&1 || useradd --system --user-group --no-create-home --shell /usr/sbin/nologin "$name"
  done
  install -d -m 755 $root $root/bin $root/releases
  install -d -m 700 /etc/forg
  install -d -m 700 -o forg-api -g forg-api /var/lib/forg /var/lib/forg/snapshots
  # A copy that only root can change. The command may be a version manager's launcher, so
  # Node.js itself says where it is.
  node=$(cd / && node -p process.execPath)
  npm=$(dirname "$(dirname "$node")")/lib/node_modules/npm
  [ -f "$npm/bin/npm-cli.js" ] || npm=/usr/share/nodejs/npm
  [ -f "$npm/bin/npm-cli.js" ]
  install -m 755 "$node" $root/bin/node.new && mv -T $root/bin/node.new $root/bin/node
  rm -rf $root/npm && cp -rL --no-preserve=ownership "$npm" $root/npm
  printf '#!/bin/sh\nexec %s/bin/node %s/npm/bin/npm-cli.js "$@"\n' $root $root > $root/bin/npm
  chmod 755 $root/bin/npm
  setpriv --reuid=forg-web --regid=forg-web --init-groups $root/bin/node --version
  setpriv --reuid=forg-api --regid=forg-api --init-groups /usr/bin/python3 --version
  ;;
packages)
  [ ! -e "$here" ] || { echo "This release exists already." >&2; exit 1; }
  install -d -m 755 "$here"
  tar -xzf "$upload/source.tar.gz" -C "$here" --no-same-owner
  rm "$upload/source.tar.gz"
  /usr/bin/python3 -m venv "$here/venv"
  "$here/venv/bin/pip" install -q --disable-pip-version-check --only-binary=:all: \
    -c "$here/deploy/preview/constraints.txt" setuptools wheel
  "$here/venv/bin/pip" install -q --disable-pip-version-check --no-build-isolation \
    -c "$here/deploy/preview/constraints.txt" "$here/apps/api"
  # Packages may run code of their own, so this account, which can read no secret, installs
  # them and builds with them.
  chown -R forg-web:forg-web "$here/package.json" "$here/package-lock.json" "$here/apps/web"
  install -d -o forg-web -g forg-web "$here/node_modules" "$here/.build-home"
  cd "$here" && as_web npm ci --no-audit --no-fund --loglevel=error
  ;;
web)
  [[ $origin =~ ^https://[a-z0-9.-]+$ ]] || { echo "Bad origin." >&2; exit 2; }
  cd "$here/apps/web"
  # Next.js writes these two addresses into the build.
  as_web NEXT_TELEMETRY_DISABLED=1 NEXT_PUBLIC_API_URL=http://127.0.0.1:8000 \
    NEXT_PUBLIC_WORKOS_REDIRECT_URI="$origin/callback" npm run build
  # From here on the process may write its image cache and nothing else.
  rm -rf "$here/.build-home"
  chown -R -h root:root "$here"
  install -d .next/cache && chown -R -h forg-web:forg-web .next/cache
  ;;
activate)
  [ -x "$here/venv/bin/uvicorn" ] && [ -f "$here/apps/web/.next/BUILD_ID" ]
  install -m 755 "$here/deploy/preview/run.sh" "$here/deploy/preview/watch.sh" $root/bin/
  ln -sfn "$here" $root/current.new && mv -T $root/current.new $root/current
  readlink $root/current
  ;;
secrets)
  # Uploaded as files, so that no value is ever part of a command.
  for name in api web; do
    install -m 600 -o root -g root "$upload/$name.env" "/etc/forg/$name.env"
  done
  rm "$upload/api.env" "$upload/web.env"
  stat -c '%a %U %n' /etc/forg/*.env
  ;;
*) echo "Unknown step." >&2; exit 2 ;;
esac
