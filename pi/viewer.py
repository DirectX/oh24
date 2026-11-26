#!/usr/bin/env python3
"""oh24-viewer — лёгкий веб-плеер архива/лайв камер onlinehome24.

Принципы:
  * НЕ влияет на запись: только чтение файлов с карты, stdlib, Nice=19,
    IOSchedulingClass=idle, MemoryMax=128M (задаётся systemd-юнитом).
  * Live идут напрямую с CDN платформы (CORS позволяет) — сервер их не проксирует.
  * Архив: .m3u8-плейлисты генерируются на лету из имён файлов сегментов,
    сам транспорт (video/mp2t) отдаётся с Range-поддержкой.
"""
import json, os, re, threading, urllib.parse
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
CAMLIST = os.environ.get("OH24_CAMLIST", "/srv/cams/cameras.list")
HLSJS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hls.min.js")
HOME_LABEL = os.environ.get("OH24_HOME_LABEL", "Камеры")
PORT = int(os.environ.get("OH24_VIEWER_PORT", "8090"))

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
        c["days"] = sorted(days, reverse=True)
    return cams

def find_files(prefix, day):
    """day='YYYY-MM-DD' -> [(start_hhmmss, filename, size)] sorted."""
    d = day.replace("-", "")
    out = []
    for f in os.listdir(VIDEO_DIR):
        m = SEG_RE.match(f)
        if m and m.group("prefix") == prefix and m.group("d") == d:
            out.append((m.group("t"), f, os.path.getsize(os.path.join(VIDEO_DIR, f))))
    return sorted(out)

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
    p = os.path.join(VIDEO_DIR, os.path.basename(fname))
    if not os.path.isfile(p):
        return None
    return ("#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:600\n"
            "#EXT-X-MEDIA-SEQUENCE:0\n#EXTINF:600.0,\n/media/"
            + urllib.parse.quote(os.path.basename(fname)) + "\n#EXT-X-ENDLIST")

PAGE = """<!doctype html><html lang=ru><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>__HOME_LABEL__ — камеры</title>
<script src=/hls.min.js></script><style>
:root{--bg:#111418;--pan:#1b2026;--txt:#e8eaed;--dim:#9aa4af;--acc:#4da3ff;--grn:#3ddc84}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);
font:14px/1.45 system-ui,sans-serif;display:flex;height:100vh;height:100dvh;overflow:hidden}
#side{width:230px;background:var(--pan);padding:10px;overflow-y:auto;flex-shrink:0}
#side h1{font-size:15px;margin:4px 6px 10px}#side .cam{padding:7px 9px;border-radius:7px;
cursor:pointer;margin-bottom:2px;color:var(--txt);display:flex;justify-content:space-between}
#side .cam:hover{background:#242b33}#side .cam.on{background:#2b3a4d;color:var(--acc)}
#side .off{color:var(--dim);font-size:12px}
#main{flex:1;display:flex;flex-direction:column;min-width:0}
#bar{display:flex;gap:8px;padding:8px 12px;align-items:center;background:var(--pan);flex-wrap:wrap}
#bar select,#bar button{background:#232a32;color:var(--txt);border:1px solid #333c46;
border-radius:7px;padding:6px 10px;font:inherit;cursor:pointer}
#bar button.pri{background:var(--acc);color:#04121f;border:0;font-weight:600}
#wrap{flex:1;display:flex;min-height:0}
#stage{flex:1;display:flex;align-items:center;justify-content:center;background:#000;min-width:0}
video{max-width:100%;max-height:100%;width:auto;height:auto}
#segs{width:250px;background:var(--pan);overflow-y:auto;padding:8px;flex-shrink:0}
#segs .seg{padding:7px 9px;border-radius:7px;cursor:pointer;margin-bottom:3px;
font-variant-numeric:tabular-nums;display:flex;justify-content:space-between}
#segs .seg:hover{background:#242b33}#segs .seg.on{background:#2b3a4d;color:var(--acc)}
#segs .sz{color:var(--dim);font-size:12px}
#note{color:var(--dim);padding:0 12px 8px}
.sideNote{padding:10px 6px;color:var(--dim);font-size:12px}
/* ---------- мобиль: сайдбар и сегменты — горизонтальные ленты чипов ---------- */
@media (max-width:760px){
 body{flex-direction:column}
 #side{width:100%;display:flex;align-items:center;gap:6px;padding:6px 8px;overflow-x:auto;
  overflow-y:hidden;white-space:nowrap;order:0}
 #side h1{display:none}#side .sideNote{display:none}
 #cams{display:flex;gap:6px}
 #side .cam{background:#242b33;border-radius:16px;padding:8px 13px;margin:0;flex-shrink:0}
 #side .cam.on{background:var(--acc);color:#04121f;font-weight:600}
 #side .off{display:none}
 #main{min-height:0}
 #bar{padding:6px 8px;gap:6px}
 #bar select,#bar button{padding:8px 10px}
 #wrap{flex-direction:column}
 #stage{min-height:0}
 #segs{width:100%;display:flex;gap:6px;overflow-x:auto;overflow-y:hidden;padding:6px 8px;
  flex-shrink:0;border-top:1px solid #2a313a}
 #segs .seg{background:#242b33;border-radius:14px;padding:7px 11px;margin:0;flex-shrink:0;
  white-space:nowrap;gap:8px}
 #segs .seg.on{background:var(--acc);color:#04121f}
 #note{padding:0 8px 4px;font-size:12px}
}
</style></head><body>
<div id=side><h1>📹 __HOME_LABEL__</h1><div id=cams></div>
<div class=sideNote>live — напрямую с сервера дома;<br>архив — с карты OrangePi</div></div>
<div id=main>
 <div id=bar>
  <button id=bLive class=pri>🔴 Live</button>
  <select id=day></select>
  <span style="color:var(--dim)">архив:</span>
  <select id=seg></select>
  <button id=bPlay>▶ сегмент</button>
  <button id=bDay>▶ весь день</button>
  <a id=bDl style="margin-left:auto;color:var(--acc);text-decoration:none;align-self:center">⬇ скачать .ts</a>
 </div>
 <div id=wrap><div id=stage><video id=v controls autoplay muted playsinline></video></div>
 <div id=segs></div></div>
 <div id=note></div>
</div>
<script>
const v=document.getElementById('v'),camsEl=document.getElementById('cams'),
dayEl=document.getElementById('day'),segEl=document.getElementById('seg'),
segsEl=document.getElementById('segs'),note=document.getElementById('note');
let CAMS=[],cur=null,hls=null;
function mkHls(){if(hls){hls.destroy();hls=null}
 if(!Hls.isSupported()){note.textContent='hls.js не поддерживается этим браузером';return null}
 hls=new Hls({lowLatencyMode:false});hls.attachMedia(v);
 hls.on(Hls.Events.ERROR,(e,d)=>{if(d.fatal)note.textContent='ошибка: '+d.details});
 return hls}
function esc(s){return s.replace(/</g,'&lt;')}
function renderCams(){camsEl.innerHTML='';for(const c of CAMS){
 const d=document.createElement('div');d.className='cam'+(cur&&cur.id==c.id?' on':'');
 d.innerHTML=`<span>${esc(c.name)}</span>`+(c.days.length?'':`<span class=off>нет архива</span>`);
 d.onclick=()=>{cur=c;renderCams();renderDays();goLive()};camsEl.appendChild(d)}}
function renderDays(){dayEl.innerHTML='';for(const d of cur.days){
 const o=document.createElement('option');o.value=o.textContent=d;dayEl.appendChild(o)}renderSegs()}
async function renderSegs(){if(!cur)return;
 const r=await fetch(`/api/segments?cam=${cur.id}&day=${dayEl.value}`);
 const list=await r.json();segsEl.innerHTML='';segEl.innerHTML='';
 for(const[t,f,sz]of list){
  const hh=t.slice(0,2),mm=t.slice(2,4);
  const d=document.createElement('div');d.className='seg';
  d.innerHTML=`<span>${hh}:${mm}–+10м</span><span class=sz>${(sz/1048576).toFixed(0)} МБ</span>`;
  d.onclick=()=>{document.querySelectorAll('.seg').forEach(x=>x.classList.remove('on'));
   d.classList.add('on');playUrl('/seg.m3u8?f='+encodeURIComponent(f),`${cur.name} ${hh}:${mm}`)};
  segsEl.appendChild(d);
  const o=document.createElement('option');o.value=f;o.textContent=`${hh}:${mm}`;segEl.appendChild(o)}
 if(list.length)bDlShow('/media/'+encodeURIComponent(list[0][1]))}
function bDlShow(u){bDl.href=u;note.textContent=''}
function playUrl(u,label){const h=mkHls();if(!h)return;h.loadSource(u);h.startLoad();
 note.textContent=label?'▷ '+label:''}
function goLive(){if(!cur)return;
 if(!cur.live){note.textContent='камера офлайн — live недоступен';return}
 playUrl(cur.live,cur.name+' — прямой эфир (напрямую с сервера)')}
bLive.onclick=goLive;
bPlay.onclick=()=>playUrl('/seg.m3u8?f='+encodeURIComponent(segEl.value),'сегмент '+segEl.value);
bDay.onclick=()=>playUrl(`/day.m3u8?cam=${cur.id}&day=${dayEl.value}`,`весь день ${dayEl.value}`);
dayEl.onchange=renderSegs;
(async()=>{CAMS=await(await fetch('/api/state')).json();
 if(!CAMS.length){note.textContent='нет камер в списке';return}
 cur=CAMS[0];renderCams();renderDays();goLive()})();
</script></body></html>"""
PAGE = PAGE.replace("__HOME_LABEL__", HOME_LABEL)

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
        full = os.path.join(VIDEO_DIR, os.path.basename(path))
        if not os.path.isfile(full):
            # сырые UTF-8 байты в URL приходят как latin-1 — разворачиваем обратно
            alt = path.encode("latin-1", "ignore").decode("utf-8", "ignore")
            full = os.path.join(VIDEO_DIR, os.path.basename(alt))
            if not os.path.isfile(full):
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
    def do_HEAD(self): self.do_GET()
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
        elif u.path.startswith("/media/"):
            self._file(urllib.parse.unquote(u.path[len("/media/"):]))
        elif u.path == "/download":
            self._file(urllib.parse.unquote(q.get("f", [""])[0]),
                       'attachment; filename="archive.ts"')
        else:
            self._send(404, "404", "text/plain")

def main():
    threading.stack_size(256 * 1024)
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), H)
    srv.daemon_threads = True
    srv.serve_forever()

if __name__ == "__main__":
    main()
