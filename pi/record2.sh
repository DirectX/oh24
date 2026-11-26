#!/usr/bin/env bash
# Запись одной камеры onlinehome24: ОДИН потребитель CDN, два выхода:
#   1) сегменты по 10 мин на карту (архив, -c copy)
#   2) скользящее HLS-окно 4-сек сегментов в /dev/shm (near-live для плеера)
# Исторические грабли:
#   * два ffmpeg на один поток = CDN троттлит (дыры в PTS) -> один процесс;
#   * `-map 0` тащил вторую программу оператора (4 потока) -> MSE: bufferAppendError
#     -> явный отбор 0:v:0 / 0:a:0?;
#   * окна без independent_segments -> старт с серединного сегмента падал -> флаг;
#   * перекодировка x264 для вертикалок ломала окно в MSE и жрала 2 ядра -> copy.
# Использование: record2.sh <ID>; список камер: /srv/cams/cameras.list (OK|ID|Имя|URL)
set -u
ID="$1"
line=$(grep -E "\|${ID}\|" /srv/cams/cameras.list | grep -v '^ *#' | head -1)
[ -z "$line" ] && { echo "камера ${ID} не найдена в /srv/cams/cameras.list"; exit 2; }
IFS='|' read -r _ ID_NUM NAME URL <<<"$line"
SAFE=${NAME// /_}
DIR="/srv/cams/video"
RAM="/dev/shm/live/${SAFE}"
LOG="/srv/cams/logs/${SAFE}.log"
mkdir -p "$DIR" "$RAM" /srv/cams/logs
while :; do
  rm -f "$RAM"/seg_*.ts "$RAM"/index.m3u8
  ffmpeg -hide_banner -loglevel warning -rw_timeout 15000000 \
    -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 \
    -i "$URL" \
    -map 0:v:0 -map 0:a:0? -c copy -f segment -segment_time 600 -reset_timestamps 1 -strftime 1 \
      "$DIR/${SAFE}_%Y%m%d_%H%M%S.ts" \
    -map 0:v:0 -map 0:a:0? -c copy -f hls -hls_time 4 -hls_list_size 30 -hls_allow_cache 0 \
      -hls_flags delete_segments+independent_segments \
      -hls_segment_filename "$RAM/seg_%03d.ts" \
      "$RAM/index.m3u8" \
    >>"$LOG" 2>&1
  rc=$?
  echo "$(date '+%F %T') ${NAME}: ffmpeg завершился (rc=${rc}), рестарт через 5с" >>"$LOG"
  tail -c 2000000 "$LOG" >"$LOG.t" 2>/dev/null && mv "$LOG.t" "$LOG"
  sleep 5
done
