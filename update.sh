#!/usr/bin/env sh
# Pull the latest code and rebuild. Run from this folder:  ./update.sh
# Your .env, config.yaml and state/ (journal, kill switch) are not touched.
set -e
git pull --ff-only
[ -f config.yaml ] || cp config.example.yaml config.yaml
docker compose up -d --build
