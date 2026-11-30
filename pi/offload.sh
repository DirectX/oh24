#!/usr/bin/env bash
# КОПИРУЕТ закрытые сегменты с microSD на SMB-шару (NAS), оставляя их на карте.
# Удаление с карты — задача ротатора (clean.sh): карта = буфер ~1.5 суток,
# NAS = постоянный архив. «Закрытый» = не менялся > STALE_SEC секунд.
set -u
SRC=/srv/cams/video
DST=/srv/cams/backup/oh24-cams
STALE_SEC=900
LOG(){ echo "$(date '+%F %T') $*" >> /srv/cams/logs/offload.log; }
# (было: echo в stdout -> systemd-journal; на этом образе journal volatile
#  (orangepi-ramlog) и стирается каждым ребутом — диагностика терялась)
mountpoint -q /srv/cams/backup || { LOG "шара не примонтирована — пропуск"; exit 0; }
mkdir -p "$DST"
copied=0; skipped=0; failed=0; bytes=0
while IFS= read -r f; do
  name=$(basename "$f")
  [ "${name%.part}" != "$name" ] && continue
  day=$(printf '%s' "$name" | grep -oE '_[0-9]{8}_' | tr -d '_')
  [ ${#day} -eq 8 ] || { LOG "имя без даты, пропуск: $name"; continue; }
  tdir="$DST/${day:0:4}-${day:4:2}-${day:6:2}"
  mkdir -p "$tdir"
  sz=$(stat -c%s "$f")
  if [ -f "$tdir/$name" ] && [ "$(stat -c%s "$tdir/$name")" = "$sz" ]; then
    skipped=$((skipped+1)); continue
  fi
  if cp -p "$f" "$tdir/$name.tmp" && [ "$(stat -c%s "$tdir/$name.tmp")" = "$sz" ]; then
    mv -f "$tdir/$name.tmp" "$tdir/$name"
    copied=$((copied+1)); bytes=$((bytes+sz))
  else
    rm -f "$tdir/$name.tmp"; LOG "сбой копирования: $name"; failed=$((failed+1))
  fi
done < <(find "$SRC" -maxdepth 1 -type f -name '*.ts' ! -newermt "-${STALE_SEC} seconds")
LOG "скопировано: $copied файлов ($((bytes/1048576)) МБ), уже было на NAS: $skipped, сбоев: $failed"
