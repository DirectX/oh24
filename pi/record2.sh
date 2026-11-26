#!/usr/bin/env bash
# Запись одной камеры onlinehome24 в непрерывные HLS-сегменты по 10 минут.
# Использование: record2.sh <ID>; список камер: /srv/cams/cameras.list (OK|ID|Имя|URL)
set -u
ID="$1"
line=$(grep -E "\|${ID}\|" /srv/cams/cameras.list | grep -v '^ *#' | head -1)
[ -z "$line" ] && { echo "камера ${ID} не найдена в /srv/cams/cameras.list"; exit 2; }
IFS='|' read -r _ ID_NUM NAME URL <<<"$line"
SAFE=${NAME// /_}
DIR="/srv/cams/video"
LOG="/srv/cams/logs/${SAFE}.log"
mkdir -p "$DIR" /srv/cams/logs
while :; do
  ffmpeg -hide_banner -loglevel warning -rw_timeout 15000000 \
    -i "$URL" -c copy -f segment -segment_time 600 -reset_timestamps 1 \
    -strftime 1 "$DIR/${SAFE}_%Y%m%d_%H%M%S.ts" >>"$LOG" 2>&1
  rc=$?
  echo "$(date '+%F %T') ${NAME}: ffmpeg завершился (rc=${rc}), рестарт через 5с" >>"$LOG"
  tail -c 2000000 "$LOG" >"$LOG.t" 2>/dev/null && mv "$LOG.t" "$LOG"
  sleep 5
done
