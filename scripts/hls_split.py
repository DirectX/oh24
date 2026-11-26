#!/usr/bin/env python3
"""Скачивает HLS-сегменты, ищет провалы по времени и режет запись
(без перекодирования) на непрерывные куски."""

import argparse
import csv
import datetime
import json
import math
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import urljoin

import m3u8
import requests


def fetch(session, url, attempts=3):
    last = None
    for n in range(attempts):
        try:
            r = session.get(url, timeout=(10, 30))
            r.raise_for_status()
            return r
        except requests.RequestException as exc:
            last = exc
            if n + 1 < attempts:
                time.sleep(n + 1)
    raise RuntimeError(str(last))


def load_playlist(session, url):
    r = fetch(session, url)
    return m3u8.loads(r.text), r.url


def media_playlist(session, url):
    for _ in range(5):
        pl, real = load_playlist(session, url)
        if not pl.is_variant:
            return pl, real
        if not pl.playlists:
            raise RuntimeError("Master playlist пуст.")
        best = max(pl.playlists,
                   key=lambda v: v.stream_info.bandwidth or 0)
        url = urljoin(real, best.uri)
    raise RuntimeError("Слишком много вложенных плейлистов.")


def num(value):
    try:
        x = float(value)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def parse_rate(value):
    try:
        a, b = value.split("/")
        x = float(a) / float(b)
        return x if math.isfinite(x) and x > 0 else None
    except (AttributeError, ValueError, ZeroDivisionError):
        return None


def probe_segment(path):
    """Возвращает (fps, [(pts, is_key), ...]) видеопакетов."""
    cmd = [
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_streams", "-show_packets",
        "-show_entries",
        "stream=r_frame_rate:packet=pts_time,dts_time,flags",
        "-of", "json", str(path),
    ]
    r = subprocess.run(cmd, capture_output=True, text=True,
                       errors="replace", timeout=90)
    if r.returncode:
        raise RuntimeError(f"ffprobe, код {r.returncode}")
    data = json.loads(r.stdout)
    fps = None
    if data.get("streams"):
        fps = parse_rate(data["streams"][0].get("r_frame_rate"))
    pkts = []
    for p in data.get("packets", []):
        t = num(p.get("pts_time"))
        if t is None:
            t = num(p.get("dts_time"))
        if t is not None:
            pkts.append((t, "K" in p.get("flags", "")))
    if not pkts:
        raise RuntimeError("нет видеопакетов")
    return fps, pkts


def container_start(path):
    cmd = ["ffprobe", "-v", "error", "-show_entries",
           "format=start_time", "-of", "csv=p=0", str(path)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    return num(r.stdout.strip())


def cut(src, dst, start, duration):
    cmd = [
        "ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-y",
        "-ss", f"{start:.3f}", "-i", str(src),
        "-t", f"{duration:.3f}",
        "-map", "0:v:0", "-map", "0:a?", "-c", "copy",
        "-avoid_negative_ts", "make_zero", str(dst),
    ]
    r = subprocess.run(cmd, capture_output=True, text=True,
                       errors="replace", timeout=300)
    return r.returncode, r.stderr.strip()


def verify(path):
    """Число видеопакетов в куске и ключевой ли первый."""
    cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0",
           "-show_entries", "packet=flags", "-of", "csv=p=0",
           str(path)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    lines = [x.strip() for x in r.stdout.splitlines() if x.strip()]
    return len(lines), bool(lines) and lines[0].startswith("K")


def finalize(run, fps, args, out, gap_rows, piece_rows, stats):
    pkts = sorted(run["pkts"], key=lambda p: p[0])
    if not pkts:
        return
    rid = run["id"]
    step = 1 / fps
    thr = args.gap_factor * step
    t0 = pkts[0][0]

    concat = out / f"run_{rid:02d}.ts"
    with concat.open("wb") as dst:
        for _, path in run["segs"]:
            dst.write(path.read_bytes())
    base = container_start(concat)

    stats["frames"] += len(pkts)
    stats["span"] += pkts[-1][0] - t0 + step

    groups = [[pkts[0]]]
    for prev, cur in zip(pkts, pkts[1:]):
        delta = cur[0] - prev[0]
        if delta > thr:
            lost = delta - step
            missing = max(0, round(delta / step) - 1)
            gap_rows.append({
                "run": rid, "type": "missing",
                "from_s": round(prev[0] - t0, 3),
                "to_s": round(cur[0] - t0, 3),
                "lost_s": round(lost, 3),
                "missing_frames": missing,
                "seg_before": prev[2], "seg_after": cur[2],
            })
            stats["gaps"] += 1
            stats["lost"] += lost
            stats["max_gap"] = max(stats["max_gap"], lost)
            groups.append([])
        groups[-1].append(cur)

    for n, g in enumerate(groups, 1):
        idx = next((i for i, p in enumerate(g) if p[1]), None)
        if idx is None:
            gap_rows.append({
                "run": rid, "type": "no_keyframe",
                "from_s": round(g[0][0] - t0, 3),
                "to_s": round(g[-1][0] - t0, 3),
                "lost_s": round(g[-1][0] - g[0][0] + step, 3),
                "missing_frames": len(g),
                "seg_before": g[0][2], "seg_after": g[-1][2],
            })
            continue
        if idx > 0:
            gap_rows.append({
                "run": rid, "type": "undecodable_head",
                "from_s": round(g[0][0] - t0, 3),
                "to_s": round(g[idx][0] - t0, 3),
                "lost_s": round(g[idx][0] - g[0][0], 3),
                "missing_frames": idx,
                "seg_before": g[0][2], "seg_after": g[idx][2],
            })

        good = g[idx:]
        kf = good[0][0]
        dur = good[-1][0] - kf + step
        row = {
            "run": rid, "piece": n, "file": "",
            "from_s": round(kf - t0, 3),
            "to_s": round(good[-1][0] - t0 + step, 3),
            "duration_s": round(dur, 3), "frames": len(good),
            "seg_first": good[0][2], "seg_last": good[-1][2],
            "status": "", "note": "",
        }
        if dur < args.min_piece:
            row["status"] = "SKIPPED_SHORT"
            piece_rows.append(row)
            continue
        if base is None:
            row["status"] = "NOT_CUT"
            row["note"] = "не определён start_time контейнера"
            piece_rows.append(row)
            continue

        name = f"piece_{rid:02d}_{n:03d}.mkv"
        dst = out / "pieces" / name
        code, err = cut(concat, dst, kf - base + 0.005, dur)
        row["file"] = name
        if code:
            row["status"] = "CUT_ERROR"
            row["note"] = err[:200]
        else:
            count, first_key = verify(dst)
            if count == len(good) and first_key:
                row["status"] = "OK"
                stats["pieces"] += 1
                stats["saved"] += dur
            else:
                row["status"] = "CHECK"
                row["note"] = (f"пакетов {count}, ожидалось "
                               f"{len(good)}; первый ключевой: "
                               f"{first_key}")
        piece_rows.append(row)
        print(f"  кусок {name}: {row['status']} "
              f"{row['duration_s']} с", flush=True)

    if not args.keep_concat:
        concat.unlink()


def write_csv(path, rows, fields):
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def main():
    ap = argparse.ArgumentParser(
        description="Поиск провалов в HLS и нарезка непрерывных кусков.")
    ap.add_argument("url", help="URL master/media m3u8")
    ap.add_argument("--count", type=int, default=20,
                    help="число сегментов (20)")
    ap.add_argument("--out", default="hls_split", help="каталог вывода")
    ap.add_argument("--fps", type=float,
                    help="ожидаемый FPS, иначе из потока")
    ap.add_argument("--gap-factor", type=float, default=1.5,
                    help="порог провала в кадровых интервалах (1.5)")
    ap.add_argument("--min-piece", type=float, default=2.0,
                    help="минимальная длина куска, с (2)")
    ap.add_argument("--label", default="",
                    help="метка камеры для общей сводки")
    ap.add_argument("--keep-concat", action="store_true",
                    help="не удалять склеенные run_NN.ts")
    ap.add_argument("--idle-timeout", type=float, default=120,
                    help="стоп, если нет новых сегментов, с (120)")
    args = ap.parse_args()

    if args.count <= 0 or args.gap_factor <= 1 or args.min_piece < 0:
        ap.error("Проверьте count, gap-factor, min-piece.")
    if args.fps is not None and args.fps <= 0:
        ap.error("FPS должен быть положительным.")
    for exe in ("ffmpeg", "ffprobe"):
        if not shutil.which(exe):
            ap.error(f"{exe} не найден в PATH.")

    out = Path(args.out)
    (out / "segments").mkdir(parents=True, exist_ok=True)
    (out / "pieces").mkdir(exist_ok=True)

    runs = []
    cur = None
    fps = args.fps
    seen = set()
    done = 0
    last_seq = None
    last_new = time.monotonic()

    try:
        with requests.Session() as s:
            pl, murl = media_playlist(s, args.url)
            while done < args.count:
                for i, seg in enumerate(pl.segments):
                    seq = int(pl.media_sequence or 0) + i
                    if seq in seen:
                        continue
                    seen.add(seq)
                    done += 1
                    last_new = time.monotonic()

                    new_run = (cur is None or last_seq is None
                               or seq != last_seq + 1
                               or seg.discontinuity)
                    if new_run:
                        cur = {"id": len(runs) + 1,
                               "segs": [], "pkts": []}
                        runs.append(cur)
                        if last_seq is not None and seq != last_seq + 1:
                            print(f"  пропуск sequence "
                                  f"{last_seq + 1}..{seq - 1}")
                    last_seq = seq

                    try:
                        if seg.key and seg.key.method not in (
                                None, "NONE"):
                            raise RuntimeError("шифрование")
                        if seg.byterange or seg.init_section:
                            raise RuntimeError("BYTERANGE/fMP4")
                        r = fetch(s, urljoin(murl, seg.uri))
                        if not r.content:
                            raise RuntimeError("пустой сегмент")
                        path = out / "segments" / f"{seq}.ts"
                        path.write_bytes(r.content)
                        f, pk = probe_segment(path)
                        if fps is None:
                            fps = f
                        cur["segs"].append((seq, path))
                        cur["pkts"].extend((t, k, seq) for t, k in pk)
                        print(f"[{done}/{args.count}] seq={seq} "
                              f"пакетов={len(pk)}", flush=True)
                    except Exception as exc:
                        print(f"[{done}/{args.count}] seq={seq} "
                              f"ОШИБКА: {exc}", flush=True)
                        cur = None

                    if done >= args.count:
                        break

                if done >= args.count or pl.is_endlist:
                    break
                if time.monotonic() - last_new > args.idle_timeout:
                    print("Нет новых сегментов, остановка.")
                    break
                time.sleep(min(5.0, max(
                    0.5, float(pl.target_duration or 2) / 2)))
                try:
                    pl, murl = load_playlist(s, murl)
                except Exception as exc:
                    print(f"Ошибка обновления плейлиста: {exc}")
    except KeyboardInterrupt:
        print("\nОстановлено, обрабатываю уже скачанное.")

    if not fps:
        raise SystemExit("FPS не определён, задайте --fps.")

    gap_rows, piece_rows = [], []
    stats = {"frames": 0, "span": 0.0, "gaps": 0, "lost": 0.0,
             "max_gap": 0.0, "pieces": 0, "saved": 0.0}
    for run in runs:
        if run["pkts"]:
            print(f"Обработка run {run['id']}...", flush=True)
            finalize(run, fps, args, out, gap_rows, piece_rows, stats)

    write_csv(out / "gaps.csv", gap_rows,
              ["run", "type", "from_s", "to_s", "lost_s",
               "missing_frames", "seg_before", "seg_after"])
    write_csv(out / "pieces.csv", piece_rows,
              ["run", "piece", "file", "from_s", "to_s", "duration_s",
               "frames", "seg_first", "seg_last", "status", "note"])

    span = stats["span"]
    eff = stats["frames"] / span if span else 0
    summary = {
        "label": args.label,
        "time": datetime.datetime.now().isoformat(timespec="seconds"),
        "nominal_fps": round(fps, 3),
        "frames": stats["frames"],
        "span_s": round(span, 1),
        "effective_fps": round(eff, 2),
        "gaps": stats["gaps"],
        "lost_s": round(stats["lost"], 1),
        "max_gap_s": round(stats["max_gap"], 2),
        "pieces_saved": stats["pieces"],
        "saved_s": round(stats["saved"], 1),
        "saved_pct": round(100 * stats["saved"] / span, 1)
        if span else 0,
    }
    sfile = Path("hls_summary.csv")
    new = not sfile.exists()
    with sfile.open("a", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(summary))
        if new:
            w.writeheader()
        w.writerow(summary)

    print("\nИтог:")
    for k, v in summary.items():
        print(f"  {k}: {v}")
    print(f"Файлы: {out}/gaps.csv, {out}/pieces.csv, {out}/pieces/")
    print(f"Общая сводка по камерам: {sfile.resolve()}")


if __name__ == "__main__":
    main()
