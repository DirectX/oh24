#!/usr/bin/env bash
# Бэкап SQLite+JPEG базы лиц на NAS. Локальная база — источник истины.
set -u
SRC=/srv/cams/faces
DST=/srv/cams/backup/oh24-faces
LOG(){ echo "$(date '+%F %T') $*"; }
mountpoint -q /srv/cams/backup || { LOG "NAS не примонтирован — пропуск"; exit 0; }
mkdir -p "$DST"
# консистентный слепок через .backup-функцию sqlite
sqlite3 "$SRC/faces.db" ".backup '$SRC/faces.snapshot.db'" 2>/dev/null || { LOG "sqlite3 нет/ошибка — архивируем как есть"; }
tar -C "$SRC" -czf "$DST/faces_$(date +%Y-%m-%d).tar.gz" \
    --warning=no-file-changed faces.db faces.snapshot.db persons shots 2>/dev/null
rm -f "$SRC/faces.snapshot.db"
# храним 14 ночей
ls -1t "$DST"/faces_*.tar.gz 2>/dev/null | tail -n +15 | xargs -r rm -f
LOG "бэкап: $(du -sh "$DST/faces_$(date +%Y-%m-%d).tar.gz" 2>/dev/null | cut -f1) -> $DST"
