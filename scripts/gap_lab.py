#!/usr/bin/env python3
"""Офлайн-исследование: как сделать валидный live из лифтового потока БЕЗ перекодировки.
Гипотезы пользователя:
  A) копировать предыдущий кадр при отсутствии нового (заморозка);
  B) эмулировать I-кадры в сценах без движения.
Проверяем на реальном повреждённом сегменте."""
import os, re, subprocess, sys, glob, tempfile

def sh(cmd):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True)

def packets(ts, stream='v:0'):
    r = sh(f"ffprobe -v error -select_streams {stream} -show_entries packet=pts_time,flags,size -of csv=p=0 '{ts}'")
    out = []
    for line in r.stdout.splitlines():
        p = line.strip().split(',')
        if len(p) >= 2:
            try: out.append((float(p[0]), 'K' in p[1], int(p[2]) if len(p) > 2 else 0))
            except ValueError: pass
    return out

def gaps(pk, thr=1.0):
    return [(pk[i-1][0], pk[i][0], pk[i][0]-pk[i-1][0], pk[i][1]) for i in range(1, len(pk)) if pk[i][0]-pk[i-1][0] > thr]

seg = sorted(glob.glob('/srv/cams/video/Лифт_П1_пасс_*.ts'))[-6]
print(f"исследуем: {os.path.basename(seg)}")
pk = packets(seg)
g = gaps(pk)
print(f"  кадров {len(pk)}, дыр >1с: {len(g)}, потеряно {sum(x[2] for x in g):.0f}с, "
      f"заканчивается I-кадром: {sum(1 for x in g if x[3])}/{len(g)}")

# --- A: что даёт stream-copy в HLS ---
d1 = tempfile.mkdtemp()
sh(f"ffmpeg -hide_banner -loglevel error -y -i '{seg}' -c copy -f hls -hls_time 4 -hls_list_size 0 "
   f"-hls_segment_filename {d1}/seg_%03d.ts {d1}/index.m3u8")
pl1 = open(f'{d1}/index.m3u8').read()
durs1 = [float(x) for x in re.findall(r'#EXTINF:([\d.]+)', pl1)]
print(f"\n[A] stream-copy -> HLS: DISCONTINUITY={pl1.count('EXT-X-DISCONTINUITY')}, "
      f"сегментов={len(durs1)}, длиннее 6с: {sum(1 for x in durs1 if x > 6)} (макс {max(durs1):.1f}с)")
print("    => MSE получает '4-секдный' сегмент на 16с с дырой внутри — отсюда stall")

# --- B: copy + ручная разметка дыр как дисконтинуитетов (без реэнкода) ---
# ffmpeg 4.4 не умеет авто-теги; проверяем, спасает ли -hls_flags discont_start + split-by-time
d2 = tempfile.mkdtemp()
sh(f"ffmpeg -hide_banner -loglevel error -y -i '{seg}' -c copy -f hls -hls_time 4 -hls_list_size 0 "
   f"-hls_flags discont_start -hls_segment_filename {d2}/seg_%03d.ts {d2}/index.m3u8")
pl2 = open(f'{d2}/index.m3u8').read()
print(f"[B] copy + discont_start: DISCONTINUITY={pl2.count('EXT-X-DISCONTINUITY')} (ожидали 1 в начале)")

# --- C: заморозка последнего кадра = -vf fps=25 (декод/энкод), но СКОЛЬКО это стоит ---
d3 = tempfile.mkdtemp()
r = sh(f"bash -c \"time ffmpeg -hide_banner -loglevel error -y -i '{seg}' "
       f"-vf fps=25 -af aresample=async=1:first_pts=0 "
       f"-c:v libx264 -preset ultrafast -tune zerolatency -crf 26 -g 50 -pix_fmt yuv420p "
       f"-c:a aac -b:a 64k -f hls -hls_time 4 -hls_list_size 0 "
       f"-hls_segment_filename {d3}/seg_%03d.ts {d3}/index.m3u8\" 2>&1")
pl3 = open(f'{d3}/index.m3u8').read()
durs3 = [float(x) for x in re.findall(r'#EXTINF:([\d.]+)', pl3)]
pk3 = packets(f'{d3}/seg_000.ts')
print(f"[C] fps=25 + x264: сегментов={len(durs3)}, макс длительность={max(durs3):.1f}с, "
      f"дыр в 1-м сегменте: {len(gaps(pk3, 0.5))}")
print(f"    время: {[l.strip() for l in r.stderr.splitlines() if 'real' in l][:1]}")

# --- D: аппаратный энкодер? ---
r = sh("ffmpeg -hide_banner -encoders 2>/dev/null | grep -iE 'rkmpp|rockchip|mpp' | head -5")
print(f"[D] аппаратные энкодеры: {r.stdout.strip() or 'НЕТ (ffmpeg 4.4.2 без rkmpp)'}")
r = sh("ls /usr/lib/aarch64-linux-gnu/librockchip_mpp.so* /usr/lib/librockchip_mpp.so* 2>/dev/null | head -3")
print(f"    librockchip_mpp: {r.stdout.strip() or 'не найдена'}")

# --- E: проверка гипотезы B — правда ли в дырах нет движения (замер по всем дырам) ---
print("\n[E] движение в дырах (разница кадров до/после, по 8 случайным дырам):")
import cv2, numpy as np
random_g = g[::max(1, len(g)//8)][:8]
for a, b, dur, _ in random_g:
    def grab(t):
        o = f'/tmp/q_{abs(hash((a,b,t)))%10**8}.jpg'
        sh(f"ffmpeg -hide_banner -loglevel error -y -ss {t:.3f} -i '{seg}' -frames:v 1 -q:v 2 {o}")
        im = cv2.imread(o)
        if im is not None and im.shape[1] > 640:
            im = cv2.resize(im, (640, int(im.shape[0]*640/im.shape[1])))
        try: os.remove(o)
        except OSError: pass
        return im
    ia, ib = grab(a-0.04), grab(b)
    if ia is None or ib is None:
        print(f"    {a:.1f}->{b:.1f}: не извлечено"); continue
    h, w = min(ia.shape[0], ib.shape[0]), min(ia.shape[1], ib.shape[1])
    diff = cv2.absdiff(ia[:h,:w], ib[:h,:w]).mean()
    print(f"    дыра {a:6.1f}->{b:6.1f} ({dur:.1f}с): diff={diff:5.1f} "
          f"{'СТОЯЛО' if diff < 6 else ('слабо' if diff < 15 else 'ДВИЖЕНИЕ')}")
for p in (d1, d2, d3): sh(f"rm -rf {p}")
