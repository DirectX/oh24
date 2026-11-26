#!/usr/bin/env bash
# Near-live: скользящее HLS-окно в /dev/shm (RAM) из live-потока портала.
# Нативный HLS-мухсер: -hls_list_size держит ровно N последних сегментов,
# DeleteSegments сам удаляет выпавшие из окна файлы (RAM не растёт).
# Сегменты 4 с (keyframe в потоках каждые ~2 с) -> задержка ~4-8 с, старт мгновенный.
set -u
ID="$1"
line=$(grep -E "\|${ID}\|" /srv/cams/cameras.list | grep -v '^ *#' | head -1)
[ -z "$line" ] && { echo "камера ${ID} не найдена"; exit 2; }
IFS='|' read -r _ ID_NUM NAME URL <<<"$line"
SAFE=${NAME// /_}
DIR="/dev/shm/live/${SAFE}"
LOG="/srv/cams/logs/near_${SAFE}.log"
mkdir -p "$DIR"
while :; do
  rm -f "$DIR"/seg_*.ts "$DIR"/index.m3u8   # чистый старт (осиротевшие файлы не удалятся иначе)
  ffmpeg -hide_banner -loglevel warning \
    -rw_timeout 15000000 -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 \
    -i "$URL" \
    -c copy -f hls \
    -hls_time 4 -hls_list_size 12 -hls_allow_cache 0 \
    -hls_flags delete_segments \
    -hls_segment_filename "$DIR/seg_%03d.ts" \
    "$DIR/index.m3u8" >>"$LOG" 2>&1
  echo "$(date '+%F %T') near ${NAME}: ffmpeg завершился, рестарт через 3с" >>"$LOG"
  tail -c 500000 "$LOG" >"$LOG.t" 2>/dev/null && mv "$LOG.t" "$LOG"
  sleep 3
done
