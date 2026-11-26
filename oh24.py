#!/usr/bin/env python3
"""oh24.py — менеджер видеонаблюдения портала УК (onlinehome24 и т.п.).

Камеры живые (HLS) и архив платформы (3 дня, MP4 по ~10 мин) — извлечение,
просмотр, скачивание по запросу. Аутентификация: cookie из session_cookie.txt
(можно обновить автоматически через Chrome с debug-портом).

Конфиденциальное (id дома, токен-ссылки, куки) — в .env / *.local.* (в .gitignore).

Примеры:
  ./oh24.py cameras                      # список камер
  ./oh24.py cameras --refresh            # обновить список с сервера
  ./oh24.py archive крыша                # архив камеры(группы) на сегодня
  ./oh24.py archive 2625 --day 24.11.2026
  ./oh24.py save "Улица 1" 20:00-21:00   # скачать фрагменты за интервал
  ./oh24.py save улица --last 30         # все уличные камеры за последние 30 мин
  ./oh24.py live "Лифт П1 пасс"          # ссылка live-потока (mpv/ffplay)
  ./oh24.py snap крыша                   # 1 кадр-снапшот с каждой «крыши»
"""
import argparse, json, os, re, shutil, subprocess, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent

def load_env(path=None):
    """Минималистичный загрузчик .env (KEY=VALUE, # комментарии)."""
    p = Path(path or os.environ.get("OH24_ENV", HERE / ".env"))
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())

load_env()
BASE = os.environ.get("OH24_BASE", "https://onlinehome24.com")
def company_item():
    ci = os.environ.get("OH24_COMPANY_ITEM")
    if not ci or ci == "00000":
        die("OH24_COMPANY_ITEM не задан: скопируйте .env.example в .env и укажите свой")
    return ci
COOKIE_FILE = HERE / "session_cookie.txt"
REGISTRY = HERE / "cameras.local.json"
ARCHIVE_DIR = Path(os.environ.get("OH24_ARCHIVE_DIR", HERE / "archive"))
UA = "Mozilla/5.0 (X11; Linux x86_64) oh24-cli/1.0"
MIN_FREE = 500 * 1024 * 1024   # не даём диску кончиться

def die(msg, code=1):
    print(f"ошибка: {msg}", file=sys.stderr); sys.exit(code)

# ---------- HTTP ----------
def get_cookie():
    if COOKIE_FILE.exists():
        return COOKIE_FILE.read_text().strip()
    return ""

def refresh_cookie():
    """Пытаемся вытащить свежую куки из Chrome с debug-портом."""
    helper = HERE / "refresh_cookie.mjs"
    try:
        out = subprocess.run(["node", str(helper)], capture_output=True, text=True, timeout=15)
        if out.returncode == 0 and out.stdout.strip():
            COOKIE_FILE.write_text(out.stdout.strip()); COOKIE_FILE.chmod(0o600)
            return True
    except Exception:
        pass
    return False

def api(path, params=None, retry=True):
    url = BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Cookie": get_cookie()})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403) and retry and refresh_cookie():
            return api(path, params, retry=False)
        die(f"API {e.code} — сессия истекла. Откройте в Chrome (debug-порт) "
            f"{BASE}/front/ и войдите, затем повторите.")

# ---------- камеры ----------
def load_registry():
    if REGISTRY.exists():
        return json.loads(REGISTRY.read_text())
    return refresh_registry()

def refresh_registry():
    cams = api(f"/api/v4/client/camera/", {"companyitem": company_item()})
    REGISTRY.write_text(json.dumps(cams, ensure_ascii=False, indent=1))
    return cams

def find_cam(cams, sel):
    """Селектор: id, подстрока имени; возвращает список совпадений."""
    sel = sel.strip().lower()
    if sel.isdigit():
        r = [c for c in cams if c["id"] == int(sel)]
        if not r: die(f"камера id={sel} не найдена")
        return r
    exact = [c for c in cams if c["name"].lower() == sel]
    if exact:
        return exact
    r = [c for c in cams if sel in c["name"].lower()]
    if not r: die(f"нет камер по запросу «{sel}» (см. cameras)")
    return r

def fmt_gb(n): return f"{n/1024/1024/1024:.2f} ГБ" if n and n > 700*1024*1024 else f"{(n or 0)/1024/1024:.0f} МБ"

def cmd_cameras(a):
    cams = refresh_registry() if a.refresh else load_registry()
    for c in sorted(cams, key=lambda x: x["name"]):
        print(f"  {c['id']}  {c['name']:<22} {'онлайн' if c['online'] else 'ОФЛАЙН'}")
    on = sum(1 for c in cams if c["online"])
    print(f"\nвсего: {len(cams)}, онлайн: {on}; реестр: {REGISTRY}")

# ---------- архив ----------
def day_default(): return datetime.now().strftime("%d.%m.%Y")

def get_archive(cam_id, day):
    d = api(f"/api/v4/client/camera/{cam_id}/", {"day": day, "id": cam_id})
    return d.get("archive") or {}

def parse_hhmm(s):
    h, m = s.split(":"); return int(h) * 60 + int(m)

def seg_times(f):
    """start_time/end_time вида '25.11.2026 - 20:53:34' -> (dt_start, dt_end)."""
    fmt = "%d.%m.%Y - %H:%M:%S"
    return datetime.strptime(f["start_time"], fmt), datetime.strptime(f["end_time"], fmt)

def list_day(cam, day, show_days=False):
    arc = get_archive(cam["id"], day)
    files = arc.get("files") or []
    if show_days:
        print(f"  {cam['name']}: доступны дни: {', '.join(arc.get('days') or [])}")
    return files

def cmd_archive(a):
    cams = load_registry()
    for cam in find_cam(cams, a.cam):
        files = list_day(cam, a.day, show_days=True)
        tot = sum(f.get("size") or 0 for f in files)
        print(f"  файлов: {len(files)}, объём: {fmt_gb(tot)}")
        for f in sorted(files, key=seg_times, reverse=True):
            s, e = seg_times(f)
            print(f"    {s:%H:%M}–{e:%H:%M}  {fmt_gb(f.get('size'))}  id={f['id']}")
        if not a.quiet and not files:
            print("    (пусто)")

# ---------- скачивание ----------
def pick_window(files, window):
    """window=None|('last',min)|((h1,m1),(h2,m2)) для сегодня."""
    if window is None: return files
    out = []
    for f in files:
        s, e = seg_times(f)
        if window[0] == "last":
            if datetime.now() - e <= timedelta(minutes=window[1] + 12):  # +задержка записи
                out.append(f)
        else:
            (h1, m1), (h2, m2) = window
            day0 = s.date()
            w1 = datetime.combine(day0, datetime.min.time()) + timedelta(hours=h1, minutes=m1)
            w2 = datetime.combine(day0, datetime.min.time()) + timedelta(hours=h2, minutes=m2)
            if s < w2 and e > w1:
                out.append(f)
    return out

def safe_name(c):
    return re.sub(r"[^\w\-]+", "_", c["name"], flags=re.UNICODE).strip("_")

def download(url, dst):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    tmp = dst.with_suffix(dst.suffix + ".part")
    try:
        with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as fh:
            got = 0
            while chunk := r.read(1024 * 512):
                fh.write(chunk); got += len(chunk)
                if got % (5 * 1024 * 1024) < 524288:
                    print(f"\r    … {got/1024/1024:.0f} МБ", end="", flush=True)
        print()
        tmp.rename(dst)
        return True
    except Exception as e:
        print(f"\r    сбой: {e}", file=sys.stderr)
        tmp.unlink(missing_ok=True)
        return False

def cmd_save(a):
    cams = load_registry()
    targets = find_cam(cams, a.cam)
    window = None
    if a.last:
        window = ("last", a.last)
    elif a.times:
        m = re.fullmatch(r"(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})", a.times.replace("–", "-"))
        if not m: die('формат времени: ЧЧ:ММ-ЧЧ:ММ')
        g = list(map(int, m.groups())); window = ((g[0], g[1]), (g[2], g[3]))
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    plan = []
    for cam in targets:
        for f in pick_window(list_day(cam, a.day), window):
            s, _ = seg_times(f)
            name = f"{safe_name(cam)}_{s:%Y-%m-%d_%H%M}.mp4"
            dst = ARCHIVE_DIR / name
            if dst.exists() and dst.stat().st_size >= (f.get("size") or 1) * 0.95:
                print(f"  уже есть: {name}")
                continue
            plan.append((f, dst))
    if not plan:
        print("нечего скачивать (фрагменты не найдены или уже сохранены).")
        return
    total = sum(f.get("size") or 0 for f, _ in plan)
    free = shutil.disk_usage(ARCHIVE_DIR).free
    print(f"к скачиванию: {len(plan)} файл(ов), {fmt_gb(total)}; свободно на диске: {fmt_gb(free)}")
    if total + MIN_FREE > free:
        die(f"не хватит места ({fmt_gb(free)} свободно). Освободите диск или выберите меньше фрагментов (--last/--times).")
    if a.dry_run:
        for f, dst in plan:
            print("  план:", dst.name)
        return
    ok = 0
    for f, dst in plan:
        s, e = seg_times(f)
        print(f"  {dst.name}  ({s:%H:%M}–{e:%H:%M}, {fmt_gb(f.get('size'))})")
        if download(f["record_url"], dst): ok += 1
    print(f"готово: {ok}/{len(plan)} в {ARCHIVE_DIR}")

# ---------- live / снапшоты ----------
def cmd_live(a):
    cams = load_registry()
    for cam in find_cam(cams, a.cam):
        if not cam.get("link"):
            print(f"  {cam['name']}: нет ссылки (офлайн)"); continue
        print(cam["link"])
        if a.play:
            for player in ("mpv", "ffplay", "vlc"):
                if shutil.which(player):
                    cmd = [player] + (["-force-window"] if player == "ffplay" else []) + [cam["link"]]
                    os.execvp(player, cmd)
            print("  (mpv/ffplay/vlc не найдены — играйте по ссылке выше)")

def cmd_snap(a):
    if not shutil.which("ffmpeg"):
        die("ffmpeg не установлен")
    cams = load_registry()
    outdir = ARCHIVE_DIR / "snapshots"; outdir.mkdir(parents=True, exist_ok=True)
    for cam in find_cam(cams, a.cam):
        if not cam.get("link"):
            print(f"  {cam['name']}: офлайн"); continue
        out = outdir / f"{safe_name(cam)}_{datetime.now():%Y%m%d_%H%M%S}.jpg"
        r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                            "-rw_timeout", "15000000", "-i", cam["link"],
                            "-frames:v", "1", "-q:v", "2", str(out)], timeout=60)
        print(f"  {cam['name']}: {'ok -> ' + str(out) if r.returncode == 0 else 'не удалось'}")

def main():
    p = argparse.ArgumentParser(description="onlinehome24 видеонаблюдение: реестр/архив/скачивание")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("cameras", help="список камер"); s.add_argument("--refresh", action="store_true"); s.set_defaults(fn=cmd_cameras)
    s = sub.add_parser("archive", help="файлы архива за день")
    s.add_argument("cam"); s.add_argument("--day", default=day_default()); s.add_argument("--quiet", action="store_true")
    s.set_defaults(fn=cmd_archive)
    s = sub.add_parser("save", help="скачать фрагменты архива по запросу")
    s.add_argument("cam"); s.add_argument("times", nargs="?", help="ЧЧ:ММ-ЧЧ:ММ (сегодня)")
    s.add_argument("--day", default=day_default()); s.add_argument("--last", type=int, metavar="МИН", help="последние N минут")
    s.add_argument("--dry-run", action="store_true"); s.set_defaults(fn=cmd_save)
    s = sub.add_parser("live", help="ссылка live-потока")
    s.add_argument("cam"); s.add_argument("--play", action="store_true"); s.set_defaults(fn=cmd_live)
    s = sub.add_parser("snap", help="JPEG-кадр(ы) с камеры сейчас")
    s.add_argument("cam"); s.set_defaults(fn=cmd_snap)
    a = p.parse_args()
    import urllib.parse  # noqa
    a.fn(a)

if __name__ == "__main__":
    main()
