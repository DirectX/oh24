#!/usr/bin/env python3
"""Аудит аудио-трека архива: уровень (volumedetect) и фактическая доля в файле.
Запускать на Pi: по одному сегменту на камеру, последовательно, nice 19."""
import os, re, subprocess, sys

VID = "/srv/cams/video"
cams = {}
for line in open("/srv/cams/cameras.list", encoding="utf-8"):
    if line.startswith("#"):
        continue
    p = line.strip().split("|")
    if len(p) >= 4 and p[0] == "OK":
        cams[p[2]] = p[1]

def probe(path, args):
    return subprocess.run(["ffprobe", "-v", "error"] + args + [path],
                          capture_output=True, text=True).stdout.strip()

def vol(path):
    r = subprocess.run(["nice", "-n", "19", "ffmpeg", "-hide_banner", "-nostats",
                        "-i", path, "-map", "0:a:0?", "-af", "volumedetect",
                        "-f", "null", "-"], capture_output=True, text=True)
    out = r.stderr
    mean = re.search(r"mean_volume:\s*([-0-9.]+) dB", out)
    mx = re.search(r"max_volume:\s*([-0-9.]+) dB", out)
    return (mean.group(1) if mean else None), (mx.group(1) if mx else None)

print(f"{'камера':<16} {'размер сегм.':>13} {'аудио':>10} {'доля':>7}  уровни (mean/max dB)")
tot_share = []
for name, cid in cams.items():
    pre = name.replace(" ", "_")
    fs = sorted(f for f in os.listdir(VID) if f.startswith(pre + "_") and f.endswith(".ts"))
    if not fs:
        print(f"{name:<16} — нет архива"); continue
    path = os.path.join(VID, fs[-1])
    size = os.path.getsize(path)
    has_a = probe(path, ["-select_streams", "a:0", "-show_entries",
                         "stream=codec_name", "-of", "csv=p=0"])
    if not has_a:
        print(f"{name:<16} {size/1048576:>12.1f}М  {'—':>10} {'—':>7}  аудио нет в потоке")
        continue
    # фактический размер аудио-трека: копируем только его
    tmp = "/tmp/aud_probe.mp4"
    subprocess.run(["nice", "-n", "19", "ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-y", "-i", path, "-map", "0:a:0?", "-c", "copy", tmp],
                   capture_output=True)
    asz = os.path.getsize(tmp) if os.path.exists(tmp) else 0
    try: os.remove(tmp)
    except OSError: pass
    share = asz / size * 100 if size else 0
    tot_share.append(share)
    m, x = vol(path)
    print(f"{name:<16} {size/1048576:>12.1f}М {asz/1048576:>9.1f}М {share:>6.1f}%  mean={m} max={x}")

if tot_share:
    avg = sum(tot_share) / len(tot_share)
    print(f"\nсредняя доля аудио: {avg:.1f}% — экономия карты при отказе от звука")
