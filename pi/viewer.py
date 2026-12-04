#!/usr/bin/env python3
"""oh24-viewer — веб-плеер архива/лайв камер onlinehome24 + интерфейс лиц.

Принципы:
  * НЕ влияет на запись: только чтение файлов с карты, stdlib, Nice=19,
    IOSchedulingClass=idle, MemoryMax (задаётся systemd-юнитом).
  * Live идут напрямую с CDN платформы (CORS позволяет) — сервер их не проксирует.
  * Архив: .m3u8-плейлисты генерируются на лету; транспорт отдаётся с Range.
  * Всё, что касается лиц, проксируется в facesd (127.0.0.1:8091) на /faces/*.
"""
import hashlib, json, os, re, shutil, subprocess, threading, time, urllib.error, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

def load_env(path=None):
    p = path or os.environ.get("OH24_VIEWER_ENV", "/srv/cams/viewer.env")
    if os.path.exists(p):
        for line in open(p, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())
load_env()

VIDEO_DIR = os.environ.get("OH24_VIDEO_DIR", "/srv/cams/video")
LIVE_DIR = os.environ.get("OH24_LIVE_DIR", "/dev/shm/live")
# NAS-зеркало архива: карта держит ~1.4 суток, индекс dets живёт 60 дней.
# Без чтения отсюда клик по старому дню открывал нерелевантный фрагмент
# (день отсутствовал в селекторе -> renderSegs грузил чужой день).
NAS_DIR = os.environ.get("OH24_NAS_DIR", "/srv/cams/backup/oh24-cams")
# ── «ремонт» лифтовых сегментов по требованию ────────────────────────────────
# Оператор не шлёт кадры, когда лифт стоит: замер сегмента 16:20 (04.12, 2617) —
# 8848 кадров вместо 15025, 76 дыр на 250.6 с (макс 12.4 с), а аудио лежит на
# +1346 с впереди видео (след reconnect) → duration источника 2069 с. VLC строит
# свой clock и прощает; MSE — нет: буфер встаёт, перемотка бесполезна.
# Лечится только ремейком: -vf fps=25 (заморозка последнего кадра вместо дыр) +
# отказ от звука, когда его PTS вне видеотаймлайна. Архив-оригинал (-c copy,
# с доказанными звуком и дырами) НЕ трогаем — ремонт это производная копия,
# кэш на eMMC (177 ГБ свободно), чтобы не конкурировать с записью за microSD.
REPAIR_DIR = os.environ.get("OH24_REPAIR_DIR", "/var/lib/oh24/repair")
REPAIR_CAP_MB = 12000
CAMLIST = os.environ.get("OH24_CAMLIST", "/srv/cams/cameras.list")
HLSJS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hls.min.js")
HOME_LABEL = os.environ.get("OH24_HOME_LABEL", "Камеры")
PORT = int(os.environ.get("OH24_VIEWER_PORT", "8090"))
FACESD = os.environ.get("OH24_FACESD", "http://127.0.0.1:8091")

SEG_RE = re.compile(r"^(?P<prefix>.+)_(?P<d>\d{8})_(?P<t>\d{6})\.ts$")

def cameras():
    out = []
    try:
        for line in open(CAMLIST, encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("|")
            if len(parts) < 4:
                continue
            _ok, cid, name, url = parts[0], parts[1], parts[2], "|".join(parts[3:])
            out.append({"id": cid, "name": name, "live": url,
                        "prefix": name.replace(" ", "_")})
    except FileNotFoundError:
        pass
    return out

def state():
    cams = cameras()
    try:
        live_names = set(os.listdir(LIVE_DIR))
    except FileNotFoundError:
        live_names = set()
    for c in cams:
        days = set()
        try:
            for f in os.listdir(VIDEO_DIR):
                m = SEG_RE.match(f)
                if m and m.group("prefix") == c["prefix"]:
                    d = m.group("d")
                    days.add(f"{d[0:4]}-{d[4:6]}-{d[6:8]}")
        except FileNotFoundError:
            pass
        # дни, уже выгруженные на NAS (иначе старый день не появляется в
        # селекторе и поиск по лицам открывает чужой фрагмент)
        for day, items in nas_days().items():
            if any(pfx == c["prefix"] for _, _, pfx in items):
                days.add(day)
        c["days"] = sorted(days, reverse=True)
        if c["prefix"] in live_names:
            c["near"] = f"/live/{urllib.parse.quote(c['prefix'])}/index.m3u8"
            # свежесть окна: оператор может заморозить источник (сегменты перестают
            # обновляться) — тогда RAM-окно замирает и показывать его как «прямой эфир»
            # нельзя; плеер уходит на CDN-фолбэк с пометкой.
            try:
                d0 = os.path.join(LIVE_DIR, c["prefix"])
                newest = max((os.stat(os.path.join(d0, f)).st_mtime
                              for f in os.listdir(d0) if f.endswith(".ts")), default=0)
                c["near_age"] = int(time.time() - newest) if newest else -1
            except OSError:
                c["near_age"] = -1
    return cams

def find_files(prefix, day):
    d = day.replace("-", "")
    out = []
    try:
        for f in os.listdir(VIDEO_DIR):
            m = SEG_RE.match(f)
            if m and m.group("prefix") == prefix and m.group("d") == d:
                out.append((m.group("t"), f, os.path.getsize(os.path.join(VIDEO_DIR, f))))
    except FileNotFoundError:
        pass
    # NAS: файлы этого дня, уже выгруженные с карты (индекс dets живёт 60 дней,
    # карта ~1.4 суток — без этого клик по старому дню давал чужой фрагмент)
    have = {x[1] for x in out}
    for fname, sz, pfx in nas_days().get(day, []):
        if pfx == prefix and fname not in have:
            m = SEG_RE.match(fname)
            out.append((m.group("t"), fname, sz))
    return sorted(out)

_NAS_CACHE = {"t": 0.0, "days": {}}   # день -> [(fname, size, prefix)]
_NAS_TTL = 600.0                     # readdir по CIFS дорог, перебираем раз в 10 мин

def nas_days():
    global _NAS_CACHE
    now = time.time()
    if now - _NAS_CACHE["t"] > _NAS_TTL:
        days = {}
        try:
            for d in os.listdir(NAS_DIR):
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
                    continue
                items = []
                try:
                    for e in os.scandir(os.path.join(NAS_DIR, d)):
                        m = SEG_RE.match(e.name)
                        if not m:
                            continue
                        try: sz = e.stat().st_size
                        except OSError: sz = 0
                        items.append((e.name, sz, m.group("prefix")))
                except OSError:
                    pass
                if items:
                    days[d] = items
        except OSError:
            pass  # NAS отмонтирован/сетевой сбой — остаёмся на карте
        _NAS_CACHE = {"t": now, "days": days}
    return _NAS_CACHE["days"]

def resolve_media(name):
    base = os.path.basename(name)
    # отремонтированные куски: rep_<hash>/part_*.ts (см. repair_segment)
    m = re.fullmatch(r"rep_([0-9a-f]{12})_(part_\d+\.ts)", base)
    if m:
        p = os.path.join(REPAIR_DIR, "rep_" + m.group(1), m.group(2))
        if os.path.isfile(p):
            return p
        return None
    for cand in (name, name.encode("latin-1", "ignore").decode("utf-8", "ignore")):
        p = os.path.join(VIDEO_DIR, os.path.basename(cand))
        if os.path.isfile(p):
            return p
    m = SEG_RE.match(base)
    if m:
        d = m.group("d")
        p = os.path.join(NAS_DIR, f"{d[0:4]}-{d[4:6]}-{d[6:8]}", base)
        if os.path.isfile(p):
            return p
    return None

_REPAIR_LOCKS = {}
_REPAIR_LOCKS_MU = threading.Lock()

def repair_key(fname):
    return "rep_" + hashlib.md5(fname.encode("utf-8")).hexdigest()[:12]

def _repair_done(pl):
    """Маркер завершения: hls-мулексор создаёт index.m3u8 СРАЗУ (дописывает по
    мере кодировки) — без .done статус рапортовал «готово» на 10-й секунде,
    а GET отдавал обрезанный манифест."""
    return os.path.isfile(pl + ".done")

def repair_segment(fname):
    """freeze-fill ремейк 10-мин лифтового сегмента -> (playlist_text, [parts]).
    Оригинальный архив не трогаем: это производная копия в кэш на eMMC.
    Тот же рецепт, что live-ветка record2.sh: -vf fps=25 дублирует последний
    кадр вместо дыр оператора (сцена при этом стоит — дубликат семантически
    верен), звук сбрасывается: в ремонтных образцах его PTS уехал на +1346 с
    (след reconnect) — восстановить синхрон по метаданным нельзя.
    Блокировка на файл: двойной клик не запустит две кодировки."""
    key = repair_key(fname)
    with _REPAIR_LOCKS_MU:
        lk = _REPAIR_LOCKS.setdefault(key, threading.Lock())
    with lk:
        outdir = os.path.join(REPAIR_DIR, key)
        pl = os.path.join(outdir, "index.m3u8")
        if os.path.isfile(pl) and _repair_done(pl):
            try:
                return open(pl, encoding="utf-8").read(), True
            except OSError:
                pass
        src = resolve_media(fname)
        if not src:
            return None, False
        os.makedirs(outdir, exist_ok=True)
        # nice 19: ремонт не должен отбирать CPU у рекордеров (главный приоритет)
        r = subprocess.run(
            ["nice", "-n", "19", "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
             "-err_detect", "ignore_err", "-i", src,
             "-map", "0:v:0", "-vf", "fps=25", "-an",
             "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
             "-profile:v", "main", "-level", "4.1", "-crf", "26", "-bf", "0",
             "-g", "50", "-pix_fmt", "yuv420p",
             "-f", "hls", "-hls_time", "4", "-hls_list_size", "0",
             "-hls_flags", "independent_segments",
             "-hls_segment_filename", os.path.join(outdir, "part_%03d.ts"),
             pl],
            timeout=1800)
        if r.returncode != 0 or not os.path.isfile(pl):
            return None, False
        # hls.js резолвит пути плейлиста относительно URL манифеста, поэтому
        # части прописываем абсолютными /media/-ссылками (resolve_media их
        # распознаёт по префиксу rep_<hash>_)
        try:
            txt = open(pl, encoding="utf-8").read()
        except OSError:
            return None, False
        fixed = "\n".join(
            ("/media/%s_%s" % (key, ln)) if re.fullmatch(r"part_\d+\.ts", ln.strip())
            else ln for ln in txt.splitlines()) + "\n"
        try:
            open(pl, "w", encoding="utf-8").write(fixed)
        except OSError:
            pass
        try:
            open(pl + ".done", "w").close()
        except OSError:
            pass
        repair_prune()
        return fixed, True

def repair_prune():
    """LRU-ротация кэша ремонта (eMMC, не microSD — запись не конкурирует)."""
    try:
        entries = []
        for d in os.listdir(REPAIR_DIR):
            p = os.path.join(REPAIR_DIR, d)
            if not d.startswith("rep_") or not os.path.isdir(p):
                continue
            sz = sum(os.path.getsize(os.path.join(p, f))
                     for f in os.listdir(p) if f.endswith(".ts"))
            entries.append((os.path.getmtime(p), sz, p))
        total = sum(e[1] for e in entries)
        cap = REPAIR_CAP_MB * 1048576
        if total <= cap:
            return
        for mt, sz, p in sorted(entries):          # старые первыми
            shutil.rmtree(p, ignore_errors=True)
            total -= sz
            if total <= cap * 0.9:
                break
    except OSError:
        pass

def repair_state(fname):
    """(готово?, размер_кэша_МБ) для кнопки."""
    d = os.path.join(REPAIR_DIR, repair_key(fname))
    p = os.path.join(d, "index.m3u8")
    ok = os.path.isfile(p) and _repair_done(p)
    sz = 0
    try:
        for f in os.listdir(d):
            if f.endswith(".ts"):
                sz += os.path.getsize(os.path.join(d, f))
    except OSError:
        pass
    return ok, sz // 1048576

def prefix_for(cam_id):
    for c in cameras():
        if c["id"] == cam_id:
            return c["prefix"]
    return None

def m3u8_day(prefix, day):
    files = find_files(prefix, day)
    if not files:
        return None
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:600",
             "#EXT-X-MEDIA-SEQUENCE:0"]
    for _, f, _s in files:
        lines += ["#EXTINF:600.0,", "/media/" + urllib.parse.quote(f)]
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines)

def m3u8_one(fname):
    # resolve_media: карта + NAS (иначе сегмент, уже выгруженный с карты,
    # не открывался бы из поиска по лицам)
    if not resolve_media(fname):
        return None
    return ("#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:600\n"
            "#EXT-X-MEDIA-SEQUENCE:0\n#EXTINF:600.0,\n/media/"
            + urllib.parse.quote(os.path.basename(fname)) + "\n#EXT-X-ENDLIST")

PAGE = """<!doctype html><html lang=ru><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>__HOME_LABEL__ — камеры</title>
<script src=/hls.min.js></script><style>
:root{--bg:#111418;--pan:#1b2026;--txt:#e8eaed;--dim:#9aa4af;--acc:#4da3ff;--grn:#3ddc84;--red:#ff5d5d}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);
font:14px/1.45 system-ui,sans-serif;display:flex;height:100vh;height:100dvh;overflow:hidden}
#side{width:230px;background:var(--pan);padding:10px;overflow-y:auto;flex-shrink:0}
#side h1{font-size:15px;margin:4px 6px 10px}#side .cam{padding:7px 9px;border-radius:7px;
cursor:pointer;margin-bottom:2px;color:var(--txt);display:flex;justify-content:space-between}
#side .cam:hover{background:#242b33}#side .cam.on{background:#2b3a4d;color:var(--acc)}
#side .off{color:var(--dim);font-size:12px}
#main{flex:1;display:flex;flex-direction:column;min-width:0}
#tabs{display:flex;gap:4px;background:var(--pan);padding:6px 10px 0}
#tabs button{background:transparent;color:var(--dim);border:0;border-bottom:2px solid transparent;
padding:8px 14px;font:inherit;font-weight:600;cursor:pointer}
#tabs button.on{color:var(--acc);border-bottom-color:var(--acc)}
#bar{display:flex;gap:8px;padding:8px 12px;align-items:center;background:var(--pan);flex-wrap:wrap}
#bar select,#bar button{background:#232a32;color:var(--txt);border:1px solid #333c46;
border-radius:7px;padding:6px 10px;font:inherit;cursor:pointer}
#bar button.pri{background:var(--acc);color:#04121f;border:0;font-weight:600}
.view{flex:1;display:flex;flex-direction:column;min-height:0}
#wrap{flex:1;display:flex;min-height:0}
#stage{flex:1;display:flex;align-items:center;justify-content:center;background:#000;min-width:0;position:relative}
#vbox{position:relative;display:flex;max-width:100%;max-height:100%}
video{max-width:100%;max-height:100%;width:auto;height:auto;display:block}
#ov{position:absolute;inset:0;width:100%;height:100%;pointer-events:none}
.corner{position:absolute;top:8px;right:8px;z-index:5}
.corner button{background:#000000a8;color:var(--txt);border:1px solid #ffffff30;border-radius:8px;
padding:7px 11px;font:inherit;cursor:pointer;backdrop-filter:blur(4px)}
.corner button.on{background:var(--acc);color:#04121f;border-color:var(--acc);font-weight:700}
#segs{width:250px;background:var(--pan);overflow-y:auto;padding:8px;flex-shrink:0}
#segs .seg{padding:7px 9px;border-radius:7px;cursor:pointer;margin-bottom:3px;
font-variant-numeric:tabular-nums;display:flex;justify-content:space-between}
#segs .seg:hover{background:#242b33}#segs .seg.on{background:#2b3a4d;color:var(--acc)}
#segs .sz{color:var(--dim);font-size:12px}
#note{color:var(--dim);padding:0 12px 8px}
.sideNote{padding:10px 6px;color:var(--dim);font-size:12px}
/* ---- лица ---- */
#faces{overflow:hidden}
#results{flex:1;overflow-y:auto;padding:10px;display:grid;
grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:10px;align-content:start}
.ep{background:var(--pan);border-radius:8px;overflow:hidden;cursor:pointer;border:2px solid transparent}
.ep:hover{border-color:var(--acc)}
.ep img{width:100%;aspect-ratio:16/9;object-fit:cover;display:block;background:#000}
.ep .cap{padding:6px 8px;font-size:12px;line-height:1.5}
.ep .cap b{color:var(--acc)}
@media (max-width:760px){#results{grid-template-columns:repeat(auto-fill,minmax(140px,1fr))}}
#fmain{flex:1;display:flex;min-height:0}
#fthumbs{width:150px;background:var(--pan);overflow-y:auto;padding:6px;flex-shrink:0;
display:flex;flex-direction:column;gap:6px}
#fthumbs .th{cursor:pointer;border:2px solid transparent;border-radius:6px;overflow:hidden;position:relative}
#fthumbs .th.on{border-color:var(--acc)}
#fthumbs img{width:100%;display:block}
#fthumbs .cap{position:absolute;left:0;right:0;bottom:0;background:#000000b0;color:#fff;
font-size:10px;padding:1px 4px;font-variant-numeric:tabular-nums}
#fstage{flex:1;display:flex;align-items:center;justify-content:center;background:#000;
min-width:0;position:relative}
#fbox{position:relative;display:inline-block;max-width:100%;max-height:100%;line-height:0}
#fimg{max-width:100%;max-height:100%;width:auto;height:auto;display:block}
#rects{position:absolute;inset:0}   # точные координаты наводит fitRects (JS)
.rect{position:absolute;border:2px solid #fff;cursor:pointer;border-radius:2px}
.rect.known{border-color:var(--grn)}
.rect .lbl{position:absolute;left:-2px;top:-22px;background:#000000c0;color:#fff;
font-size:11px;padding:2px 6px;border-radius:4px;white-space:nowrap}
.rect.known .lbl{background:#0a5c30d0}
#fpanel{width:270px;background:var(--pan);overflow-y:auto;padding:10px;flex-shrink:0;font-size:13px}
#fpanel h3{margin:12px 0 6px;font-size:13px;color:var(--acc)}
#fpanel .person{display:flex;align-items:center;gap:8px;padding:5px;border-radius:6px}
#fpanel .person:hover{background:#242b33}
#fpanel .person img{width:38px;height:38px;border-radius:6px;object-fit:cover;background:#333}
#fpanel .person .noph{width:38px;height:38px;border-radius:6px;background:#232a32;flex-shrink:0;
display:flex;align-items:center;justify-content:center;color:var(--dim);font-size:16px}
#fpanel label{display:flex;gap:6px;align-items:center;padding:2px 0;cursor:pointer}
#fpanel input[type=text],#fpanel select,#dlg select,#fpanel input[type=file]{
background:#232a32;color:var(--txt);border:1px solid #333c46;border-radius:6px;padding:5px 7px;font:inherit;max-width:100%}
#fpanel button{background:#232a32;color:var(--txt);border:1px solid #333c46;border-radius:6px;
padding:5px 9px;font:inherit;cursor:pointer}
#fpanel button.pri{background:var(--acc);color:#04121f;border:0;font-weight:600}
.corner #monBadge{cursor:pointer;font-size:11px;padding:4px 8px;border-radius:14px;
background:#000000a0;color:#bbb;border:1px solid #ffffff30;white-space:nowrap;user-select:none}
.corner #monBadge.on{color:#3ddc84;border-color:#3ddc8460}
.corner #cam{display:inline-block;width:7px;height:7px;border-radius:50%;background:#3ddc84;
margin-right:5px;vertical-align:middle}
/* диалог */
#dlgWrap{position:fixed;inset:0;background:#00000090;display:none;align-items:center;justify-content:center;z-index:50}
#dlg{background:var(--pan);border:1px solid #333c46;border-radius:12px;padding:16px;min-width:300px;max-width:90vw}
#dlg h3{margin:0 0 10px}#dlg .row{display:flex;gap:8px;margin:8px 0;align-items:center;flex-wrap:wrap}
#dlg input,#dlg select{background:#232a32;color:var(--txt);border:1px solid #333c46;border-radius:6px;padding:7px;font:inherit}
#dlg button{background:#232a32;color:var(--txt);border:1px solid #333c46;border-radius:7px;padding:8px 12px;font:inherit;cursor:pointer}
#dlg button.pri{background:var(--acc);color:#04121f;border:0;font-weight:700}
#toast{position:fixed;bottom:14px;left:50%;transform:translateX(-50%);background:#000000d0;
color:#fff;padding:9px 16px;border-radius:9px;display:none;z-index:60;max-width:80vw}
@media (max-width:760px){
 body{flex-direction:column}
 #side{width:100%;display:flex;align-items:center;gap:6px;padding:6px 8px;overflow-x:auto;
  overflow-y:hidden;white-space:nowrap;order:0}
 #side h1{display:none}#side .sideNote{display:none}
 #cams{display:flex;gap:6px}
 #side .cam{background:#242b33;border-radius:16px;padding:8px 13px;margin:0;flex-shrink:0}
 #side .cam.on{background:var(--acc);color:#04121f;font-weight:600}
 #side .off{display:none}
 #bar{padding:6px 8px;gap:6px}#bar select,#bar button{padding:8px 10px}
 #wrap{flex-direction:column}#stage{min-height:0}
 #segs{width:100%;display:flex;gap:6px;overflow-x:auto;overflow-y:hidden;padding:6px 8px;
  flex-shrink:0;border-top:1px solid #2a313a}
 #segs .seg{background:#242b33;border-radius:14px;padding:7px 11px;margin:0;flex-shrink:0;
  white-space:nowrap;gap:8px}
 #segs .seg.on{background:var(--acc);color:#04121f}
 #note{padding:0 8px 4px;font-size:12px}
 #fthumbs{width:92px}#fpanel{display:none}
}
</style></head><body>
<div id=side><h1>📹 __HOME_LABEL__</h1><div id=cams></div>
<div class=sideNote>live — напрямую с сервера дома;<br>архив — с карты OrangePi</div></div>
<div id=main>
 <div id=tabs><button id=tabV class=on>📹 Видео</button><button id=tabF>😀 Лица</button><button id=tabS>🔍 Поиск</button></div>

 <div class=view id=videoView>
  <div id=bar>
   <button id=bLive class=pri>🔴 Live</button>
   <select id=day></select>
   <span style="color:var(--dim)">архив:</span>
   <select id=seg></select>
   <button id=bPlay>▶ сегмент</button>
   <button id=bDay>▶ весь день</button>
   <button id=bRep title="Перебрать сегмент в валидный для веб-плеера вид: заморозка последнего кадра вместо дыр оператора, без звука (когда его PTS уехал). Оригинал архива не трогается; результат — кэш на eMMC">🛠 ремонт</button>
   <button id=bSnap>📸 скриншот</button>
   <a id=bDl style="margin-left:auto;color:var(--acc);text-decoration:none;align-self:center">⬇ .ts</a>
  </div>
  <div id=wrap><div id=stage>
   <div id=vbox><video id=v controls autoplay muted playsinline></video><canvas id=ov></canvas></div>
   <div class=corner><span id=monBadge title="Мониторинг ЭТОЙ камеры сервером (детекция лиц 1 Гц + индекс). Клик — вкл/выкл"></span><button id=bLiveFaces title="Показывать рамки лиц поверх видео (нужен серверный мониторинг камеры)">👁 рамки</button></div>
  </div><div id=segs></div></div>
  <div id=note></div>
 </div>

 <div class=view id=faces style=display:none>
  <div id=fmain>
   <div id=fthumbs></div>
   <div id=fstage>
    <div id=fbox><img id=fimg alt=""><div id=rects></div></div>
    <div class=corner><button id=bAnno>🎯 разметка лиц</button></div>
   </div>
   <div id=fpanel>
    <h3>Мониторинг камер</h3><div id=monCfg></div>
    <h3>Люди</h3><div id=persons></div>
    <h3>Добавить человека</h3>
    <div style="display:flex;gap:6px;margin:6px 0"><input type=text id=newName placeholder="имя">
     <button id=bAddPerson class=pri>+</button></div>
    <h3>Импорт фото</h3>
    <select id=impPerson></select>
    <input type=file id=impFile accept=image/* style="margin:6px 0;width:100%">
    <button id=bImport>⬆ загрузить лицо</button>
   </div>
  </div>
  <div id=note2 style="color:var(--dim);padding:0 12px 8px"></div>
 </div>

 <div class=view id=searchView style=display:none>
  <div id=bar>
   <select id=sPerson></select>
   <select id=sDay></select>
   <select id=sCam></select>
   <button id=sGo class=pri>🔍 найти</button>
   <span id=sNote style="color:var(--dim);margin-left:auto;align-self:center;font-size:12px"></span>
  </div>
  <div id=results></div>
 </div>
</div>

<div id=dlgWrap><div id=dlg>
 <h3 id=dlgTitle>Лицо</h3>
 <div id=dlgInfo></div>
 <div class=row><select id=dlgPerson></select></div>
 <div class=row><input type=text id=dlgName placeholder="или новое имя">
  <button id=dlgCreate>создать</button></div>
 <div class=row><button id=dlgOk class=pri>добавить в базу</button>
  <button id=dlgCancel>отмена</button></div>
</div></div>
<div id=toast></div>

<script>
const $=id=>document.getElementById(id);
const v=$('v'),note=$('note'),toastEl=$('toast');
let CAMS=[],cur=null,hls=null,mode='live',curSeg=null,dayList=[];
let ES=null,annoOn=false,liveOn=false,SHOTS=[],curShot=null,FACES=[],PERSONS=[];

function toast(m,ms){toastEl.textContent=m;toastEl.style.display='block';
 clearTimeout(toastEl._t);toastEl._t=setTimeout(()=>toastEl.style.display='none',ms||2500)}
function esc(s){return String(s).replace(/</g,'&lt;')}
async function j(url,opt){const r=await fetch(url,opt);const d=await r.json().catch(()=>({error:'не json'}));
 if(!r.ok&&d.error)throw new Error(d.error);return d}
function post(url,body){return j(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})}

/* ---------- вкладки ---------- */
$('tabV').onclick=()=>{setTab('v')};$('tabF').onclick=()=>{setTab('f')};$('tabS').onclick=()=>{setTab('s')};
function setTab(t){$('tabV').className=t=='v'?'on':'';$('tabF').className=t=='f'?'on':'';
 $('tabS').className=t=='s'?'on':'';
 $('videoView').style.display=t=='v'?'flex':'none';
 $('faces').style.display=t=='f'?'flex':'none';
 $('searchView').style.display=t=='s'?'flex':'none';
 if(t=='f'){loadShots();loadPersons();loadMonCfg()}else{stopSSE()}
 if(t=='s')initSearch()}

/* ---------- видео ---------- */
function mkHls(live){if(hls){hls.destroy();hls=null}
 if(!Hls.isSupported()){note.textContent='hls.js не поддерживается';return null}
 const cfg=live?{lowLatencyMode:false,liveSyncDurationCount:2,liveMaxLatencyDurationCount:6,maxBufferHole:2}
               // архив вертикальных камер с дырами в PTS: перепрыгиваем дыры, а не встаём
               :{lowLatencyMode:false,maxBufferHole:30,maxFragLookupWhenGap:30};
 hls=new Hls(cfg);hls.attachMedia(v);
 hls.on(Hls.Events.ERROR,(e,d)=>{if(!d.fatal)return;
   const fromBuf=hls&&hls.url&&hls.url.indexOf('/live/')===0;
   if(live&&fromBuf&&d.type===Hls.ErrorTypes.NETWORK_ERROR){
     note.textContent='буфер недоступен — пробую CDN…';
     if(cur&&cur.live)playUrl(cur.live,cur.name+' — прямой эфир (CDN)','live');return}
   if(d.type===Hls.ErrorTypes.MEDIA_ERROR){
     // залипание на несколько минут НАВСЕГДА (жалоба 2026-12-01): MSE-ошибка
     // (bufferStalled/append) не лечилась — обработчик только CDN-фолбэкал по сети.
     // recoverMediaError — штатный сброс MSE-очередей; если не помогло дважды —
     // полный перезапуск потока.
     hls._mrec=(hls._mrec||0)+1;
     if(hls._mrec>=3){hls._mrec=0;
       note.textContent='залипание — перезапускаю поток…';
       if(live){goLive()}else if(curSeg){playSeg(curSeg,note.textContent)}
       return}
     note.textContent='залипание — восстанавливаю буфер…';
     try{hls.recoverMediaError()}catch(_){}
     return}
   note.textContent='ошибка: '+d.details});
 return hls}
function renderCams(){$('cams').innerHTML='';for(const c of CAMS){
 const d=document.createElement('div');d.className='cam'+(cur&&cur.id==c.id?' on':'');
 const stale=c.near&&(c.near_age<0||c.near_age>=45);
 // зелёная точка = серверный мониторинг камеры (детекция+индекс): состояние видно
 // на каждой камере, а не только в другой вкладке
 d.innerHTML=(monOf(c)?'<span id=cam></span>':'')+`<span>${esc(c.name)}</span>`+(stale?'<span class=off>окно замерло</span>':c.days.length?'':`<span class=off>нет архива</span>`);
 d.onclick=()=>{cur=c;renderCams();renderDays();renderMonBadge();goLive()};$('cams').appendChild(d)}}
function renderDays(day){$('day').innerHTML='';for(const d of cur.days){
 const o=document.createElement('option');o.value=o.textContent=d;$('day').appendChild(o)}
 if(day)$('day').value=day;
 return renderSegs()}   // async: вызывающие (openEpisode) ждут день перед seek
async function renderSegs(){if(!cur)return;
 const list=await j(`/api/segments?cam=${cur.id}&day=${$('day').value}`);
 dayList=list;$('segs').innerHTML='';$('seg').innerHTML='';
 for(const[t,f,sz]of list){
  const hh=t.slice(0,2),mm=t.slice(2,4);
  const d=document.createElement('div');d.className='seg';
  d.innerHTML=`<span>${hh}:${mm}–+10м</span><span class=sz>${(sz/1048576).toFixed(0)} МБ</span>`;
  d.onclick=()=>{document.querySelectorAll('.seg').forEach(x=>x.classList.remove('on'));
   d.classList.add('on');playSeg(f,`${cur.name} ${hh}:${mm}`)};
  $('segs').appendChild(d);
  const o=document.createElement('option');o.value=f;o.textContent=`${hh}:${mm}`;$('seg').appendChild(o)}
 if(list.length)$('bDl').href='/media/'+encodeURIComponent(list[0][1])}
function playUrl(u,label,md,seg){const h=mkHls(md=='live');if(!h)return;h.loadSource(u);h.startLoad();
 mode=md;curSeg=seg||null;note.textContent=label?'▷ '+label:'';
 if(md!='live'&&liveOn){(async()=>{await loadArchDets();buildArchT()})()}
 if(md=='live'&&liveOn)startSSE()}
function playSeg(f,label){playUrl('/seg.m3u8?f='+encodeURIComponent(f),label,'seg',f);
 // кнопка ⬇ скачивает ТЕКУЩИЙ сегмент (была ошибка: всегда первый в списке)
 $('bDl').href='/media/'+encodeURIComponent(f)}
/* 🛠 ремонт: freeze-fill ремейк сегмента (см. repair_segment в сервере).
   Кодировка ~1-2 мин → фоновый POST + поллинг статуса; готовый кэш играет
   мгновенно и перематывается (CFR 25fps, 0 дыр, без рассинхронного звука). */
let repPoll=null;
$('bRep').onclick=async()=>{
 if(!curSeg){toast('сначала откройте сегмент архива');return}
 const f=curSeg;
 $('bRep').disabled=true;$('bRep').textContent='🛠 ремонт…';
 try{await post('/api/repair',{f:f})}
 catch(e){toast('не удалось начать: '+e.message);$('bRep').disabled=false;$('bRep').textContent='🛠 ремонт';return}
 clearInterval(repPoll);
 repPoll=setInterval(async()=>{
  try{const s=await j('/rep/status?f='+encodeURIComponent(f));
   if(s.ready){clearInterval(repPoll);repPoll=null;
    $('bRep').disabled=false;$('bRep').textContent='🛠 ремонт';
    toast('сегмент перебран — играем валидную версию (без звука)');
    playUrl('/rep.m3u8?f='+encodeURIComponent(f),
      `${cur.name} ${$('seg').value||''} — ремонт`, 'seg', f)}
  }catch(e){/* сетевой шум — продолжаем поллить */}},3000)};
function goLive(){if(!cur)return;
 // окно живое (<45с) — свой буфер; устаревшее (оператор заморозил источник) — CDN
 if(cur.near&&cur.near_age>=0&&cur.near_age<45){playUrl(cur.near,cur.name+' — прямой эфир (свой буфер, ~8 с)','live');return}
 if(cur.live){playUrl(cur.live,cur.name+' — прямой эфир (CDN'+(cur.near?', окно замерло':'')+')','live');return}
 note.textContent='камера офлайн'}
$('bLive').onclick=goLive;
$('bPlay').onclick=()=>playSeg($('seg').value,'сегмент '+$('seg').value);
$('bDay').onclick=()=>playUrl(`/day.m3u8?cam=${cur.id}&day=${$('day').value}`,`весь день ${$('day').value}`,'day');
$('day').onchange=renderSegs;

/* ---------- скриншоты ---------- */
$('bSnap').onclick=async()=>{
 if(!cur)return toast('выберите камеру');
 let body;
 if(mode=='live'||mode=='day'&&!curSeg){body={mode:'live',cam:cur.id}}
 else{
  let seg=curSeg,off=v.currentTime;
  if(mode=='day'){let acc=0;for(const[t,f,sz]of dayList){if(off<acc+600){seg=f;off-=acc;break}acc+=600}}
  body={mode:'seg',cam:cur.id,seg:seg,offset:off}}
 try{toast('кадр…');const r=await post('/faces/api/snapshot',body);
  if(r.error)throw new Error(r.error);
  toast('скриншот №'+r.id+' сохранён');setTab('f');
  await loadShots();openShot(r.id)}
 catch(e){toast('ошибка: '+e.message)}};

/* ---------- live-подсветка лиц (SSE + интерполяция) ----------
   Сервер детектит ~1 Гц по ЗАКРЫТЫМ сегментам и маркирует (seg, off) в HLS-таймлайне.
   Видео отстаёт от live-края на ~8 с, поэтому детект приходит «в будущее»:
   рамка рисуется, когда видео доходит до t=frag.start+off, и плавно интерполируется
   между двумя соседними точками — эффект распознавания на каждом кадре из 25. */
let TFACES={},TW=0,TH=0,rafId=null,ARCH_DETS=null,ARCH_EPOCH=0;
// MONCFG: cam -> 1/0 (серверный мониторинг). Единый источник правды для бейджа
// на видео, точек в сайдбаре и чекбоксов во вкладке Лица — состояние больше не
// «теряется при переходе на другую камеру»: видно, мониторится ли ТЕКУЩАЯ камера,
// и переключается прямо с видео.
let MONCFG={};
try{liveOn=localStorage.getItem('oh24_showframes')=='1'}catch(e){liveOn=false}
function monOf(c){return c?(MONCFG[c.id]!=null?MONCFG[c.id]:(String(c.name).toLowerCase().indexOf('лифт')>=0?1:0)):0}
function renderMonBadge(){
 const b=$('monBadge');if(!b||!cur)return;
 const on=!!monOf(cur);
 b.textContent=on?'😀 мониторится':'😀 не мониторится';
 b.className=on?'on':'';
 b.onclick=async()=>{
  const nv=!monOf(cur);
  try{await post('/faces/api/config',{cam:cur.id,monitor:nv});MONCFG[cur.id]=nv?1:0;
   renderMonBadge();renderCams();
   toast((nv?'мониторинг ':'мониторинг ')+cur.name+(nv?' включён — детекция 1 Гц + индекс':' выключен'));
   if(!nv){stopSSE();TFACES={};clearOv()}}
  catch(e){toast('ошибка: '+e.message)}}}
$('bLiveFaces').onclick=()=>{liveOn=!liveOn;$('bLiveFaces').className=liveOn?'on':'';
 try{localStorage.setItem('oh24_showframes',liveOn?'1':'0')}catch(e){}
 if(liveOn){if(mode=='live'){if(cur&&monOf(cur))startSSE();else note.textContent='камера не под мониторингом — включите 😀 слева от этой кнопки'}else buildArchT()}
 else{stopSSE();TFACES={};clearOv()}};
/* архивный оверлей: индекс dets (wall=epoch-сек) -> t видео = wall - start(сегмента).
   Имя сегмента Пр_ГГГГММДД_ЧЧММСС.ts даёт старт локально; reset_timestamps=1 => 0 на входе */
function segEpoch(fname){
 const m=/_(\\d{8})_(\\d{6})\\.ts$/.exec(fname);if(!m)return 0;
 const d=m[1],t=m[2];
 return new Date(+d.slice(0,4),+d.slice(4,6)-1,+d.slice(6,8),+t.slice(0,2),+t.slice(2,4),+t.slice(4,6)).getTime()/1000}
async function loadArchDets(){
 const key=cur&&cur.id+'/'+$('day').value;
 if(ARCH_DETS&&ARCH_DETS.key===key)return;
 if(!cur||!$('day').value){ARCH_DETS=null;return}
 try{const d=await j(`/faces/api/dets?cam=${cur.id}&day=${$('day').value}`);
  ARCH_DETS={key:key,dets:d.dets||[]}}
 catch(e){ARCH_DETS={key:key,dets:[]}}}
function buildArchT(){
 const list=ARCH_DETS&&ARCH_DETS.dets;
 if(!list||!list.length){note.textContent='индекс пуст за этот день';return}
 TFACES={};
 // карта сегментов: [startEpoch, accPlayerTime] — для day-плейлиста сегменты идут
 // подряд по 600с; для одиночного seg acc=0
 let segs;
 if(mode=='day'&&dayList&&dayList.length)
   segs=dayList.map(([t,f],i)=>[segEpoch(f), i*600]);
 else if(curSeg) segs=[[segEpoch(curSeg),0]];
 else return;
 const lastStart=segs[segs.length-1][0], lastAcc=segs[segs.length-1][1];
 for(const d of list){
   let t=null;
   for(let i=0;i<segs.length;i++){
     const [fe,acc]=segs[i];
     if(d.wall>=fe && d.wall<fe+600){t=acc+(d.wall-fe);break}
   }
   if(t===null){ // детек после последнего сегмента (окно архива отстаёт от индекса)
     if(d.wall>=lastStart && d.wall<lastStart+600) t=lastAcc+(d.wall-lastStart);
     else continue;}
   if(t<0)continue;
   const rec=TFACES[d.tid]||(TFACES[d.tid]={pts:[]});
   rec.pts.push({t,x:d.bbox[0],y:d.bbox[1],w:d.bbox[2]-d.bbox[0],h:d.bbox[3]-d.bbox[1],
    name:d.name,sim:null,pid:d.person_id,score:d.score});}
 for(const tid in TFACES)TFACES[tid].pts.sort((a,b)=>a.t-b.t);
 TW=list[0].w||0;TH=list[0].h||0;
 note.textContent=`оверлей: ${list.length} детекций (индекс)`}
function startSSE(){stopSSE();ES=new EventSource('/faces/sse');
 ES.onmessage=e=>feedT(JSON.parse(e.data));
 ES.onerror=()=>{/* авто-ретрай у EventSource */}}
function stopSSE(){if(ES){ES.close();ES=null}TFACES={};clearOv()}
function feedT(d){
 if(mode!='live'||!cur||d.cam!=cur.id)return;
 TW=d.w;TH=d.h;
 const b=v.buffered;
 if(!b.length)return;
 // Край буфера = контент последнего закрытого сегмента. Детект на (off внутри dur)
 // сыграет через (dur-off) до края => t видео = bufferedEnd-(dur-off).
 // И playhead, и край идут 1:1 со стеновыми часами, так что t не «плывёт»
 // при скольжении окна/разных длительностях; при залипании буфера t замрёт
 // вместе с контентом — синхрон сохраняется.
 const t=b.end(b.length-1)-(d.dur-d.off);
 for(const f of d.faces){
  const rec=TFACES[f.tid]||(TFACES[f.tid]={pts:[]});
  rec.pts.push({t,x:f.bbox[0],y:f.bbox[1],w:f.bbox[2]-f.bbox[0],h:f.bbox[3]-f.bbox[1],
   name:f.name,sim:f.sim,pid:f.person_id,score:f.score});
  if(rec.pts.length>10)rec.pts.shift()}
}
function ovLoop(){
 rafId=requestAnimationFrame(ovLoop);
 const c=$('ov'),ctx=c.getContext('2d');
 const arch=mode!='live';
 if(!liveOn||!Object.keys(TFACES).length){
  if(c.width){c.width=0;c.height=0}return}
 // Рамки ПОВЕРХ КОНТЕНТА видео, а не поверх box элемента (жалоба 2026-12-01):
 // у вертикальных потоков 9:16 в широком окне — pillarbox слева/справа, и canvas
 // с inset:100% растягивал координаты на чёрные полосы — рамки «плыли» вправо.
 // Считаем content-rect как object-fit:contain и рисуем в пиксельных координатах
 // кадра через трансформацию.
 const cw=v.clientWidth,ch=v.clientHeight;
 const vw=v.videoWidth||TW,vh=v.videoHeight||TH;
 if(!cw||!ch||!vw||!vh){if(c.width){c.width=0;c.height=0}return}
 if(c.width!==cw||c.height!==ch){c.width=cw;c.height=ch}
 ctx.setTransform(1,0,0,1,0,0);ctx.clearRect(0,0,cw,ch);
 const sc=Math.min(cw/vw,ch/vh),ox=(cw-vw*sc)/2,oy=(ch-vh*sc)/2;
 ctx.setTransform(sc,0,0,sc,ox,oy);
 const vt=v.currentTime;
 for(const tid in TFACES){
  const pts=TFACES[tid].pts;
  if(!pts.length){if(!arch)delete TFACES[tid];continue}
  if(arch){
   // архив: НЕ мутируем pts (перемотка назад должна работать) — читаем окно
   let a=null,b=null;
   for(let i=0;i<pts.length;i++){if(pts[i].t<=vt){a=pts[i];b=pts[i+1]||null}else break}
   if(!a||vt-a.t>8||vt<a.t-1)continue;   // вне окна отображения
   let p=a;
   if(b&&b.t>a.t){const al=Math.min(1,(vt-a.t)/(b.t-a.t));
    p={x:a.x+(b.x-a.x)*al,y:a.y+(b.y-a.y)*al,w:a.w+(b.w-a.w)*al,h:a.h+(b.h-a.h)*al,
       name:al<.5?a.name:b.name,pid:al<.5?a.pid:b.pid}}
   const alpha=vt-a.t>6?Math.max(0,1-(vt-a.t-6)/2):1;
   ctx.globalAlpha=alpha;
   ctx.lineWidth=2/sc;
   ctx.strokeStyle=p.pid?'#3ddc84':'#ffffff';
   ctx.strokeRect(p.x,p.y,p.w,p.h);
   if(p.name){ctx.font=(vw/38)+'px system-ui';ctx.fillStyle='#0a5c30';
    const lbl=p.name,wpx=ctx.measureText(lbl).width+8;
    ctx.fillRect(p.x,p.y-vw/32,wpx,vw/32);
    ctx.fillStyle='#fff';ctx.fillText(lbl,p.x+4,p.y-vw/75)}
   continue}
  // live: прежнее поведение с очисткой
  // отбрасываем точки далеко в прошлом
  while(pts.length&&pts[0].t<vt-6)pts.shift();
  if(!pts.length){delete TFACES[tid];continue}
  let a=null,b=null;
  for(let i=0;i<pts.length;i++){if(pts[i].t<=vt){a=pts[i];b=pts[i+1]||null}else break}
  if(!a)continue;                       // детект ещё не наступил по времени видео
  if(!b&&vt-a.t>2.5){delete TFACES[tid];continue}  // лицо пропало — гасим
  let p=a;
  if(b&&b.t>a.t){const al=Math.min(1,(vt-a.t)/(b.t-a.t));
   p={x:a.x+(b.x-a.x)*al,y:a.y+(b.y-a.y)*al,w:a.w+(b.w-a.w)*al,h:a.h+(b.h-a.h)*al,
      name:al<.5?a.name:b.name,sim:al<.5?a.sim:b.sim,pid:al<.5?a.pid:b.pid}}
  if(!p)continue;
  const alpha=!b?Math.max(0,1-(vt-a.t-1.5)/1):1;   // фейд-аут при пропаже
  ctx.globalAlpha=alpha;
  ctx.lineWidth=2/sc;
  ctx.strokeStyle=p.pid?'#3ddc84':'#ffffff';
  ctx.strokeRect(p.x,p.y,p.w,p.h);
  if(p.name){ctx.font=(vw/38)+'px system-ui';ctx.fillStyle='#0a5c30';
   const lbl=p.name+' '+Math.round(p.sim*100)+'%',wpx=ctx.measureText(lbl).width+8;
   ctx.fillRect(p.x,p.y-vw/32,wpx,vw/32);
   ctx.fillStyle='#fff';ctx.fillText(lbl,p.x+4,p.y-vw/75)}}
 ctx.globalAlpha=1}
function clearOv(){const c=$('ov'),ctx=c.getContext('2d');c.width=0;c.height=0}
rafId=requestAnimationFrame(ovLoop);

/* ---------- лица: галерея ---------- */
async function loadShots(){
 try{SHOTS=await j('/faces/api/shots')}catch(e){SHOTS=[]}
 const el=$('fthumbs');el.innerHTML='';
 for(const s of SHOTS){
  const d=document.createElement('div');d.className='th'+(curShot&&curShot.id==s.id?' on':'');
  const cn=(CAMS.find(c=>c.id==s.cam)||{}).name||s.cam;
  d.innerHTML=`<img src="/faces/shot/${s.id}.jpg" loading=lazy><div class=cap>${esc(cn)}<br>${s.ts.slice(5,16).replace('T',' ')}</div>`;
  d.onclick=()=>openShot(s.id);el.appendChild(d)}
 if(!curShot&&SHOTS.length)openShot(SHOTS[0].id)}
async function openShot(id){
 curShot=SHOTS.find(s=>s.id==id)||{id:id};
 document.querySelectorAll('#fthumbs .th').forEach(x=>x.classList.remove('on'));
 const th=document.querySelector(`#fthumbs .th:nth-child(${SHOTS.findIndex(s=>s.id==id)+1})`);
 if(th)th.classList.add('on');
 $('fimg').src='/faces/shot/'+id+'.jpg';
 $('note2').textContent='скриншот №'+id+' · '+((CAMS.find(c=>c.id==curShot.cam)||{}).name||curShot.cam||'')+' · '+(curShot.ts||'');
 if(annoOn)doDetect();else{FACES=[];$('rects').innerHTML=''}}
$('bAnno').onclick=()=>{annoOn=!annoOn;$('bAnno').className=annoOn?'on':'';
 if(annoOn&&curShot)doDetect();else{$('rects').innerHTML='';FACES=[]}};
async function doDetect(){
 if(!curShot)return;$('note2').textContent='анализ…';
 try{const d=await post('/faces/api/detect',{shot:curShot.id});
  FACES=d.faces||[];drawRects(d.w,d.h);
  $('note2').textContent='лиц найдено: '+FACES.length}catch(e){$('note2').textContent='ошибка: '+e.message}}
function drawRects(w,h){const box=$('rects');box.innerHTML='';
 FACES.forEach((f,i)=>{
  const el=document.createElement('div');
  el.className='rect'+(f.person_id?' known':'');
  el.style.left=f.bbox[0]/w*100+'%';el.style.top=f.bbox[1]/h*100+'%';
  el.style.width=(f.bbox[2]-f.bbox[0])/w*100+'%';el.style.height=(f.bbox[3]-f.bbox[1])/h*100+'%';
  el.innerHTML=f.name?`<span class=lbl>${esc(f.name)} · ${Math.round(f.sim*100)}%</span>`
                     :`<span class=lbl style="background:#000000c0">${Math.round(f.score*100)}%</span>`;
  el.onclick=()=>openDlg(i);box.appendChild(el)});
 fitRects()}
// #rects должен покрывать КОНТЕНТ картинки, а не бокс #fbox: инлайн-блок может
// быть больше img (поля центрирования) — тогда рамки плывут, как плыли на видео.
function fitRects(){const im=$('fimg'),bx=$('fbox'),rc=$('rects');
 if(!im||!bx||!rc||!im.naturalWidth)return;
 const ir=im.getBoundingClientRect(),br=bx.getBoundingClientRect();
 rc.style.left=(ir.left-br.left)+'px';rc.style.top=(ir.top-br.top)+'px';
 rc.style.width=ir.width+'px';rc.style.height=ir.height+'px'}
$('fimg').addEventListener('load',fitRects);
window.addEventListener('resize',fitRects);

/* ---------- диалог зачисления ---------- */
function personOptions(sel,keep){sel.innerHTML='<option value="">— выберите человека —';
 for(const p of PERSONS){const o=document.createElement('option');o.value=p.id;o.textContent=p.name+' ('+p.faces+')';sel.appendChild(o)}}
function openDlg(i){const f=FACES[i];$('dlgTitle').textContent=f.name?('Возможно, это '+f.name):'Неизвестное лицо';
 let info='уверенность детекции '+Math.round(f.score*100)+'%';
 if(f.person_id)info+=' · совпадение '+Math.round(f.sim*100)+'%';
 $('dlgInfo').textContent=info;
 personOptions($('dlgPerson'));
 if(f.person_id)$('dlgPerson').value=f.person_id;
 $('dlgName').value='';$('dlgWrap').style.display='flex';$('dlgWrap')._i=i}
$('dlgCancel').onclick=()=>$('dlgWrap').style.display='none';
$('dlgCreate').onclick=async()=>{const n=$('dlgName').value.trim();if(!n)return toast('введите имя');
 try{const r=await post('/faces/api/persons',{name:n});await loadPersons();
  $('dlgPerson').value=r.id;toast('человек создан')}catch(e){toast(e.message)}};
$('dlgOk').onclick=async()=>{const i=$('dlgWrap')._i;
 const pid=$('dlgPerson').value?parseInt($('dlgPerson').value):null;
 const name=$('dlgName').value.trim()||null;
 if(!pid&&!name)return toast('выберите человека или введите имя');
 try{const r=await post('/faces/api/enroll',{shot:curShot.id,face_idx:i,person_id:pid,name:name});
  toast(r.person_id?('зачислено в базу, лицо №'+r.face_id):'ошибка');
  $('dlgWrap').style.display='none';await loadPersons();doDetect()}catch(e){toast(e.message)}};

/* ---------- люди / импорт / мониторинг ---------- */
async function loadPersons(){
 try{PERSONS=await j('/faces/api/persons')}catch(e){PERSONS=[]}
 const el=$('persons');el.innerHTML='';
 for(const p of PERSONS){const d=document.createElement('div');d.className='person';
  d.innerHTML=(p.thumb?`<img src="/faces${p.thumb}">`:'<span class=noph title="нет лиц — добавьте фото">?</span>')+
   `<span>${esc(p.name)}</span><span style="color:var(--dim)">· ${p.faces}</span>`+
   `<button class=del title="удалить человека" style="margin-left:auto;padding:2px 6px">✕</button>`;
  d.querySelector('.del').onclick=async(ev)=>{ev.stopPropagation();
   const msg=p.faces?('Удалить '+p.name+'? Лица отвяжутся, файлы останутся.')
                    :(p.name+' без лиц. Удалить пустую запись?');
   if(!confirm(msg))return;
   try{await post('/faces/api/persons/'+p.id+'/delete',{});await loadPersons();toast('удалён')}catch(e){toast(e.message)}};
  el.appendChild(d)}
 personOptions($('impPerson'))}
$('bAddPerson').onclick=async()=>{const n=$('newName').value.trim();if(!n)return;
 try{await post('/faces/api/persons',{name:n});$('newName').value='';await loadPersons();toast('добавлен')}catch(e){toast(e.message)}};
$('bImport').onclick=async()=>{const pid=$('impPerson').value;
 const f=$('impFile').files[0];if(!pid)return toast('выберите человека');if(!f)return toast('выберите фото');
 const b64=await new Promise(res=>{const r=new FileReader();r.onload=()=>res(r.result.split(',')[1]);r.readAsDataURL(f)});
 try{toast('анализ фото…');const r=await post('/faces/api/persons/'+pid+'/photo',{img_b64:b64});
  if(r.error)throw new Error(r.error);
  toast('лицо добавлено ('+r.face_id+')');await loadPersons()}catch(e){toast(e.message)}};
async function loadMonCfg(){
 try{MONCFG=await j('/faces/api/config')}catch(e){MONCFG={}}
 renderMonBadge();renderCams();
 const el=$('monCfg');if(!el)return;el.innerHTML='';
 for(const c of CAMS){const l=document.createElement('label');
  const cb=document.createElement('input');cb.type='checkbox';cb.checked=!!monOf(c);
  cb.onchange=async()=>{try{await post('/faces/api/config',{cam:c.id,monitor:cb.checked});
   MONCFG[c.id]=cb.checked?1:0;renderMonBadge();renderCams();
   toast(c.name+(cb.checked?' — мониторинг включён':' — мониторинг выключен'))}
   catch(e){toast(e.message)}};
  l.appendChild(cb);l.appendChild(document.createTextNode(' '+c.name));el.appendChild(l)}}

/* ---------- поиск по людям ---------- */
let sInit=false;
function initSearch(){
 if(sInit)return; sInit=true;
 // дни: union по всем камерам
 const days=new Set(); for(const c of CAMS) for(const d of c.days) days.add(d);
 const dl=[...days].sort().reverse();
 $('sDay').innerHTML=dl.map(d=>`<option value=${d}>${d}</option>`).join('')||'<option>нет архива</option>';
 $('sCam').innerHTML='<option value="">все камеры</option>'+
  CAMS.map(c=>`<option value=${c.id}>${esc(c.name)}</option>`).join('');
 $('sGo').onclick=doSearch;
 refreshPersonSel();
 if(!PERSONS.length)loadPersons().then(refreshPersonSel)}
function refreshPersonSel(){
 const cur=$('sPerson')&&$('sPerson').value;
 $('sPerson').innerHTML=(PERSONS.length?'':'<option value="">— нет людей —</option>')+
  PERSONS.map(p=>`<option value=${p.id}>${esc(p.name)} (${p.faces})</option>`).join('');
 if(cur)$('sPerson').value=cur}
async function doSearch(){
 const pid=$('sPerson').value, day=$('sDay').value, cam=$('sCam').value;
 const el=$('results'); el.innerHTML=''; $('sNote').textContent='';
 if(!pid||!day){toast('выберите человека и день');return}
 $('sNote').textContent='поиск…';
 let d;
 try{d=await j(`/faces/api/appearances?pid=${pid}&day=${day}`+(cam?`&cam=${cam}`:''))}
 catch(e){$('sNote').textContent='';toast('ошибка: '+e.message);return}
 const aps=d.appearances||[];
 $('sNote').textContent=`${aps.length} детекций`;
 if(!aps.length){el.innerHTML='<div style="color:var(--dim);padding:12px">нет появлений за этот день — проверьте, что камера под мониторингом (😀-бейдж на видео)</div>';return}
 // эпизоды: склейка по tid с шагом <=30с внутри камеры; разрыв >30с начинает
 // новый эпизод того же трека (людям свойственно выходить и возвращаться)
 const eps=[];
 const byT={};
 for(const a of aps){
  const k=a.cam+'/'+a.tid;
  let arr=byT[k];
  if(!arr||a.wall-arr[arr.length-1].wall>30){
   arr=[a]; byT[k]=arr; eps.push(arr)}
  else arr.push(a)}
 const epO=eps.map(arr=>{
  const best=arr.reduce((x,y)=>y.score>x.score?y:x);
  return {cam:String(arr[0].cam),wall0:arr[0].wall,wall1:arr[arr.length-1].wall,
   n:arr.length,best:best}}).sort((a,b)=>a.wall0-b.wall0);
 for(const ep of epO){
  const c=CAMS.find(x=>String(x.id)===ep.cam)||{name:ep.cam};
  const t0=new Date(ep.wall0*1000),t1=new Date(ep.wall1*1000);
  const hm=x=>x.toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'});
  const div=document.createElement('div');div.className='ep';
  div.innerHTML=`<img loading=lazy src="/faces/api/detframe?cam=${ep.cam}&wall=${ep.wall0}&bbox=${encodeURIComponent(JSON.stringify(ep.best.bbox))}">
   <div class=cap><b>${esc(c.name)}</b><br>${hm(t0)}–${hm(t1)} · ${ep.n} с в кадре<br>
   <span style=color:var(--dim)>score ${ep.best.score.toFixed(2)}</span></div>`;
  div.onclick=()=>openEpisode(ep,day);
  el.appendChild(div)}
 refreshPersonSel()}
async function openEpisode(ep,day){
 setTab('v');
 cur=CAMS.find(x=>String(x.id)===ep.cam)||cur;
 renderCams();
 // день ставится ВНУТРИ renderDays: раньше тут была гонка — renderDays запускал
 // renderSegs на старом дне, а openEpisode тут же дёргал его на новом; какой
 // fetch вернётся последним, та dayList и оставалась. Отсюда «нерелевантный
 // видеофрагмент» даже для дней, лежащих на карте (жалоба 2026-12-03).
 await renderDays(day);
 // сегмент, накрывающий wall0: имя файла = старт записи (strftime), берём
 // ближайший <= wall0 — та же логика, что и на сервере для превью
 const w0=ep.wall0; let pick=null;
 for(const[t,f,sz]of dayList){
  const e=segEpoch(f);
  if(e<=w0&&(pick===null||e>segEpoch(pick[1])))pick=[t,f,sz]}
 if(!pick){toast('нет сегмента за этим временем');return}
 liveOn=true; $('bLiveFaces').className='on';
 try{localStorage.setItem('oh24_showframes','1')}catch(e){}
 playSeg(pick[1],`${cur.name} ${pick[0].slice(0,2)}:${pick[0].slice(2,4)} — поиск`);
 await loadArchDets(); buildArchT();
 const seek=ep.wall0-segEpoch(pick[1])+1;
 const doSeek=()=>{v.currentTime=Math.max(0,seek)};
 if(v.readyState>=1)doSeek(); else v.addEventListener('loadedmetadata',doSeek,{once:true});
 toast('переход: '+cur.name+' '+pick[0].slice(0,2)+':'+pick[0].slice(2,4))}

/* ---------- старт ---------- */
(async()=>{CAMS=await j('/api/state');
 if(!CAMS.length){note.textContent='нет камер в списке';return}
 try{MONCFG=await j('/faces/api/config')}catch(e){MONCFG={}}
 cur=CAMS[0];renderCams();renderDays();renderMonBadge();goLive();
 // восстановление показа рамок после F5 (liveOn из localStorage)
 if(liveOn){$('bLiveFaces').className='on';
  if(mode=='live'&&cur&&monOf(cur))startSSE();else if(mode!='live')buildArchT()}
 if(location.hash=='#faces')setTab('f');
 if(location.hash=='#search')setTab('s')})();
// фон: перечитываем /api/state каждые 30с — near/near_age меняются (оператор может
// заморозить источник, наше окно тогда замирает); текущее воспроизведение не трогаем
setInterval(async()=>{try{
 const s=await j('/api/state');if(!s.length)return;
 CAMS=s;const id=cur&&cur.id;cur=CAMS.find(c=>c.id==id)||cur;renderCams()}catch(e){}},30000);
window.addEventListener('resize',()=>{if(annoOn&&curShot)doDetect()});
</script></body></html>"""
PAGE = PAGE.replace("__HOME_LABEL__", HOME_LABEL)

def faces_proxy(path, query, method="GET", body=None, ctype=None):
    url = FACESD + "/" + path + (("?" + query) if query else "")
    req = urllib.request.Request(url, data=body, method=method)
    if ctype:
        req.add_header("Content-Type", ctype)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, r.read(), r.headers.get("Content-Type") or "application/octet-stream"
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers.get("Content-Type") or "application/json"

class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def _send(self, code, body, ctype, extra=None, keepalive=True):
        if isinstance(body, str): body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Connection", "keep-alive" if keepalive else "close")
        for k, val in (extra or {}).items():
            self.send_header(k, val)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
    def _file(self, path, disposition=None):
        full = resolve_media(path)
        if not full:
            return self._send(404, "нет файла", "text/plain; charset=utf-8")
        size = os.path.getsize(full)
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                if m.group(1): start = int(m.group(1))
                if m.group(2): end = min(int(m.group(2)), size - 1)
        with open(full, "rb") as f:
            f.seek(start)
            data = f.read(end - start + 1)
        extra = {"Accept-Ranges": "bytes"}
        if disposition:
            extra["Content-Disposition"] = disposition
        if rng and (start > 0 or end < size - 1):
            extra["Content-Range"] = f"bytes {start}-{end}/{size}"
            self.send_response(206)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Content-Length", str(len(data)))
            for k, v2 in extra.items(): self.send_header(k, v2)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            if self.command != "HEAD": self.wfile.write(data)
        else:
            self._send(200, data, "video/mp2t", extra)
    def _faces_sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        try:
            r = urllib.request.urlopen(FACESD + "/api/monitor/sse", timeout=600)
            while True:
                chunk = r.read(4096)
                if not chunk: break
                self.wfile.write(chunk); self.wfile.flush()
        except Exception:
            pass
    def _proxy(self, sub, method, body=None, ctype=None):
        u = urllib.parse.urlparse(self.path)
        if sub == "sse":
            return self._faces_sse()
        status, data, ct = faces_proxy(sub, u.query, method, body, ctype)
        self._send(status, data, ct)
    def do_HEAD(self): self.do_GET()
    def _live_file(self, rest):
        # /live/<prefix>/<файл> из RAM-буфера nearlive
        prefix, _, fname = rest.partition("/")
        prefix = urllib.parse.unquote(prefix)
        alt = prefix.encode("latin-1", "ignore").decode("utf-8", "ignore")
        full = None
        for cand in (prefix, alt):
            p = os.path.join(LIVE_DIR, cand, os.path.basename(fname))
            if os.path.isfile(p):
                full = p; break
        if not full:
            return self._send(404, "нет файла", "text/plain; charset=utf-8")
        data = open(full, "rb").read()
        ct = ("application/vnd.apple.mpegurl" if full.endswith(".m3u8")
              else "video/mp2t")
        # no-cache для всего: после рестарта рекордера имена seg_NNN переиспользуются
        cc = "no-cache"
        self._send(200, data, ct, {"Cache-Control": cc})
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path == "/":
            self._send(200, PAGE, "text/html; charset=utf-8")
        elif u.path == "/hls.min.js":
            try:
                self._send(200, open(HLSJS, "rb").read(), "application/javascript")
            except FileNotFoundError:
                self._send(404, "hls.min.js не найден", "text/plain")
        elif u.path == "/api/state":
            self._send(200, json.dumps(state(), ensure_ascii=False), "application/json")
        elif u.path == "/api/segments":
            cam = q.get("cam", [""])[0]; day = q.get("day", [""])[0]
            pref = prefix_for(cam)
            data = find_files(pref, day) if pref and day else []
            self._send(200, json.dumps(data, ensure_ascii=False), "application/json")
        elif u.path == "/day.m3u8":
            pref = prefix_for(q.get("cam", [""])[0])
            txt = m3u8_day(pref, q.get("day", [""])[0]) if pref else None
            self._send(200 if txt else 404, txt or "пусто",
                       "application/vnd.apple.mpegurl")
        elif u.path == "/seg.m3u8":
            txt = m3u8_one(q.get("f", [""])[0])
            self._send(200 if txt else 404, txt or "нет файла",
                       "application/vnd.apple.mpegurl")
        elif u.path == "/rep.m3u8":
            # GET /rep.m3u8?f=<сегмент> — freeze-fill ремейк (см. repair_segment).
            # Первый запрос платный (~1-2 мин кодировки на Pi), дальше кэш отдаёт
            # мгновенно. Блокирующий handler: ThreadingHTTPServer, запись не ждёт.
            txt, ok = repair_segment(q.get("f", [""])[0])
            self._send(200 if txt else 404, txt or "ремонт не удался (нет файла?)",
                       "application/vnd.apple.mpegurl")
        elif u.path == "/rep/status":
            ok, mb = repair_state(q.get("f", [""])[0])
            self._send(200, json.dumps({"ready": ok, "mb": mb}), "application/json")
        elif u.path.startswith("/media/"):
            self._file(urllib.parse.unquote(u.path[len("/media/"):]))
        elif u.path.startswith("/live/"):
            self._live_file(u.path[len("/live/"):])
        elif u.path.startswith("/faces/"):
            self._proxy(urllib.parse.unquote(u.path[len("/faces/"):]), "GET")
        else:
            self._send(404, "404", "text/plain")
    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/api/repair":
            # запуск ремонта В ФОНЕ: кодировка 10-мин сегмента ~1-2 мин, а
            # манифест hls.js ждёт ответа 10с — синхронный GET дал бы таймаут.
            # Клиент: POST → поллить /rep/status → GET /rep.m3u8 (готовый кэш).
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else b"{}"
            try:
                fname = json.loads(body).get("f", "")
            except Exception:
                fname = ""
            if not fname or not SEG_RE.match(os.path.basename(fname)):
                return self._send(400, json.dumps({"error": "нужно имя сегмента"}),
                                  "application/json")
            if not resolve_media(fname):
                return self._send(404, json.dumps({"error": "нет такого файла"}),
                                  "application/json")
            threading.Thread(target=repair_segment, args=(fname,), daemon=True).start()
            return self._send(202, json.dumps({"started": True}), "application/json")
        if not u.path.startswith("/faces/"):
            return self._send(404, "404", "text/plain")
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b"{}"
        self._proxy(urllib.parse.unquote(u.path[len("/faces/"):]), "POST",
                    body, self.headers.get("Content-Type") or "application/json")

def main():
    threading.stack_size(256 * 1024)
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), H)
    srv.daemon_threads = True
    srv.serve_forever()

if __name__ == "__main__":
    main()
