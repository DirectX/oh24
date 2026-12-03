#!/usr/bin/env python3
"""facesd — демон распознавания лиц на NPU RK3588 (OrangePi).

Порт 8091 (только localhost; наружу выходит через прокси oh24-viewer).
Данные: SQLite + JPEG в /srv/cams/faces (eMMC, быстрая запись),
ночной бэкап на NAS (oh24-faces-backup.timer).

Эндпоинты:
  GET  /api/health
  GET  /api/shots                      — хронология скриншотов
  POST /api/snapshot {mode:live|seg, cam, seg?, offset?} — ffmpeg-кадр макс. качества
  GET  /shot/<id>.jpg                  — сам снимок
  POST /api/detect {shot:<id> | img_b64} — лица + матчинг (person/sim или null)
  POST /api/enroll {shot|img_b64, face_idx, person_id?, name?} — добавить лицо в базу
  GET  /api/persons                    — список людей (+миниатюры)
  POST /api/persons {name}             — создать человека
  POST /api/persons/<id>/delete        — удалить человека (лица становятся неизвестными)
  POST /api/persons/<id>/photo {img_b64} — импорт своего фото → лицо в базу
  POST /api/faces/<id>/move {person_id}  — перевести лицо (исправление ошибок)
  GET  /api/config / POST /api/config {cam, monitor} — мониторинг по камерам
  GET  /api/monitor/sse                — SSE-поток найденных лиц на live-камерах
"""
import base64, glob, json, os, re, sqlite3, subprocess, sys, threading, time, urllib.parse
from contextlib import contextmanager
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

def load_env():
    p = os.environ.get("FACESD_ENV", "/srv/cams/faces.env")
    if os.path.exists(p):
        for line in open(p, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())
load_env()

PORT = int(os.environ.get("FACESD_PORT", "8091"))
FACES_DIR = os.environ.get("FACES_DIR", "/srv/cams/faces")
VENDOR = os.environ.get("FACESD_VENDOR", "/home/orangepi/faces/vendor")
ZOO = os.environ.get("FACESD_ZOO", "/home/orangepi/faces/model_zoo")
PACK = os.environ.get("FACESD_PACK", "buffalo_sc")
CAMLIST = os.environ.get("OH24_CAMLIST", "/srv/cams/cameras.list")
VIDEO_DIR = os.environ.get("OH24_VIDEO_DIR", "/srv/cams/video")
NAS_DIR = os.environ.get("FACESD_NAS", "/srv/cams/backup/oh24-cams")
# 0.15, НЕ 0.35: замеры 2026-11-29 на реальных кадрах — buffalo_sc на CCTV-дистанции
# даёт настоящие лица с confidence 0.15..0.41 (улица 12: ширины 32..41px; shot 8:
# 104px score 0.81 распознан «Борода 100%»). Порог 0.35 резал ВСЁ — система часами
# отдавала 0 рамок при реально ходящих людях. Ложные срабатывания ловит MATCH_THRESH
# 0.70 на уровне эмбеддингов, а не детектор.
DET_THRESH = float(os.environ.get("FACESD_DET_THRESH", "0.15"))
MATCH_THRESH = float(os.environ.get("FACESD_MATCH_THRESH", "0.70"))  # ~cos 0.40 в шкале similarity_score
MIN_FACE = int(os.environ.get("FACESD_MIN_FACE", "20"))              # px: отсев шумных рамок на кадрах камер
ENROLL_MIN_FACE = 28                                                 # px: мин. качество лица для галереи
# 0.30 (было 0.45): с DET_THRESH=0.15 типичный скор лица на улице 0.16..0.41 —
# гейт 0.45 отбраковывал бы почти всё зачисление с камер. 0.30 = компромисс:
# мусор (<0.15) не проходит, реальные лица проходят; худшие эмбеддинги видны
# по низкому sim в оверлее и перезаписываются лучшим кадром.
ENROLL_MIN_SCORE = 0.30
MON_FPS = float(os.environ.get("FACESD_MON_FPS", "1.0"))  # детектов/сек на камеру (удачные кадры)
SHARP_MIN = float(os.environ.get("FACESD_SHARP_MIN", "4.0"))  # дисперсия Лапласиана, «не размыто»
DETS_KEEP_DAYS = int(os.environ.get("FACESD_DETS_KEEP", "60"))  # срок индекса детекций (видео — на NAS навсегда)
DB = os.path.join(FACES_DIR, "faces.db")

os.makedirs(FACES_DIR, exist_ok=True)
sys.path.insert(0, VENDOR)
import numpy as np, cv2  # noqa: E402
from runtime.rknn_face_gallery_recognizer import (  # noqa: E402
    RknnScrfdDetector, RknnArcFaceRecognizer, norm_crop)
from runtime.rknn_model_zoo import resolve_rknn_model_pack  # noqa: E402
from runtime.gallery_utils import similarity_score  # noqa: E402

_lock = threading.Lock()   # NPU-инференс сериализуем
_pack = resolve_rknn_model_pack(model_pack=PACK, model_zoo_root=ZOO)
detector = RknnScrfdDetector(_pack["detector_path"], metadata=_pack["detector_meta"])
detector.det_thresh = DET_THRESH
recognizer = RknnArcFaceRecognizer(_pack["recognizer_path"], metadata=_pack["recognizer_meta"])
EMB_SIZE = recognizer.input_size[0] if hasattr(recognizer, "input_size") else 112

# ---------- БД ----------
@contextmanager
def db():
    """Одно соединение на операцию, ЗАКРЫВАЕМОЕ на выходе.

    Прежний `with sqlite3.connect(...) as c` фиксировал транзакцию, но оставлял
    соединение открытым — у facesd висело 5 fd, незакрытые читатели блокировали
    чекпойнт, и faces.db-wal разросся до 4.1 МБ при самой БД 946 КБ.
    PRAGMA:
      journal_mode=WAL          — читатели (API-потоки) не блокируют писателя;
      synchronous=NORMAL        — в WAL fsync'ится только WAL: целостность БД
                                  не нарушается ни при каком сбое, теряются максимум
                                  последние транзакции. На microSD с hard reset'ами
                                  это ровно тот обмен, который нужен: FULL fsync'ит
                                  каждый коммит (4 камеры × 1 Гц = износ карты).
      cache_size=-16000 (16 МБ) — БД <100 МБ даже за 60 дней индекса; держим страницы
                                  в RAM, чтение /api/dets и rematch без повторных read.
      timeout=10 (busy_timeout) — уже в connect(); отдельная PRAGMA не нужна."""
    c = sqlite3.connect(DB, timeout=10)
    try:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("PRAGMA cache_size=-16000")
        yield c
        c.commit()
    finally:
        c.close()

with _lock, db() as c:
    c.executescript("""
    CREATE TABLE IF NOT EXISTS persons(id INTEGER PRIMARY KEY, name TEXT NOT NULL, created TEXT);
    CREATE TABLE IF NOT EXISTS shots(id INTEGER PRIMARY KEY, cam TEXT, ts TEXT, file TEXT);
    CREATE TABLE IF NOT EXISTS faces(id INTEGER PRIMARY KEY, person_id INTEGER, shot_id INTEGER,
                                     bbox TEXT, emb BLOB, score REAL, ts TEXT);
    CREATE TABLE IF NOT EXISTS config(cam TEXT PRIMARY KEY, monitor INTEGER DEFAULT 0);
    -- Индекс детекций: одна строка = лицо в одну секунду (bin по wall-clock), как
    -- просили. КЛЮЧ — wall (epoch-сек), не seg/off: имена сегментов RAM-окна
    -- рециклируются, а wall связывает live и архивные 10-мин файлы (имя файла =
    -- время старта, так что offset внутри файла = wall - start(файла)).
    -- emb храним (512×fp16 = 1 КБ): перематчининг против нового списка лиц —
    -- копейки на CPU, без NPU и без декодирования видео.
    CREATE TABLE IF NOT EXISTS dets(id INTEGER PRIMARY KEY, cam TEXT, wall INTEGER,
                                     tid INTEGER, bbox TEXT, score REAL, emb BLOB,
                                     person_id INTEGER, src TEXT, w INTEGER, h INTEGER,
                                     UNIQUE(cam, wall, tid));
    CREATE INDEX IF NOT EXISTS idx_dets_cam_wall ON dets(cam, wall);
    """)
    cols = [r[1] for r in c.execute("PRAGMA table_info(dets)")]
    if "id" in cols and "emb" not in cols:
        # ранняя итерация без эмбеддингов — пересоздаём (данные наблюдений не критичны)
        c.execute("DROP TABLE dets")
        c.execute("""CREATE TABLE dets(id INTEGER PRIMARY KEY, cam TEXT, wall INTEGER,
                                        tid INTEGER, bbox TEXT, score REAL, emb BLOB,
                                        person_id INTEGER, src TEXT, w INTEGER, h INTEGER,
                                        UNIQUE(cam, wall, tid))""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_dets_cam_wall ON dets(cam, wall)")
    # миграция: путь к файлу для импортированных лиц (у старых строк NULL -> кроп из скриншота)
    cols = [r[1] for r in c.execute("PRAGMA table_info(faces)")]
    if "file" not in cols:
        c.execute("ALTER TABLE faces ADD COLUMN file TEXT")
        # старые импортированные лица (shot_id NULL, file NULL): свяжем с файлами
        # persons/<pid>/face_*.jpg по порядку id
        rows = c.execute("""SELECT id, person_id FROM faces
                            WHERE shot_id IS NULL AND file IS NULL AND person_id IS NOT NULL
                            ORDER BY id""").fetchall()
        by_p = {}
        for fid, pid in rows:
            by_p.setdefault(pid, []).append(fid)
        import glob as _g
        for pid, fids in by_p.items():
            files = sorted(_g.glob(os.path.join(FACES_DIR, "persons", str(pid), "face_*.jpg")))
            for fid, fp in zip(fids, files):
                c.execute("UPDATE faces SET file=? WHERE id=?", (fp, fid))

_gallery = {"mat": None, "labels": None, "ver": -1}
def gallery():
    with db() as c:
        ver = c.execute("SELECT COUNT(*)||'-'||MAX(COALESCE(id,0)) FROM faces WHERE person_id IS NOT NULL").fetchone()[0]
    if _gallery["ver"] == ver:
        return _gallery["mat"], _gallery["labels"]
    mats, labels = [], []
    with db() as c:
        for pid, blob in c.execute("SELECT person_id, emb FROM faces WHERE person_id IS NOT NULL"):
            mats.append(np.frombuffer(blob, dtype=np.float32)); labels.append(pid)
    _gallery.update(mat=(np.vstack(mats) if mats else None), labels=labels, ver=ver)
    return _gallery["mat"], _gallery["labels"]

_names = {"map": {}, "ver": -1}
def person_names():
    """pid -> name, кэш по версии галереи (тот же счётчик строк/макс id в faces).
    Раньше на КАЖДОЕ лицо открывалось отдельное соединение ради одного SELECT
    имени — при 4 лицах/кадр × 1 Гц это 4 лишних fd в секунду."""
    with db() as c:
        ver = c.execute("SELECT COUNT(*)||'-'||MAX(COALESCE(id,0)) FROM persons").fetchone()[0]
    if _names["ver"] == ver:
        return _names["map"]
    with db() as c:
        m = {r[0]: r[1] for r in c.execute("SELECT id, name FROM persons")}
    _names.update(map=m, ver=ver)
    return m

def match_emb(emb):
    mat, labels = gallery()
    if mat is None:
        return None, 0.0
    sims = np.array([similarity_score(emb, row) for row in mat])
    i = int(sims.argmax())
    if float(sims[i]) < MATCH_THRESH:
        return None, float(sims[i])
    return labels[i], float(sims[i])

# ---------- лица ----------
def face_w(bbox): return bbox[2] - bbox[0]

def detect_faces(img, min_face=None):
    """-> [{bbox, score, kps, emb, person_id, name, sim}]; мелкие рамки отсекаются."""
    lim = min_face if min_face is not None else MIN_FACE
    dets, kpss = detector.detect(img, max_num=20)
    out = []
    for i in range(dets.shape[0]):
        bbox = [int(x) for x in dets[i][:4]]
        if face_w(bbox) < lim:
            continue
        try:
            aligned = norm_crop(img, kpss[i], image_size=EMB_SIZE)
            emb = recognizer.get_feat(aligned).flatten().astype(np.float32)
        except Exception:
            continue
        pid, sim = match_emb(emb)
        name = person_names().get(pid) if pid is not None else None
        out.append({"bbox": bbox, "score": round(float(dets[i][4]), 3),
                    "emb": emb, "person_id": pid, "name": name, "sim": round(sim, 3)})
    return out

def _emb_blob(emb): return emb.astype(np.float32).tobytes()

IMG_MAX_DIM = 1920   # даунскейл импортируемых фото: детектор всё равно приводит к 640

def decode_b64_image(s):
    """b64 -> BGR с применением EXIF-orientation и даунскейлом <= IMG_MAX_DIM.

    cv2.imdecode НЕ применяет ориентацию: телефонное фото портрета приходит
    «лёжа», SCRFD его не находит — типовая жалоба «не видит людей». Ориентацию
    применяем вручную через PIL (без пересборки EXIF), затем обратно в cv2."""
    try:
        raw = base64.b64decode(s)
    except Exception:
        return None
    img = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return None
    try:
        from PIL import Image
        im = Image.open(__import__("io").BytesIO(raw))
        o = im.getexif().get(274, 1)
        if o != 1:
            if o == 2:   im = im.transpose(Image.FLIP_LEFT_RIGHT)
            elif o == 3: im = im.rotate(180)
            elif o == 4: im = im.transpose(Image.FLIP_TOP_BOTTOM)
            elif o == 5: im = im.transpose(Image.FLIP_LEFT_RIGHT).rotate(90)
            elif o == 6: im = im.rotate(270, expand=True)
            elif o == 7: im = im.transpose(Image.FLIP_LEFT_RIGHT).rotate(270)
            elif o == 8: im = im.rotate(90, expand=True)
            img = cv2.cvtColor(np.asarray(im.convert("RGB")), cv2.COLOR_RGB2BGR)
    except Exception:
        pass  # нет PIL / битый EXIF — работаем с как есть
    h, w = img.shape[:2]
    m = max(h, w)
    if m > IMG_MAX_DIM:                      # телефонные 12MP ни к чему, и тяжёлые для RAM
        f = IMG_MAX_DIM / m
        img = cv2.resize(img, (int(w * f), int(h * f)), interpolation=cv2.INTER_AREA)
    return img

def load_shot_image(shot_id):
    with db() as c:
        row = c.execute("SELECT file FROM shots WHERE id=?", (shot_id,)).fetchone()
    if not row: return None
    return cv2.imdecode(np.fromfile(row[0], dtype=np.uint8), cv2.IMREAD_COLOR)

def save_person_photo(pid, emb, crop_img, shot_id, bbox, score, file_path=None):
    pdir = os.path.join(FACES_DIR, "persons", str(pid)); os.makedirs(pdir, exist_ok=True)
    with db() as c:
        n = c.execute("SELECT COUNT(*) FROM faces WHERE person_id=?", (pid,)).fetchone()[0]
    path = file_path or os.path.join(pdir, f"face_{int(time.time())}_{n}.jpg")
    if file_path is None:
        ok, buf = cv2.imencode(".jpg", crop_img, [cv2.IMWRITE_JPEG_QUALITY, 92])
        if not ok: return None
        buf.tofile(path)
    with db() as c:
        c.execute("INSERT INTO faces(person_id, shot_id, bbox, emb, score, ts, file) VALUES(?,?,?,?,?,?,?)",
                  (pid, shot_id, json.dumps(bbox), _emb_blob(emb), score,
                   datetime.now().isoformat(timespec="seconds"), path))
        return c.execute("SELECT last_insert_rowid()").fetchone()[0]

def enroll_from(img, face_idx, person_id, name, shot_id, faces=None):
    faces = faces or detect_faces(img, min_face=ENROLL_MIN_FACE)
    if face_idx >= len(faces): return {"error": "face_idx вне диапазона"}
    f = faces[face_idx]
    if f["score"] < ENROLL_MIN_SCORE:
        return {"error": f"лицо слишком неуверенное ({f['score']:.2f} < {ENROLL_MIN_SCORE}) — выберите кадр получше"}
    x1, y1, x2, y2 = f["bbox"]
    h, w = img.shape[:2]
    # поля 25% от размера лица: превью выглядит лицом, а не полоской глаз;
    # эмбеддинг на это не влияет (он из norm_crop по keypoints, 112x112)
    pad = int(0.25 * max(x2 - x1, y2 - y1))
    crop = img[max(0, y1 - pad):min(h, y2 + pad), max(0, x1 - pad):min(w, x2 + pad)]
    if person_id is None and name:
        with db() as c:
            c.execute("INSERT INTO persons(name, created) VALUES(?,?)",
                      (name, datetime.now().isoformat(timespec="seconds")))
            person_id = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    fid = save_person_photo(person_id, f["emb"], crop, shot_id, f["bbox"], f["score"])
    return {"face_id": fid, "person_id": person_id, "sim": f["sim"]}

# ---------- скриншоты ----------
def _cams():
    out = {}
    try:
        for line in open(CAMLIST, encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith("#"): continue
            p = line.split("|")
            if len(p) >= 4:
                name = p[2]
                out[p[1]] = {"name": name, "live": "|".join(p[3:]),
                             "prefix": name.replace(" ", "_")}
    except FileNotFoundError: pass
    return out

def grab_frame(source, dest):
    r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                        "-rw_timeout", "15000000", "-i", source,
                        "-frames:v", "1", "-q:v", "2", dest], capture_output=True, timeout=60)
    return r.returncode == 0 and os.path.getsize(dest) > 0

def grab_local_latest(prefix, dest):
    """Кадр из свежих сегментов RAM-окна (без обращения к CDN!).
    Берём 2 последних: самый новый может быть ещё дописан ffmpeg."""
    d = os.path.join(os.environ.get("OH24_LIVE_DIR", "/dev/shm/live"), prefix)
    try:
        segs = sorted((f for f in os.listdir(d) if f.endswith(".ts")),
                      key=lambda f: os.path.getmtime(os.path.join(d, f)), reverse=True)
    except FileNotFoundError:
        return False
    for f in segs[:2]:
        if grab_frame(os.path.join(d, f), dest):
            return True
    return False

def resolve_seg(seg):
    """сегмент ищем сначала на карте, потом на NAS (по дата-папкам)."""
    p = os.path.join(VIDEO_DIR, seg)
    if os.path.isfile(p): return p
    for d in sorted(os.listdir(NAS_DIR), reverse=True) if os.path.isdir(NAS_DIR) else []:
        p = os.path.join(NAS_DIR, d, seg)
        if os.path.isfile(p): return p
    return None

def take_snapshot(body):
    cam = str(body.get("cam", ""))
    cams = _cams()
    if cam not in cams: return {"error": f"неизвестная камера {cam}"}
    ts = datetime.now()
    sdir = os.path.join(FACES_DIR, "shots", ts.strftime("%Y-%m-%d")); os.makedirs(sdir, exist_ok=True)
    path = os.path.join(sdir, f"{ts.strftime('%H%M%S')}_{int(ts.microsecond/1000):03d}_{cam}.jpg")
    if body.get("mode") == "seg":
        seg = resolve_seg(str(body.get("seg", "")))
        if not seg: return {"error": "сегмент не найден (ни на карте, ни на NAS)"}
        off = float(body.get("offset", 0))
        r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                            "-ss", str(off), "-i", seg, "-frames:v", "1", "-q:v", "2", path],
                           capture_output=True, timeout=60)
        ok = r.returncode == 0 and os.path.exists(path) and os.path.getsize(path) > 0
    else:
        # live-скриншот тоже из RAM-окна: меньше CDN-потребителей, выше качество старта
        ok = grab_local_latest(cams[cam]["prefix"], path)
        if not ok:
            ok = grab_frame(cams[cam]["live"], path)  # запасной вариант — CDN
    if not ok:
        try: os.unlink(path)
        except OSError: pass
        return {"error": "не удалось извлечь кадр"}
    with db() as c:
        c.execute("INSERT INTO shots(cam, ts, file) VALUES(?,?,?)",
                  (cam, ts.isoformat(timespec="seconds"), path))
        sid = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    return {"id": sid, "cam": cam, "cam_name": cams[cam]["name"],
            "ts": ts.isoformat(timespec="seconds"), "url": f"/shot/{sid}.jpg"}

# ---------- мониторинг (SSE) ----------
def monitor_enabled():
    """Те же правила, что рисует UI: дефолт — лифты, сохранённые строки перекрывают."""
    cams = {}
    for cid, m in _cams().items():
        cams[cid] = 1 if "лифт" in m["name"].lower() else 0
    with db() as c:
        for cid, mon in c.execute("SELECT cam, monitor FROM config"):
            cams[cid] = mon
    return {cid for cid, v in cams.items() if v}

_sse_clients = []

LIVE_DIR = os.environ.get("OH24_LIVE_DIR", "/dev/shm/live")

def playlist(prefix):
    """[(sn, filename, dur)] из RAM-плейлиста; запись в плейлисте = закрытый сегмент."""
    try:
        txt = open(os.path.join(LIVE_DIR, prefix, "index.m3u8"), encoding="utf-8").read()
    except OSError:
        return []
    segs, seq, dur = [], 0, 0.0
    for line in txt.splitlines():
        s = line.strip()
        if s.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            seq = int(s.split(":", 1)[1])
        elif s.startswith("#EXTINF:"):
            m = re.match(r"#EXTINF:([\d.]+)", s)
            if m: dur = float(m.group(1))
        elif s and not s.startswith("#"):
            segs.append((seq, s, dur)); seq += 1
    return segs

def sharpness(img):
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    if g.shape[1] > 480:
        g = cv2.resize(g, (480, int(g.shape[0] * 480 / g.shape[1])))
    return float(cv2.Laplacian(g, cv2.CV_64F).var())

def best_frame(seg_path, dur, tag):
    """3 кандидата по сегменту -> самый резкий. Возвращает (off, img, sharp)."""
    best = None
    for frac in (0.25, 0.5, 0.75):
        off = round(dur * frac, 2)
        out = f"/tmp/mbf_{tag}.jpg"
        r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                            "-ss", str(off), "-i", seg_path,
                            "-frames:v", "1", "-q:v", "2", out], capture_output=True)
        if r.returncode: continue
        img = cv2.imread(out)
        if img is None: continue
        sh = sharpness(img)
        if best is None or sh > best[2]:
            best = (off, img, sh)
    return best

def _iou(a, b):
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0, ix2 - ix1) * max(0, iy2 - iy1)
    union = (a[2]-a[0])*(a[3]-a[1]) + (b[2]-b[0])*(b[3]-b[1]) - inter
    return inter / union if union else 0.0

_tracks, _next_tid = {}, {}
def associate(cam, faces):
    """Жадное IoU-сопоставление с предыдущим состоянием -> стабильные tid для интерполяции."""
    tr = _tracks.setdefault(cam, {})
    now = time.time()
    used = set()
    for f in sorted(faces, key=lambda x: -x["score"]):
        best_id, best_iou = None, 0.25
        for tid, s in tr.items():
            if tid in used: continue
            iou = _iou(s["bbox"], f["bbox"])
            if iou > best_iou: best_id, best_iou = tid, iou
        if best_id is None:
            _next_tid[cam] = _next_tid.get(cam, 0) + 1
            best_id = _next_tid[cam]
        tr[best_id] = {"bbox": f["bbox"], "ts": now}
        used.add(best_id)
        f["tid"] = best_id
    for tid in [t for t, s in tr.items() if now - s["ts"] > 30]:
        tr.pop(tid, None)
    return faces

def store_dets(cid, wall, faces, src, w, h):
    """Индекс детекций: лицо -> одна строка на 1-секундный bin (wall).
    Эмбеддинги храним -> перечисление новых лиц не требует пересканирования видео."""
    if not faces:
        return 0
    ts = int(wall)
    n = 0
    with db() as c:
        for f in faces:
            try:
                cur = c.execute("""INSERT OR IGNORE INTO dets(cam, wall, tid, bbox, score, emb,
                                                        person_id, src, w, h)
                            VALUES(?,?,?,?,?,?,?,?,?,?)""",
                          (cid, ts, f.get("tid"), json.dumps(f["bbox"]), f["score"],
                           _emb_blob(f["emb"]), f.get("person_id"), src, w, h))
                n += cur.rowcount
            except Exception:
                pass
    return n

def rematch_dets():
    """Пересчитать person_id по сохранённым эмбеддингам против актуальной галереи.
    Векторизовано: одно матричное произведение (N×512 @ 512×P) вместо Python-цикла
    с per-row UPDATE и SELECT changes(). Вызывается после зачисления нового лица —
    поэтому «добавленные позже» люди подсвечиваются задним числом, без пересканирования
    видео и без NPU."""
    mat, labels = gallery()
    if mat is None:
        return 0
    with db() as c:
        rows = c.execute("SELECT id, person_id, emb FROM dets WHERE emb IS NOT NULL").fetchall()
        if not rows:
            return 0
        ids = [r[0] for r in rows]
        old = [r[1] for r in rows]
        embs = np.stack([np.frombuffer(r[2], dtype=np.float32) for r in rows])
        def _n(a):
            return a / (np.linalg.norm(a, axis=1, keepdims=True) + 1e-9)
        # шкала similarity_score = (cos+1)/2 — совпадает с gallery_utils, поэтому
        # MATCH_THRESH применяется к тому же числу, что и в матчинге на лету
        sims = (_n(embs) @ _n(mat).T + 1.0) / 2.0
        best = sims.argmax(axis=1)
        ok = sims.max(axis=1) >= MATCH_THRESH
        pids = [int(labels[best[i]]) if ok[i] else None for i in range(len(ids))]
        upd = 0
        for p, i, o in zip(pids, ids, old):
            if p != o:
                c.execute("UPDATE dets SET person_id=? WHERE id=?", (p, i))
                upd += 1
    return upd

def _rematch_thread():
    try:
        n = rematch_dets()
        print(f"rematch dets: обновлено {n}", flush=True)
    except Exception as e:
        print(f"rematch dets: {e}", flush=True)

def prune_dets():
    """Индекс растёт ~десятки строк/сутки; держим DETS_KEEP_DAYS (видео — на NAS).
    После DELETE — TRUNCATE-чекпойнт: усечет WAL до нуля (сбросит 4 МБ на диске)
    и вернёт освобождённые страницы во фрилист."""
    cutoff = int(time.time()) - DETS_KEEP_DAYS * 86400
    with db() as c:
        n = c.execute("DELETE FROM dets WHERE wall < ?", (cutoff,)).rowcount
        if n:
            c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return n

def dets_for(cid, day):
    """Детекции за сутки как epoch-сек: клиент сопоставляет с архивным файлом
    (имя файла = время старта, offset = wall - start). Имена — из кэша, не
    per-row SELECT (раньше на каждую строку шёл отдельный запрос)."""
    names = person_names()
    out = []
    with db() as c:
        rows = c.execute("""SELECT wall, tid, bbox, score, person_id, src, w, h
                            FROM dets WHERE cam=? AND wall>=? AND wall<? ORDER BY wall""",
                         (cid, day[0], day[1])).fetchall()
    for wall, tid, bbox, score, pid, src, w, h in rows:
        out.append({"wall": wall, "tid": tid, "bbox": json.loads(bbox), "score": score,
                    "person_id": pid, "name": names.get(pid) if pid is not None else None,
                    "src": src, "w": w, "h": h})
    return out

def day_bounds(day_str):
    """'2026-11-30' -> (epoch начала, epoch конца) в ЛОКАЛЬНОМ времени Pi
    (имена сегментов тоже локальные — strftime в record2.sh)."""
    d = datetime.strptime(day_str, "%Y-%m-%d")
    a = int(d.timestamp())
    return a, a + 86400

def appearances(pid, bounds, cid=None):
    """Все появления человека за сутки (из индекса dets), опционально по камере.
    Эпизоды склеиваются на клиенте (по tid и шагу <=30с)."""
    q = ("SELECT cam, wall, tid, bbox, score, w, h FROM dets "
         "WHERE person_id=? AND wall>=? AND wall<?")
    args = [pid, bounds[0], bounds[1]]
    if cid:
        q += " AND cam=?"
        args.append(cid)
    q += " ORDER BY wall"
    with db() as c:
        rows = c.execute(q, args).fetchall()
    return [{"cam": r[0], "wall": r[1], "tid": r[2], "bbox": json.loads(r[3]),
             "score": r[4], "w": r[5], "h": r[6]} for r in rows]

SEG_NAME_RE = re.compile(r"_(\d{8})_(\d{6})\.ts$")

def seg_for_wall(prefix, wall):
    """Архивный 10-мин файл, накрывающий момент wall: среди файлов с именем-стартом
    <= wall берём ближайший. Границы сегментов НЕ выровнены по эпохе (старт
    рекордера), поэтому перебором по списку. Ищем и на карте, и на NAS: карта —
    буфер ~1.4 суток, старые дни лежат только на NAS (иначе превью для них мертво).
    Возвращает (start_epoch, path) | None."""
    best = None
    roots = [VIDEO_DIR]
    # NAS-дневная папка соответствующая (и соседняя: старт файла может быть
    # вчерашним для первых минут сегодняшнего)
    for off_day in (0, -1):
        day = datetime.fromtimestamp(wall + off_day * 86400).strftime("%Y-%m-%d")
        roots.append(os.path.join(NAS_DIR, day))
    for root in roots:
        if not os.path.isdir(root):
            continue
        for off_day in (0, -1):
            dtag = datetime.fromtimestamp(wall + off_day * 86400).strftime("%Y%m%d")
            for p in glob.glob(os.path.join(root, f"{prefix}_{dtag}_*.ts")):
                m = SEG_NAME_RE.search(p)
                if not m:
                    continue
                try:
                    st = datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S").timestamp()
                except ValueError:
                    continue
                if st <= wall and (best is None or st > best[0]):
                    best = (st, p)
    return best

def det_frame_body(cam, wall, bbox):
    """Кадр (или кроп с полями 25%) из АРХИВНОГО сегмента для превью поиска.
    Без записи в БД/шоты — только чтение. ffmpeg ищет по ключевому кадру (~0.2с)."""
    meta = _cams().get(str(cam))
    if not meta:
        return None
    seg = seg_for_wall(meta["prefix"], float(wall))
    if not seg:
        return None
    st, path = seg
    off = float(wall) - st
    out = os.path.join("/tmp", f"detf_{cam}_{int(wall)}.jpg")
    try:
        r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                            "-ss", f"{off:.2f}", "-i", path, "-frames:v", "1",
                            "-q:v", "3", out], capture_output=True, timeout=20)
        if r.returncode or not os.path.exists(out):
            return None
        img = cv2.imread(out)
        if img is None:
            return None
        if bbox and len(bbox) == 4:
            x1, y1, x2, y2 = [int(v) for v in bbox]
            h, w = img.shape[:2]
            pad = int(0.6 * max(x2 - x1, y2 - y1))   # шире кроп: видно контекст сцены
            img = img[max(0, y1 - pad):min(h, y2 + pad), max(0, x1 - pad):min(w, x2 + pad)]
            if img.size == 0:
                img = cv2.imread(out)
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 82])
        return buf.tobytes() if ok else None
    except subprocess.TimeoutExpired:
        return None
    finally:
        try: os.remove(out)
        except OSError: pass

def monitor_loop():
    """1 Гц: свежий ЗАКРЫТЫЙ сегмент из RAM-окна -> лучший по резкости кадр -> детект.
    Детект маркируется (sn, off) в координатах HLS-таймлайна: клиент рисует его
    с опережением (видео отстаёт от live-края) и интерполирует между точками,
    создавая эффект непрерывного распознавания на 25 fps."""
    last_sn = {}   # cid -> serial разобранного сегмента (дедупликация)
    while True:
        cams = monitor_enabled()
        meta_all = _cams()
        if not cams:
            time.sleep(5); continue
        for cid in list(cams):
            meta = meta_all.get(cid)
            if not meta: continue
            t0 = time.time()
            segs = playlist(meta["prefix"])
            if not segs:
                time.sleep(1); continue
            sn, fname, dur = segs[-1]
            # Дедупликация: сегмент живёт ~4с, но цикл крутится 1 Гц. Без этого
            # best_frame запускал 3 ffmpeg-софт-декода на КАЖДЫЙ тик каждой
            # камеры (4 камеры = 12 декодов 1080p/сек) — это душило copy-рекордеры
            # улиц, сегменты приходили поздно, плеер «тупил» при переключении.
            # Разбираем сегмент ОДИН раз; на повторе — только держим SSE живым.
            if last_sn.get(cid) == sn:
                time.sleep(max(0.2, 1.0 / MON_FPS - (time.time() - t0))); continue
            last_sn[cid] = sn
            seg_path = os.path.join(LIVE_DIR, meta["prefix"], fname)
            bf = best_frame(seg_path, dur, cid)
            if bf:
                off, img, sh = bf
                with _lock:
                    faces = detect_faces(img)
                associate(cid, faces)
                # Время СОБЫТИЯ, а не обработки. Кадр снят на off внутри сегмента,
                # сегмент закрыт в close_t (= mtime). time.time() сюда уходил на
                # (dur-off)+задержку обработки вперёд: 1..5с для 4-с сегментов.
                # Индекс связывает live и архив по wall-clock, поэтому смещение
                # ломало и оверлей архива, и переход из поиска: каррика указывала
                # на чужой 10-мин файл (жалоба 2026-12-03: «открывается
                # нерелевантный видеофрагмент»).
                try:
                    close_t = os.path.getmtime(seg_path)
                except OSError:
                    close_t = time.time()
                wall = close_t - max(0.0, dur - off)
                # индекс: face -> 1-сек bin по wall-clock (связывает live и архив)
                store_dets(cid, wall, faces, "live", img.shape[1], img.shape[0])
                payload = {"cam": cid, "cam_name": meta["name"], "wall": wall,
                           "seg": sn, "off": off, "dur": dur,
                           "sharp": round(sh, 1), "good": sh >= SHARP_MIN,
                           "w": img.shape[1], "h": img.shape[0],
                           "faces": [{k: v for k, v in f.items() if k != "emb"} for f in faces]}
                for q in list(_sse_clients):
                    try: q.append(payload)
                    except Exception: pass
            time.sleep(max(0.2, 1.0 / MON_FPS - (time.time() - t0)))

threading.Thread(target=monitor_loop, daemon=True).start()

def _prune_loop():
    """Индекс чистим раз в сутки; rematch при зачислении запускается по событию."""
    time.sleep(60)
    while True:
        try: prune_dets()
        except Exception: pass
        time.sleep(86400)

threading.Thread(target=_prune_loop, daemon=True).start()

# ---------- HTTP ----------
class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def _json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers(); self.wfile.write(b)
    def _img(self, path):
        if not path or not os.path.isfile(path):
            return self._json({"error": "нет файла"}, 404)
        data = open(path, "rb").read()
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers(); self.wfile.write(data)
    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try: return json.loads(raw or b"{}")
        except Exception: return {}
    def do_GET(self):
        u = urllib.parse.urlparse(self.path); q = urllib.parse.parse_qs(u.query)
        if u.path == "/api/health":
            with _lock:
                self._json({"ok": True, "pack": PACK, "det_thresh": DET_THRESH,
                            "match_thresh": MATCH_THRESH, "faces": _face_count()})
        elif u.path == "/api/shots":
            with db() as c:
                rows = c.execute("SELECT id, cam, ts FROM shots ORDER BY id DESC LIMIT 500").fetchall()
            self._json([{"id": i, "cam": cm, "ts": t, "url": f"/shot/{i}.jpg"} for i, cm, t in rows])
        elif m := re.fullmatch(r"/shot/(\d+)\.jpg", u.path):
            with db() as c:
                row = c.execute("SELECT file FROM shots WHERE id=?", (int(m.group(1)),)).fetchone()
            self._img(row[0] if row else None)
        elif u.path == "/api/persons":
            with db() as c:
                rows = c.execute("""SELECT p.id, p.name, COUNT(f.id) FROM persons p
                                    LEFT JOIN faces f ON f.person_id=p.id GROUP BY p.id""").fetchall()
            out = []
            for pid, name, n in rows:
                with db() as c2:
                    frow = c2.execute("SELECT id FROM faces WHERE person_id=? ORDER BY id LIMIT 1", (pid,)).fetchone()
                out.append({"id": pid, "name": name, "faces": n,
                            "thumb": f"/thumb/{frow[0]}.jpg" if frow else None})
            self._json(out)
        elif m := re.fullmatch(r"/thumb/(\d+)\.jpg", u.path):
            with db() as c:
                row = c.execute("SELECT shot_id, bbox, file FROM faces WHERE id=?", (int(m.group(1)),)).fetchone()
            if not row: return self._json({"error": "нет лица"}, 404)
            shot_id, bbox_s, fpath = row
            img = None
            if fpath and os.path.isfile(fpath):
                # импортированное/зачислённое лицо: файл уже содержит кроп
                img = cv2.imdecode(np.fromfile(fpath, dtype=np.uint8), cv2.IMREAD_COLOR)
            elif shot_id and bbox_s:
                base = load_shot_image(shot_id)
                if base is not None:
                    x1, y1, x2, y2 = json.loads(bbox_s)
                    h, w = base.shape[:2]
                    pad = int(0.25 * max(x2 - x1, y2 - y1))
                    img = base[max(0, y1 - pad):min(h, y2 + pad), max(0, x1 - pad):min(w, x2 + pad)]
            if img is None: return self._json({"error": "нет изображения"}, 404)
            ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
            if not ok: return self._json({"error": "код"}, 500)
            data = buf.tobytes()
            self.send_response(200); self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data))); self.end_headers()
            self.wfile.write(data)
        elif u.path == "/api/dets":
            # GET /api/dets?cam=2614&day=2026-11-30 — индекс детекций за сутки
            cid = (q.get("cam") or [""])[0]
            day = (q.get("day") or [""])[0]
            if not cid or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                return self._json({"error": "нужны cam и day=ГГГГ-ММ-ДД"}, 400)
            try:
                bounds = day_bounds(day)
            except Exception:
                return self._json({"error": "некорректная дата"}, 400)
            self._json({"cam": cid, "day": day, "dets": dets_for(cid, bounds)})
        elif u.path == "/api/appearances":
            # GET /api/appearances?pid=2&day=2026-12-01[&cam=2614] — появления
            # человека за сутки из индекса dets (эпизоды склеивает клиент)
            pid = (q.get("pid") or [""])[0]
            day = (q.get("day") or [""])[0]
            cid = (q.get("cam") or [""])[0] or None
            if not pid.isdigit() or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                return self._json({"error": "нужны pid и day=ГГГГ-ММ-ДД"}, 400)
            try:
                bounds = day_bounds(day)
            except Exception:
                return self._json({"error": "некорректная дата"}, 400)
            with db() as c:
                row = c.execute("SELECT name FROM persons WHERE id=?", (int(pid),)).fetchone()
            if not row:
                return self._json({"error": "нет такого человека"}, 404)
            aps = appearances(int(pid), bounds, cid)
            self._json({"pid": int(pid), "name": row[0], "day": day,
                        "cam": cid, "appearances": aps})
        elif u.path == "/api/detframe":
            # GET /api/detframe?cam=2614&wall=1796000000 — превью из АРХИВНОГО
            # сегмента (кроп с полями), без записи в БД. Для карточек поиска.
            cid = (q.get("cam") or [""])[0]
            wall = (q.get("wall") or [""])[0]
            if not cid or not wall:
                return self._json({"error": "нужны cam и wall"}, 400)
            bbox = None
            if q.get("bbox"):
                try: bbox = json.loads(q["bbox"][0])
                except Exception: pass
            body = det_frame_body(cid, float(wall), bbox)
            if body is None:
                return self._json({"error": "кадр недоступен (нет сегмента на NAS/карте)"}, 404)
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(body)
        elif u.path == "/api/config":
            with db() as c:
                rows = c.execute("SELECT cam, monitor FROM config").fetchall()
            cfg = dict(rows)
            for cid, meta in _cams().items():
                cfg.setdefault(cid, 1 if "лифт" in meta["name"].lower() else 0)
            self._json(cfg)
        elif u.path == "/api/monitor/sse":
            self.serve_sse()
        else:
            self._json({"error": "404"}, 404)
    def serve_sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        q = []
        _sse_clients.append(q)
        try:
            while True:
                if q:
                    ev = q.pop(0)
                    self.wfile.write(b"data: " + json.dumps(ev, ensure_ascii=False, default=str).encode() + b"\n\n")
                else:
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()
                time.sleep(1)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            try: _sse_clients.remove(q)
            except ValueError: pass
    def do_POST(self):
        u = urllib.parse.urlparse(self.path); b = self._body()
        if u.path == "/api/snapshot":
            self._json(take_snapshot(b))
        elif u.path == "/api/detect":
            faces = None
            if b.get("shot"):
                img = load_shot_image(int(b["shot"]))
                if img is None: return self._json({"error": "нет скриншота"}, 404)
            elif b.get("img_b64"):
                img = decode_b64_image(b["img_b64"])
                if img is None: return self._json({"error": "не удалось прочитать фото (не jpeg/png?)"}, 400)
            else:
                return self._json({"error": "нужен shot или img_b64"}, 400)
            with _lock:
                # фото пользователя — мелкое лицо нормально (close-up), фильтр размера не трогаем
                faces = detect_faces(img, min_face=0 if b.get("img_b64") else None)
            self._json({"w": img.shape[1], "h": img.shape[0],
                        "faces": [{k: v for k, v in f.items() if k != "emb"} for f in faces]})
        elif u.path == "/api/enroll":
            shot = b.get("shot"); img = None
            if shot:
                img = load_shot_image(int(shot))
            elif b.get("img_b64"):
                img = decode_b64_image(b["img_b64"])
            if img is None: return self._json({"error": "нет изображения"}, 404)
            with _lock:
                faces = detect_faces(img, min_face=0 if b.get("img_b64") else None)
            r = enroll_from(img, int(b.get("face_idx", 0)), b.get("person_id"), b.get("name"),
                            int(shot) if shot else None, faces=faces)
            if r.get("person_id"):
                threading.Thread(target=_rematch_thread, daemon=True).start()  # индекс подсвечивает новых задним числом
            self._json(r)
        elif u.path == "/api/persons":
            name = str(b.get("name", "")).strip()
            if not name: return self._json({"error": "имя обязательно"}, 400)
            with db() as c:
                c.execute("INSERT INTO persons(name, created) VALUES(?,?)",
                          (name, datetime.now().isoformat(timespec="seconds")))
                pid = c.execute("SELECT last_insert_rowid()").fetchone()[0]
            self._json({"id": pid, "name": name})
        elif m := re.fullmatch(r"/api/persons/(\d+)/delete", u.path):
            pid = int(m.group(1))
            with db() as c:
                c.execute("UPDATE faces SET person_id=NULL WHERE person_id=?", (pid,))
                c.execute("DELETE FROM persons WHERE id=?", (pid,))
            threading.Thread(target=_rematch_thread, daemon=True).start()
            self._json({"ok": True})
        elif m := re.fullmatch(r"/api/persons/(\d+)/photo", u.path):
            pid = int(m.group(1))
            if not b.get("img_b64"): return self._json({"error": "нужен img_b64"}, 400)
            img = decode_b64_image(b["img_b64"])
            if img is None: return self._json({"error": "не удалось прочитать фото — поддерживается JPEG/PNG"}, 400)
            ih, iw = img.shape[:2]
            with _lock:
                # пользовательское фото: размер не фильтруем, только уверенность детектора
                all_f = detect_faces(img, min_face=0)
                faces = [f for f in all_f if f["score"] >= ENROLL_MIN_SCORE]
            if not faces:
                # диагностика вместо глухого «не видит людей»
                if all_f:
                    best = max(all_f, key=lambda f: f["score"])
                    return self._json({"error": f"лицо найдено, но слишком неуверенное: "
                                   f"{best['score']:.2f} < {ENROLL_MIN_SCORE} — нужен резкий кадр анфас, при хорошем свете"}, 422)
                return self._json({"error": f"лицо не найдено (кадр {iw}x{ih}). Фото должно быть анфас, "
                               "лицо крупно, без сильных теней и размытия. Если это телефонное фото — попробуйте "
                               "сделать его заново (мы учитываем поворот EXIF)"}, 422)
            # из годных выбираем САМОЕ БОЛЬШОЕ лицо (а не первое в списке)
            faces.sort(key=lambda f: face_w(f["bbox"]), reverse=True)
            r = enroll_from(img, 0, pid, None, None, faces=faces)
            r["picked"] = {"score": faces[0]["score"], "w": face_w(faces[0]["bbox"])}
            threading.Thread(target=_rematch_thread, daemon=True).start()
            self._json(r)
        elif m := re.fullmatch(r"/api/faces/(\d+)/move", u.path):
            fid = int(m.group(1)); pid = b.get("person_id")
            with db() as c:
                c.execute("UPDATE faces SET person_id=? WHERE id=?", (pid, fid))
            threading.Thread(target=_rematch_thread, daemon=True).start()
            self._json({"ok": True})
        elif u.path == "/api/config":
            cam = str(b.get("cam", "")); mon = 1 if b.get("monitor") else 0
            with db() as c:
                c.execute("INSERT INTO config(cam, monitor) VALUES(?,?) "
                          "ON CONFLICT(cam) DO UPDATE SET monitor=excluded.monitor", (cam, mon))
            self._json({"ok": True, "cam": cam, "monitor": mon})
        else:
            self._json({"error": "404"}, 404)

def _face_count():
    with db() as c:
        return c.execute("SELECT COUNT(*) FROM faces").fetchone()[0]

def main():
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    srv.daemon_threads = True
    print(f"facesd на 127.0.0.1:{PORT}, пак {PACK}", flush=True)
    srv.serve_forever()

if __name__ == "__main__":
    main()
