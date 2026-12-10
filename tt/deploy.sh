#!/usr/bin/env bash
# Deploy the app to CapRover: clone the repo at origin/main on the server, build that
# exact commit, then roll the swarm service to it. Git stays the source of truth.
set -euo pipefail

HOST="${HOST:-linode}"
APP="${APP:-tiktok-shuffle}"
REPO="${REPO:-https://github.com/AskYous/tiktok-shuffle.git}"
DIR="${DIR:-/opt/tiktok-shuffle}"

ssh "$HOST" "set -e
  sudo mkdir -p $DIR
  cd $DIR
  if [ ! -d .git ]; then sudo rm -rf ./* ./.[!.]* 2>/dev/null || true; git clone -q $REPO .; fi
  git fetch -q origin
  git reset --hard -q origin/main
  TAG=\$(git rev-parse --short HEAD)
  echo \"building \$TAG (\$(git log -1 --pretty=%s))\"
  docker build -q -t img-captain-$APP:\$TAG -t img-captain-$APP:latest .
  docker service update --image img-captain-$APP:\$TAG --force --detach $APP >/dev/null
  echo \"deployed \$TAG\"
"
