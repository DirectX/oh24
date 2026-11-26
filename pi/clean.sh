#!/usr/bin/env bash
# Ротация карты: держит /srv/cams/video в квоте MAX_MB и MINFREE_MB.
# Безопасность данных: сначала удаляются только те сегменты, что уже
# присутствуют на NAS с тем же размером; при нехватке уже-скопированных
# (например, NAS лежит) удаляет самые старые с предупреждением.
set -u
source /srv/cams/limits 2>/dev/null
MAX_MB=${MAX_MB:-95000}
MINFREE_MB=${MINFREE_MB:-6000}
ROOT=/srv/cams/video
BK=/srv/cams/backup/oh24-cams
mounted=0; mountpoint -q /srv/cams/backup && mounted=1

over(){
  local used free
  used=$(du -sm -- "$ROOT" 2>/dev/null | cut -f1); used=${used:-0}
  free=$(df -k --output=avail "$ROOT" 2>/dev/null | tail -1 | tr -d ' '); free=${free:-0}
  [ "$used" -gt $((MAX_MB * 1024)) ] || [ "$free" -lt $((MINFREE_MB * 1024)) ]
}
offloaded(){
  local f=$1 name day
  [ "$mounted" = 1 ] || return 1
  name=$(basename "$f")
  day=$(printf '%s' "$name" | grep -oE '_[0-9]{8}_' | tr -d '_')
  [ ${#day} -eq 8 ] || return 1
  local d="$BK/${day:0:4}-${day:4:2}-${day:6:2}/$name"
  [ -f "$d" ] && [ "$(stat -c%s "$d" 2>/dev/null)" = "$(stat -c%s "$f")" ]
}
mapfile -t FILES < <(find "$ROOT" -maxdepth 1 -type f -name '*.ts' -printf '%T@ %p\n' 2>/dev/null | sort -n | cut -d' ' -f2-)
# проход 1: удаляем только подтверждённые на NAS
for f in "${FILES[@]}"; do
  over || break
  if offloaded "$f"; then rm -f "$f"; echo "$(date '+%F %T') ротация: удалён (есть на NAS) $f"; fi
done
# проход 2: если всё ещё не влезаем — старый хлам догружаем с предупреждением
if over; then
  echo "$(date '+%F %T') ВНИМАНИЕ: квота переполнена, а на NAS не всего — удаляем старейшее без подтверждения"
  for f in "${FILES[@]}"; do
    over || break
    if [ ! -f "$f" ]; then continue; fi
    if ! offloaded "$f"; then rm -f "$f"; echo "$(date '+%F %T') ротация: УДАЛЁН БЕЗ КОПИИ НА NAS $f"; fi
  done
fi
find "$ROOT" -mindepth 1 -type d -empty -delete 2>/dev/null
exit 0
