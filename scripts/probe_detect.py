#!/usr/bin/env python3
"""Компактная матрица детекции: 6 реальных кадров x 2 порога. Вывод в stdout."""
import sys, glob, os, subprocess
sys.path.insert(0, "/home/orangepi/faces/vendor")
import cv2
from runtime.rknn_face_gallery_recognizer import RknnScrfdDetector
from runtime.rknn_model_zoo import resolve_rknn_model_pack

pack = resolve_rknn_model_pack(model_pack="buffalo_sc", model_zoo_root="/home/orangepi/faces/model_zoo")
det = RknnScrfdDetector(pack["detector_path"], metadata=pack["detector_meta"])
F = "/home/orangepi/probe_frame.jpg"

def grab(seg, n):
    if os.path.exists(F): os.remove(F)
    try:
        subprocess.run(["ffmpeg","-hide_banner","-loglevel","error","-y","-i",seg,
                        "-vf",f"select=eq(n\\,{n})","-frames:v","1","-q:v","2",F],
                       timeout=45, capture_output=True)
    except subprocess.TimeoutExpired:
        return None
    return cv2.imread(F) if os.path.exists(F) else None

def probe(tag, img):
    if img is None:
        print(f"{tag}: КАДР НЕ ИЗВЛЕЧЁН", flush=True); return
    out = []
    for th in (0.35, 0.12):
        det.det_thresh = th
        d,_ = det.detect(img, max_num=20)
        if d.shape[0]:
            ws = [int(d[i][2]-d[i][0]) for i in range(d.shape[0])]
            sc = [round(float(d[i][4]),3) for i in range(min(d.shape[0],5))]
            out.append(f"th{th}: {d.shape[0]} рамок, ширины {ws[:4]}, scores {sc}")
        else:
            out.append(f"th{th}: 0")
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    print(f"{tag} {img.shape[1]}x{img.shape[0]} lapl={cv2.Laplacian(g,cv2.CV_64F).var():.0f}", flush=True)
    for o in out: print(f"    {o}", flush=True)

# окна: по 1 кадру с 2 камер + архив вечера: по 1 кадру с 2 камер
jobs = []
for pre in ("Улица_13","Улица_12","Лифт_П1_пасс"):
    segs = sorted(glob.glob(f"/dev/shm/live/{pre}/seg_*.ts"))
    if len(segs) >= 3: jobs.append((f"WIN {pre}", segs[-3]))
for pre in ("Улица_13","Лифт_П1_пасс"):
    files = sorted(glob.glob(f"/srv/cams/video/{pre}_20261129_1[89]*.ts"))
    if files: jobs.append((f"ARCH {pre} {os.path.basename(files[0])[15:21]}", files[0]))

for tag, seg in jobs:
    probe(tag, grab(seg, 120))

os.path.exists(F) and os.remove(F)
print("PROBE DONE", flush=True)
