#!/usr/bin/env bash
# КОПИРУЕТ закрытые сегменты с microSD на SMB-шару (NAS), оставляя их на карте.
# Удаление с карты — задача ротатора (clean.sh): карта = буфер ~1.5 суток,
# NAS = постоянный архив. «Закрытый» = не менялся > STALE_SEC секунд.
#
# КЛЮЧЕВОЕ (2026-11-30): проверка «файл уже на NAS?» делала stat через CIFS на
# КАЖДЫЙ кандидат, начиная с древнейших — а древнейшие уже скопированы. Цикл
# тратил ~6000 сетевых round-trip (2887 skip × 2 stat) и умирал посередине от
# ребута: за ночь 0 сводок «скопировано», бэклог не таял (43.9 ГБ). SMB быстр
# (8 МБ за 0.55 с) — тормозили именно мелкий stat-шторм. Теперь: ОДИН readdir на
# дневной каталог -> ассоциативный массив в памяти -> skip без сети.
set -u
SRC=/srv/cams/video
DST=/srv/cams/backup/oh24-cams
STALE_SEC=900
MAX_COPY=${MAX_COPY:-60}     # сколько НОВЫХ файлов за цикл: 6 циклов/час × 60 ≈
                             # 360 файлов/час (~9 ГБ) против 87/час записи — бэклог
                             # 45 ГБ разгребается за ~6ч, дальше с двукратным запасом
MAX_SCAN=${MAX_SCAN:-800}    # потолок кандидатов за цикл (защита от O(N) скана)
LOG(){ echo "$(date '+%F %T') $*" >> /srv/cams/logs/offload.log; }
mountpoint -q /srv/cams/backup || { LOG "шара не примонтирована — пропуск"; exit 0; }
mkdir -p "$DST"

# снимок того, что УЖЕ есть на NAS: basename -> 1 (readdir дёшев, stat дорог)
declare -A HAVE
for d in "$DST"/*/; do
  [ -d "$d" ] || continue
  # чистим осиротевшие .tmp от прошлых крахов
  find "$d" -maxdepth 1 -name '*.tmp' -mmin +10 -delete 2>/dev/null
  while IFS= read -r n; do HAVE["$n"]=1; done < <(find "$d" -maxdepth 1 -type f -name '*.ts' -printf '%f\n' 2>/dev/null)
done

copied=0; skipped=0; failed=0; bytes=0; scanned=0; truncated=0
# кандидаты: старше STALE_SEC, ОТ СТАРЕЙШИХ — порядок совпадает с clean.sh проход 2
while IFS= read -r f; do
  name=${f##*/}
  [ "${name%.part}" != "$name" ] && continue
  day=$(printf '%s' "$name" | grep -oE '_[0-9]{8}_' | tr -d '_')
  [ ${#day} -eq 8 ] || { LOG "имя без даты, пропуск: $name"; continue; }
  # уже на NAS — без сетевого stat
  if [ -n "${HAVE[$name]:-}" ]; then skipped=$((skipped+1)); continue; fi
  tdir="$DST/${day:0:4}-${day:4:2}-${day:6:2}"
  mkdir -p "$tdir"
  sz=$(stat -c%s "$f" 2>/dev/null) || continue
  ok=0
  for attempt in 1 2; do
    # БЕЗ -p: SMB не принимает mtime -> cp -p возвращает ненулевой код, и «успешно
    # скопированный» файл засчитывался бы сбоем (mv .tmp не происходил). Время
    # старта зашито в ИМЯ файла (strftime в record2.sh), а clean.sh сверяет РАЗМЕР —
    # mtime для ротации не нужен нигде.
    if cp "$f" "$tdir/$name.tmp" && [ "$(stat -c%s "$tdir/$name.tmp" 2>/dev/null)" = "$sz" ]; then
      mv -f "$tdir/$name.tmp" "$tdir/$name"
      HAVE["$name"]=1
      copied=$((copied+1)); bytes=$((bytes+sz)); ok=1; break
    fi
    rm -f "$tdir/$name.tmp"; sleep 2
  done
  if [ "$ok" = 0 ]; then LOG "сбой копирования (2 попытки): $name"; failed=$((failed+1)); fi
  [ "$copied" -ge "$MAX_COPY" ] && { truncated=1; break; }
  scanned=$((scanned+1))
  [ "$scanned" -ge "$MAX_SCAN" ] && { truncated=2; break; }
done < <(find "$SRC" -maxdepth 1 -type f -name '*.ts' ! -newermt "-${STALE_SEC} seconds" \
            -printf '%T@ %p\n' 2>/dev/null | sort -n | cut -d' ' -f2-)
LOG "скопировано: $copied ($((bytes/1048576)) МБ), уже на NAS: $skipped, сбоев: $failed, ${truncated:+лимит (truncated=$truncated) — продолжит следующий цикл}"
