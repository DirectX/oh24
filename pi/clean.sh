#!/usr/bin/env bash
# Ротация карты: держит /srv/cams/video в квоте MAX_MB и не даёт free упасть ниже MINFREE_MB.
#
# Безопасность данных:
#   1) удаляются ТОЛЬКО файлы, подтверждённые на NAS (тот же размер) — проход 1;
#   2) если их не хватило — старейшие без копии на NAS, но с предупреждением (проход 2);
#   3) НИКОГДА не трогаются файлы моложе STALE_SEC: их пишет рекордер, и они ещё
#      не переданы offload'у. Раньше список сортировался по mtime и проход 2 мог
#      удалить СВЕЖИЙ (открытый) файл при заполненной карте.
#
# История ошибок (2026-11-30): over() сравнивал used (МБ) с MAX_MB*1024 (КБ) —
# квота не срабатывала никогда; free (КБ) сравнивался с MINFREE_MB*1024 — срабатывал
# случайно и обрывал цикл после первого удаления. Карта дошла до 107 ГБ при квоте
# 95 и 5.9 ГБ свободных (рост 58 ГБ/сутки = заполнение за часы). Также du -sm на
# каждой итерации цикла делал ротацию квадратичной по числу файлов — теперь used
# считается один раз и уменьшается инкрементально.
#
# Лог — в файл, не в systemd-journal: на этом образе journal volatile
# (orangepi-ramlog), записи стираются каждым ребутом, и диагностика «запускался ли
# clean» давала ложный «никогда».
set -u
source /srv/cams/limits 2>/dev/null
MAX_MB=${MAX_MB:-95000}
MINFREE_MB=${MINFREE_MB:-6000}
STALE_SEC=${STALE_SEC:-900}          # файл моложе 15 мин = пишется/не оффлоаден
ROOT=/srv/cams/video
BK=/srv/cams/backup/oh24-cams
LOG=/srv/cams/logs/clean.log
mkdir -p /srv/cams/logs

log(){ echo "$(date '+%F %T') $*" >>"$LOG"; }
mounted=0; mountpoint -q /srv/cams/backup && mounted=1

used=$(du -sm -- "$ROOT" 2>/dev/null | cut -f1); used=${used:-0}
free_kb=$(df -k --output=avail "$ROOT" 2>/dev/null | tail -1 | tr -d ' '); free_kb=${free_kb:-0}
free_mb=$((free_kb / 1024))

over(){ [ "$used" -gt "$MAX_MB" ] || [ "$free_mb" -lt "$MINFREE_MB" ]; }
over || exit 0
log "старт: used=${used}МБ free=${free_mb}МБ (квота MAX=${MAX_MB}МБ MINFREE=${MINFREE_MB}МБ, NAS=$mounted)"

# кандидаты: старше STALE_SEC, от самых старых к свежим
mapfile -t FILES < <(find "$ROOT" -maxdepth 1 -type f -name '*.ts' -mmin +$((STALE_SEC / 60)) \
    -printf '%T@ %s %p\n' 2>/dev/null | sort -n | cut -d' ' -f3-)

offloaded(){
  local f=$1 sz=$2 name day d
  [ "$mounted" = 1 ] || return 1
  name=$(basename "$f")
  day=$(printf '%s' "$name" | grep -oE '_[0-9]{8}_' | tr -d '_')
  [ ${#day} -eq 8 ] || return 1
  d="$BK/${day:0:4}-${day:4:2}-${day:6:2}/$name"
  [ -f "$d" ] && [ "$(stat -c%s "$d" 2>/dev/null)" = "$sz" ]
}

del(){ # $1=путь, $2=размер в байтах
  rm -f "$1" || return 1
  used=$((used - $2 / 1048576))
  free_mb=$((free_mb + $2 / 1048576))
}

# проход 1: только подтверждённые на NAS
n1=0
for f in "${FILES[@]}"; do
  over || break
  sz=$(stat -c%s "$f" 2>/dev/null) || continue
  if offloaded "$f" "$sz"; then
    del "$f" "$sz" && { n1=$((n1+1)); log "удалён (есть на NAS): $(basename "$f")"; }
  fi
done
# проход 2: всё ещё не влезаем — догружаем старейшее без копии (с предупреждением)
n2=0
if over; then
  log "ВНИМАНИЕ: подтверждённых на NAS не хватило (used=${used}МБ free=${free_mb}МБ) — удаляем старейшее без копии"
  for f in "${FILES[@]}"; do
    over || break
    sz=$(stat -c%s "$f" 2>/dev/null) || continue
    if ! offloaded "$f" "$sz"; then
      del "$f" "$sz" && { n2=$((n2+1)); log "УДАЛЁН БЕЗ КОПИИ НА NAS: $(basename "$f")"; }
    fi
  done
fi
find "$ROOT" -mindepth 1 -type d -empty -delete 2>/dev/null
log "итог: удалено NAS-подтв.=$n1, без-копии=$n2; used=${used}МБ free=${free_mb}МБ"
tail -c 1000000 "$LOG" >"$LOG.t" 2>/dev/null && mv "$LOG.t" "$LOG"
exit 0
