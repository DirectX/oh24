#!/usr/bin/env python3
"""Диагностика нулевой детекции: in-process SCRFD с вариацией DET_THRESH и min_face
на РЕАЛЬНЫХ кадрах (RAM-окна + архив). API не годится — он уже режет на 0.35.
Запускать nice 19. NPU-контект второй, но монитор 1Гц — конкуренция кратковременна."""
import glob, os, subprocess, sys, tempfile
sys.path.insert(0, "/home/orangepi/faces/vendor")
import numpy as np, cv2
from runtime.rknn_face_gallery_recognizer import RknnScrfdDetector, norm_crop
from runtime.rknn_model_zoo import resolve_rknn_model_pack

F = "/tmp/diag_frame.jpg"
pack = resolve_rknn_model_pack(model_pack="buffalo_sc", model_zoo_root="/home/orangepi/faces/model_zoo")
det = RknnScrfdDetector(pack["detector_path"], metadata=pack["detector_meta"])

def frame_from(seg, n=50):
    if os.path.exists(F):
        os.remove(F)
    try:
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                        "-i", seg, "-vf", f"select=eq(n\\,{n})", "-frames:v", "1",
                        "-q:v", "2", F], timeout=90, capture_output=True)
    except subprocess.TimeoutExpired:
        return None
    return F if (os.path.exists(F) and os.path.getsize(F) > 1000) else None

def face_w(b): return b[2] - b[0]

def report(tag, seg):
    p = frame_from(seg)
    if not p:
        print(f"  {tag}: кадр НЕ извлечён ({os.path.basename(seg)})")
        return
    img = cv2.imread(p)
    h, w = img.shape[:2]
    line = f"  {tag} ({w}x{h}):"
    found_any = False
    for th in (0.35, 0.25, 0.15, 0.08):
        det.det_thresh = th
        d, k = det.detect(img, max_num=20)
        if d.shape[0]:
            ws = sorted((face_w([int(x) for x in d[i][:4]]) for i in range(d.shape[0])), reverse=True)
            sc = [round(float(x), 3) for x in d[:, 4]][:6]
            line += f" th={th}: {d.shape[0]} рамок, ширины {ws[:5]}, scores {sc}"
            found_any = True
        else:
            line += f" th={th}: 0"
    print(line)
    if not found_any:
        # нет даже на 0.08 — проблема не в пороге
        g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        print(f"      резкость (Лаплас): {cv2.Laplacian(g, cv2.CV_64F).var():.1f}, "
              f"средняя яркость {g.mean():.0f}")

print("== RAM-окна: закрытые сегменты (кадры по центру) ==")
for pre in ("Улица_13", "Улица_12", "Лифт_П1_пасс", "Лифт_П1_Груз"):
    segs = sorted(glob.glob(f"/dev/shm/live/{pre}/seg_*.ts"))
    for s in segs[-4:-1]:
        report(pre, s)

print("== архив за сегодня: утро/день/вечер ==")
day = "20261129"
for pre in ("Улица_13", "Лифт_П1_пасс"):
    files = sorted(glob.glob(f"/srv/cams/video/{pre}_{day}_*.ts"))
    if not files:
        print(f"  {pre}: нет файлов за {day}")
        continue
    print(f"  {pre}: всего {len(files)} файлов")
    for idx in (len(files)//5, len(files)//2, max(len(files)-2, 0)):
        report(f"{pre}[{idx}]", files[idx])

os.path.exists(F) and os.remove(F)
