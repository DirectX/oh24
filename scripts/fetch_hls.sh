#!/usr/bin/env bash
# Скачивает hls.min.js (зависимость плеера, не хранится в git).
set -e
cd "$(dirname "$0")/../pi"
curl -sfL -o hls.min.js https://cdn.jsdelivr.net/npm/hls.js@1.5.13/dist/hls.min.js
echo "OK: hls.min.js $(du -h hls.min.js | cut -f1)"
