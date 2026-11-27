#!/usr/bin/env python3
"""Облегчённая версия gap_lab: 60-сек slice, все проверки за <2 мин."""
import os, re, subprocess, tempfile, glob

def sh(cmd):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True)

def packets(ts, stream='v:0'):
    r = sh(f"ffprobe -v error -select_streams {stream} -show_entries packet=pts_time,flags -of csv=p=0 '{ts}'")
    out = []
    for line in r.stdout.splitlines():
        p = line.strip().split(',')
        if len(p) >= 2:
            try: out.append((float(p[0]), 'K' in p[1]))
            except ValueError: pass
    return out

def gaps(pk, thr=1.0):
    return [(pk[i-1][0], pk[i][0], pk[i][0]-pk[i-1][0], pk[i][1])
            for i in range(1, len(pk)) if pk[i][0]-pk[i-1][0] > thr]

seg_full = sorted(glob.glob('/srv/cams/video/Лифт_П1_пасс_*.ts'))[-6]
work = tempfile.mkdtemp()
seg = f'{work}/slice.ts'
print(f"исследуем: 60с slice из {os.path.basename(seg_full)}")
r = sh(f"ffmpeg -hide_banner -loglevel error -y -ss 60 -t 60 -i '{seg_full}' -c copy {seg}")
if r.returncode:
    sh(f"ffmpeg -hide_banner -loglevel error -y -ss 60 -t 60 -i '{seg_full}' -c:v libx264 -preset ultrafast -crf 30 -c:a copy {seg}")
pk = packets(seg)
g = gaps(pk)
print(f"  кадров {len(pk)}, дыр >1с: {len(g)}, потеряно {sum(x[2] for x in g):.0f}с, "
      f"заканчивается I-кадром: {sum(1 for x in g if x[3])}/{len(g)}")

print("\n== аппаратные энкодеры RK3588 ==")
r = sh("ffmpeg -hide_banner -encoders 2>/dev/null | grep -iE 'rkmpp|rockchip|h264_mpp'")
print(r.stdout.strip() or "  в ffmpeg НЕТ rkmpp")
r = sh("ls /usr/lib/aarch64-linux-gnu/librockchip_mpp* /usr/lib/librockchip_mpp* 2>/dev/null")
print(f"  librockchip_mpp: {r.stdout.strip() or 'не установлена'}")
r = sh("gst-inspect-1.0 mpph264enc 2>/dev/null | head -2")
print(f"  gstreamer mpph264enc: {'ЕСТЬ' if 'mpp' in r.stdout.lower() else 'нет'}")

print("\n== [A] stream-copy в HLS: что получает браузер ==")
d1 = tempfile.mkdtemp()
sh(f"ffmpeg -hide_banner -loglevel error -y -i {seg} -c copy -f hls -hls_time 4 -hls_list_size 0 "
   f"-hls_segment_filename {d1}/seg_%03d.ts {d1}/index.m3u8")
pl1 = open(f'{d1}/index.m3u8').read()
durs1 = [float(x) for x in re.findall(r'#EXTINF:([\d.]+)', pl1)]
print(f"  DISCONTINUITY={pl1.count('EXT-X-DISCONTINUITY')}, сегментов={len(durs1)}, "
      f"max={max(durs1):.1f}с, >6с: {sum(1 for x in durs1 if x > 6)}")
bad = [f'{d1}/seg_{i:03d}.ts' for i, d in enumerate(durs1) if d > 6]
for b in bad[:2]:
    pkb = packets(b)
    print(f"  внутри {os.path.basename(b)} ({[d for d in durs1 if d>6][0]:.0f}с): дыр {len(gaps(pkb,0.5))}")

print("\n== [B] copy + -avoid_negative_ts/makesafe (перенумерация без реэнкода) ==")
d2 = tempfile.mkdtemp()
r = sh(f"ffmpeg -hide_banner -loglevel error -y -fflags +genpts -i {seg} -c copy "
       f"-avoid_negative_ts make_zero -f hls -hls_time 4 -hls_list_size 0 "
       f"-hls_segment_filename {d2}/seg_%03d.ts {d2}/index.m3u8")
pl2 = open(f'{d2}/index.m3u8').read()
durs2 = [float(x) for x in re.findall(r'#EXTINF:([\d.]+)', pl2)]
pk2 = packets(f'{d2}/seg_000.ts')
print(f"  сегментов={len(durs2)}, max={max(durs2):.1f}с, DISCONTINUITY={pl2.count('EXT-X-DISCONTINUITY')}")
print(f"  дыр в 1-м сегменте после genpts: {len(gaps(pk2,0.5))}")

print("\n== [C] заморозка: fps=25 на 60с-слайсе (CPU-цена) ==")
d3 = tempfile.mkdtemp()
r = sh(f"bash -c \"TIMEFORMAT=%R; time ffmpeg -hide_banner -loglevel error -y -i {seg} "
       f"-vf fps=25 -af aresample=async=1:first_pts=0 "
       f"-c:v libx264 -preset ultrafast -tune zerolatency -crf 26 -g 50 -pix_fmt yuv420p "
       f"-c:a aac -b:a 64k -f hls -hls_time 4 -hls_list_size 0 "
       f"-hls_segment_filename {d3}/seg_%03d.ts {d3}/index.m3u8\" 2>&1")
t_c = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else '?'
pl3 = open(f'{d3}/index.m3u8').read()
durs3 = [float(x) for x in re.findall(r'#EXTINF:([\d.]+)', pl3)]
pk3 = packets(f'{d3}/seg_000.ts')
print(f"  время на 60с слайса: {t_c}с (x2 realtime-фактор = {60/float(t_c):.1f}x если число)")
print(f"  сегментов={len(durs3)}, max={max(durs3):.1f}с, дыр в 1-м сегменте: {len(gaps(pk3,0.5))}")
sz = sum(os.path.getsize(f'{d3}/{f}') for f in os.listdir(d3) if f.endswith('.ts'))
print(f"  битрейт результата: {sz*8/60/1000:.0f} кбит/с (исходник ~1000-2000)")

print("\n== [D] ffmpeg -vf fps vs -r vs mpdecimate (сравнение подходов на 60с) ==")
for name, vf in [('fps=25', 'fps=25'), ('r=25', 'r=25'),
                 ('mpdecimate+fps', 'mpdecimate,fps=25')]:
    d4 = tempfile.mkdtemp()
    r = sh(f"ffmpeg -hide_banner -loglevel error -y -i {seg} -vf {vf} "
           f"-c:v libx264 -preset ultrafast -crf 26 -g 50 -pix_fmt yuv420p -an -f hls "
           f"-hls_time 4 -hls_list_size 0 -hls_segment_filename {d4}/s_%03d.ts {d4}/i.m3u8")
    try:
        pl = open(f'{d4}/i.m3u8').read()
        durs = [float(x) for x in re.findall(r'#EXTINF:([\d.]+)', pl)]
        pkx = packets(f'{d4}/s_000.ts')
        print(f"  {name:14s}: сегментов={len(durs)}, max={max(durs):.1f}с, "
              f"дыр>0.5с: {len(gaps(pkx,0.5))}, кадров/с в 1-м сегменте: {len(pkx)/max(durs[0],0.1):.1f}")
    except Exception as e:
        print(f"  {name}: сбой {e}")
    sh(f"rm -rf {d4}")

for p in (work, d1, d2, d3):
    sh(f"rm -rf {p}")
