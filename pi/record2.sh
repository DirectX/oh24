#!/usr/bin/env bash
# Запись одной камеры onlinehome24: ОДИН потребитель CDN, два выхода:
#   1) сегменты по 10 мин на карту (архив, -c copy, оригинал для доказательств)
#   2) скользящее HLS-окно 4-сек сегментов в /dev/shm (near-live для плеера)
#
# Вертикальные (лифтовые) потоки: оператор выбрасывает кадры в неподвижной сцене
# (лифт стоит между этажами) -> дыры 5-7 с в PTS, НЕ заканчивающиеся I-кадром.
# Stream-copy наследует дыры, браузерный MSE встаёт (VLC проглатывает).
# Лечение: программное декодирование + -vf fps=25 (заморозка последнего кадра —
# физически верно: картинка не менялась) + АППАРАТНОЕ кодирование h264_rkmpp
# (VENC RK3588, ~16xFHD — для 2 потоков запас порядка десятикратный).
# Нет rkmpp (сборка ещё не готова) -> откат на x264 ultrafast.
# Исторические грабли:
#   * два ffmpeg на один поток = CDN троттлит -> один процесс, два выхода;
#   * `-map 0` тащил вторую программу оператора -> bufferAppendError
#     -> явный отбор 0:v:0 / 0:a:0?;
#   * окна без independent_segments -> старт с серединного сегмента падал -> флаг.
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

# ffmpeg: предпочитаем rk-сборку с rkmpp; для copy-выходов она совместима
FF=/usr/bin/ffmpeg
if [ -x /opt/rkffmpeg/bin/ffmpeg ] && /opt/rkffmpeg/bin/ffmpeg -hide_banner -encoders 2>/dev/null | grep -q h264_rkmpp; then
  FF=/opt/rkffmpeg/bin/ffmpeg
fi
case "$NAME" in
  Лифт*)
    # декод программный (устойчив к битым GOP), энкод аппаратный (VENC RK3588).
    # profile main + bf 0 -> максимальная совместимость с MSE/HLS (нет B-кадров,
    # нет переупорядочивания). rc_mode VBR: неподвижный лифт ~= 10 кбит/с.
    # genpts/ignore_err — до -i: действуют на демуксер/декодер, copy-выход
    # (архив) ими не трогается. -discardcorrupt НЕ добавляем: он отбрасывал
    # бы пакеты и в архиве, портя оригинал для доказательств.
    if [ "$FF" = /opt/rkffmpeg/bin/ffmpeg ]; then
      LIVE_CODEC="-c:v h264_rkmpp -profile:v main -level 4.1 -bf 0 -rc_mode VBR -b:v 2000k -g 50"
    else
      LIVE_CODEC="-c:v libx264 -preset ultrafast -tune zerolatency -profile:v main -crf 26 -bf 0 -g 50 -pix_fmt yuv420p"
    fi
    # A/V-синхронизация лифтов (собрано эмпирически на живых потоках):
    #  • источник оператора: видео с дырами (пропуска кадров в покое), аудио
    #    НЕПРЕРЫВНО и синхронно (смещение старта −0.10с, 0 дыр >1с) — fill аудио
    #    не требуется, только удержание равновесия;
    #  • async=1:min_hard_comp=0.100 — жёсткая подгонка аудио к видео (без неё
    #    aresample «мягко» тянет и допускает расхождение до секунд);
    #  • first_pts=0 УБРАН: на потоках с видео-дырами он конфликтует с async=1 —
    #    старт аудио уезжал на +50с, спэн скакал 0→8.5с на 4-с сегмент. Без него
    #    офсет +0.00с, Δспэн +0.01..0.03с (тест C, живая камера 2618).
    LIVE_PRE="-vf fps=25 -af aresample=async=1:min_hard_comp=0.100 -c:a aac -b:a 64k";;
  *)     LIVE_PRE=""; LIVE_CODEC="-c copy";;
esac
while :; do
  rm -f "$RAM"/seg_*.ts "$RAM"/index.m3u8
  # watchdog: источник оператора может зависнуть (плейлист стоит) или пайплайн
  # застрять с рассинхроном очередей (замер: +30с офсет после старта на
  # восстанавливающемся потоке). Окно молчит >90с -> убиваем ffmpeg; цикл ниже
  # стартует заново с чистыми очередями. Простой при мертвой камере = 1 рестарт
  # в 90с, без потерь (данных от оператора всё равно нет).
  # mtime КАТАЛОГА обновляется при создании/удалении сегментов — покрывает и
  # случай пустого окна (камера мертва с самого старта).
  ( while :; do
      sleep 30
      mt=$(stat -c %Y "$RAM" 2>/dev/null || echo 0)
      age=$(( $(date +%s) - mt ))
      if [ "$age" -gt 90 ]; then
        echo "$(date '+%F %T') ${NAME}: watchdog — окно молчит ${age}с, перезапускаю ffmpeg" >>"$LOG"
        pkill -f "cam${ID}/index.m3u8" 2>/dev/null
        exit 0
      fi
    done ) &
  WD=$!
  "$FF" -hide_banner -loglevel warning -rw_timeout 15000000 \
    -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 \
    -fflags +genpts -err_detect ignore_err \
    -i "$URL" \
    -map 0:v:0 -map 0:a:0? -c copy -f segment -segment_time 600 -reset_timestamps 1 -strftime 1 \
      "$DIR/${SAFE}_%Y%m%d_%H%M%S.ts" \
    -map 0:v:0 -map 0:a:0? $LIVE_PRE $LIVE_CODEC -f hls -hls_time 4 -hls_list_size 30 -hls_allow_cache 0 \
      -hls_flags delete_segments+independent_segments \
      -hls_segment_filename "$RAM/seg_%03d.ts" \
      "$RAM/index.m3u8" \
    >>"$LOG" 2>&1
  rc=$?
  kill "$WD" 2>/dev/null; wait "$WD" 2>/dev/null   # watchdog умер вместе с ffmpeg
  echo "$(date '+%F %T') ${NAME}: ffmpeg завершился (rc=${rc}), рестарт через 5с" >>"$LOG"
  tail -c 2000000 "$LOG" >"$LOG.t" 2>/dev/null && mv "$LOG.t" "$LOG"
  sleep 5
done
