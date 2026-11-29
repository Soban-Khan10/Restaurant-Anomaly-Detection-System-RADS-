"""Evaluate RADS on the 5 recorded evaluation clips (one-off measurement script, not part of the app).

    .venv/bin/python scripts/eval_clips.py probe              # durations, sizes, first frames
    .venv/bin/python scripts/eval_clips.py run Evaluation_1   # play one clip once through the real worker
    .venv/bin/python scripts/eval_clips.py score              # score every clip that has been run

`run` copies rads_data/rads.db (+ WAL) into a throw-away folder, empties incidents / evidence / alerts /
monitoring_pauses there, runs `python -m worker.main --source1 <clip>` against the copy (5 FPS, real time, API and
SMTP pointed at closed local ports), sends SIGTERM 3 s after the clip has played, reads the incidents back in clip
seconds and deletes the folder. The real rads_data/ is only read. Results go to ~/Desktop/RADS_Eval_Results/.
"""
from __future__ import annotations

import csv
import json
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = ROOT / ".venv" / "bin" / "python"
REAL_DATA = ROOT / "rads_data"
CLIP_DIR = Path.home() / "Desktop" / "Evaluation Clips"
OUT = Path.home() / "Desktop" / "RADS_Eval_Results"
SCRATCH = Path(tempfile.gettempdir())  # overridden with --scratch
CAMERA = 1
FRAME_SIZE = (2688, 1520)
STOP_AFTER_END_S = 3.0
CLOSED_API = "http://127.0.0.1:2526"
SMTP_HOST, SMTP_PORT = "127.0.0.1", "2525"
HAZARDS = ("H-01", "H-04", "H-05", "H-06", "H-08")
MATCH_BEFORE_S, MATCH_AFTER_S = 5.0, 10.0


def ts(s: str) -> float:
    """'m:ss' -> seconds."""
    m, sec = s.split(":")
    return int(m) * 60 + int(sec)


# answer key: (label, start, end); label "normal" or a hazard id
KEY = {
    "Evaluation_1": ("Evaluation_1.MP4", [("normal", "0:00", "0:20"), ("H-08", "0:22", "0:49"),
                                          ("H-01", "0:53", "1:22"), ("H-04", "1:36", "2:20"),
                                          ("H-05", "2:32", "3:00")]),
    "Evaluation_2": ("Evaluation_2.MP4", [("normal", "0:00", "0:20"), ("H-06", "0:25", "0:43"),
                                          ("H-08", "1:04", "1:32"), ("H-05", "1:40", "2:00"),
                                          ("H-01", "2:05", "2:30")]),
    "Evaluation_3": ("Evaluation_3.MP4", [("normal", "0:00", "0:21"), ("H-04", "0:25", "1:00"),
                                          ("H-01", "1:12", "1:40"), ("H-06", "1:54", "2:25"),
                                          ("H-08", "2:19", "3:00")]),
    "Evaluation_4": ("Evaluation_4.mov", None),  # normal for the whole clip
    "Evaluation_5": ("Evalutation_5.MP4", [("normal", "0:00", "0:18"), ("H-08", "0:20", "0:44"),
                                           ("H-05", "0:55", "1:22"), ("H-06", "1:31", "1:58"),
                                           ("H-04", "2:20", "3:17")]),
}


def intervals(clip: str, duration: float) -> list[tuple[str, float, float]]:
    spec = KEY[clip][1]
    if spec is None:
        return [("normal", 0.0, duration)]
    return [(lab, float(ts(a)), float(ts(b))) for lab, a, b in spec]


def scored_length(iv: list[tuple[str, float, float]]) -> float:
    """Length of the union of the intervals."""
    total, cur_a, cur_b = 0.0, None, None
    for _, a, b in sorted(iv, key=lambda x: x[1]):
        if cur_b is None or a > cur_b:
            if cur_b is not None:
                total += cur_b - cur_a
            cur_a, cur_b = a, b
        else:
            cur_b = max(cur_b, b)
    if cur_b is not None:
        total += cur_b - cur_a
    return total


def clip_path(clip: str) -> Path:
    return CLIP_DIR / KEY[clip][0]


def mss(t: float | None) -> str:
    if t is None:
        return "-"
    sign = "-" if t < 0 else ""
    t = abs(t)
    return f"{sign}{int(t // 60)}:{t % 60:04.1f}"


# --------------------------------------------------------------------------- probe


def probe_clip(path: Path) -> dict:
    import cv2
    cap = cv2.VideoCapture(str(path), cv2.CAP_FFMPEG)
    fps = cap.get(cv2.CAP_PROP_FPS)
    n = cap.get(cv2.CAP_PROP_FRAME_COUNT)
    ok, img = cap.read()
    cap.release()
    return {"width": int(img.shape[1]) if ok else None, "height": int(img.shape[0]) if ok else None,
            "fps": fps, "frames": int(n), "duration_s": n / fps if fps else None, "first_frame": img if ok else None}


def cmd_probe() -> int:
    import cv2
    (OUT / "first_frames").mkdir(parents=True, exist_ok=True)
    bad = False
    for clip in KEY:
        p = probe_clip(clip_path(clip))
        if p["first_frame"] is not None:
            cv2.imwrite(str(OUT / "first_frames" / f"{clip}.jpg"), p["first_frame"])
        size_ok = (p["width"], p["height"]) == FRAME_SIZE
        bad |= not size_ok
        print(f"{clip}: {KEY[clip][0]} {p['width']}x{p['height']} {p['fps']:.3f} fps {p['frames']} frames "
              f"{p['duration_s']:.2f} s {'OK' if size_ok else 'FRAME SIZE MISMATCH'}")
    return 1 if bad else 0


# --------------------------------------------------------------------------- run


def port_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


LOG_TIME = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3}) ")


def log_epoch(line: str) -> float | None:
    m = LOG_TIME.match(line)
    return datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S,%f").timestamp() if m else None


def make_copy(work: Path) -> dict:
    """Copy rads.db + its WAL (no -shm: SQLite rebuilds it), empty the incident tables, return a settings snapshot."""
    work.mkdir(parents=True)
    for suffix in ("", "-wal"):
        src = REAL_DATA / f"rads.db{suffix}"
        if src.exists():
            shutil.copyfile(src, work / f"rads.db{suffix}")
    con = sqlite3.connect(work / "rads.db")
    try:
        for t in ("alerts", "evidence", "incidents", "monitoring_pauses"):
            con.execute(f"DELETE FROM {t}")
        con.commit()
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        snap = {
            "cameras": [dict(zip(("camera_id", "name", "enabled", "target_fps", "frame_width", "frame_height"), r))
                        for r in con.execute("SELECT camera_id, name, enabled, target_fps, frame_width, frame_height "
                                             "FROM cameras")],
            "zones": [dict(zip(("zone_id", "camera_id", "name", "type", "active", "polygon"), r))
                      for r in con.execute("SELECT zone_id, camera_id, name, type, active, polygon FROM zones")],
            "rules": [dict(zip(("rule_id", "hazard_id", "camera_id", "enabled", "conf_threshold", "window_s",
                                "min_ratio", "end_gap_s", "cooldown_s", "zones"), r))
                      for r in con.execute(
                          "SELECT r.rule_id, hazard_id, camera_id, enabled, conf_threshold, window_s, min_ratio, "
                          "end_gap_s, cooldown_s, group_concat(zone_id) FROM rules r "
                          "LEFT JOIN rule_zones z USING (rule_id) GROUP BY r.rule_id")],
            "left": {t: con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                     for t in ("alerts", "evidence", "incidents", "monitoring_pauses")},
        }
    finally:
        con.close()
    return snap


def cmd_run(clip: str) -> int:
    path = clip_path(clip)
    p = probe_clip(path)
    if (p["width"], p["height"]) != FRAME_SIZE:
        print(f"{clip}: frame size {p['width']}x{p['height']} != {FRAME_SIZE}: not running")
        return 1
    duration = p["duration_s"]
    for port in (2525, 2526, 8001):
        if port_open(port):
            print(f"port {port} is in use: not running (API/SMTP must be closed, 8001 is the worker's)")
            return 1
    work = SCRATCH / f"eval_{clip}"
    if work.exists():
        shutil.rmtree(work)
    snap = make_copy(work)
    env = {**__import__("os").environ, "RADS_DATA_DIR": str(work), "RADS_DB_PATH": str(work / "rads.db"),
           "RADS_API_URL": CLOSED_API, "SMTP_HOST": SMTP_HOST, "SMTP_PORT": SMTP_PORT}
    log_file = work / "logs" / "worker.log"
    run_log = (work / "run.log").open("w")
    started = time.time()
    proc = subprocess.Popen([str(PY), "-m", "worker.main", f"--source{CAMERA}", str(path)], cwd=ROOT, env=env,
                            stdout=run_log, stderr=subprocess.STDOUT)
    caf = subprocess.Popen(["caffeinate", "-i", "-w", str(proc.pid)])
    t0 = None
    try:
        deadline = time.time() + 90
        while t0 is None and time.time() < deadline and proc.poll() is None:
            if log_file.exists():
                for line in log_file.read_text(errors="replace").splitlines():
                    if f"cam{CAMERA}: connected (#1)" in line:
                        t0 = log_epoch(line)
                        break
            time.sleep(0.05)
        if t0 is None:
            print(f"{clip}: worker never connected to the clip (see {work / 'run.log'})")
            proc.terminate()
            proc.wait(60)
            return 1
        stop_at = t0 + duration + STOP_AFTER_END_S
        print(f"{clip}: playing {duration:.1f} s, SIGTERM at +{stop_at - time.time():.0f} s", flush=True)
        while time.time() < stop_at and proc.poll() is None:
            time.sleep(min(0.2, max(0.0, stop_at - time.time())))
        sigterm_at = time.time()
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
        rc = proc.wait(120)
    finally:
        if proc.poll() is None:
            proc.kill()
        caf.wait(10)
        run_log.close()

    lines = log_file.read_text(errors="replace").splitlines()
    skips = []  # (epoch, seconds) the file reader jumped ahead
    for line in lines:
        m = re.search(r"file reader ([\d.]+) s behind, skipping ahead", line)
        if m:
            skips.append((log_epoch(line), float(m.group(1))))

    def clip_t(epoch: float | None) -> float | None:
        if epoch is None:
            return None
        return epoch - t0 - sum(b for e, b in skips if e is not None and e <= epoch)

    def first(pattern: str) -> str | None:
        return next((ln for ln in lines if pattern in ln), None)

    proc_start = first("crossing check (pure ID swaps)")
    perf_total = first(f"perf-total cam{CAMERA}")
    stats = {}
    if perf_total:
        for k in ("processed", "skipped", "stale", "errors"):
            m = re.search(rf" {k}=(\d+)", perf_total)
            stats[k] = int(m.group(1)) if m else None
        m = re.search(r"lag_ms p50=(\S+) p95=(\S+) max=(\S+)", perf_total)
        if m:
            stats["lag_ms_p50_p95_max"] = m.groups()
    health = {
        "exit_code": rc,
        "processing_starts_at_clip_s": clip_t(log_epoch(proc_start)) if proc_start else None,
        "sigterm_at_clip_s": clip_t(sigterm_at),
        "stopped_cleanly": first("worker stopped") is not None,
        "connected_line": re.sub(r"^.*?connected", "connected", first("connected (#1)") or ""),
        "frame_size_warning": first("the DB says") is not None,
        "skip_aheads": skips,
        "loops": sum("clip looped" in ln for ln in lines),
        "perf_total": stats,
        "warnings": sorted({re.sub(r"^\S+ \S+ ", "", ln)[:160] for ln in lines
                            if " WARNING " in ln and "message" not in ln and "heartbeat" not in ln
                            and "127.0.0.1:2526" not in ln})[:20],
        "wall_started": datetime.fromtimestamp(started).isoformat(timespec="seconds"),
    }

    con = sqlite3.connect(work / "rads.db")
    rows = con.execute("SELECT i.incident_id, i.hazard_id, i.camera_id, i.track_id, i.start_time, i.end_time, "
                       "i.conf_avg, i.conf_max, i.model_version, e.file_path FROM incidents i "
                       "LEFT JOIN evidence e USING (incident_id) ORDER BY i.start_time, i.incident_id").fetchall()
    con.close()
    (OUT / "evidence" / "all").mkdir(parents=True, exist_ok=True)
    incidents, dropped = [], []
    for iid, hz, cam, track, st, en, cavg, cmax, model, fpath in rows:
        s = clip_t(datetime.fromisoformat(st).timestamp())
        e = clip_t(datetime.fromisoformat(en).timestamp()) if en else None
        inc = {"incident_id": iid, "hazard": hz, "camera": cam, "track_id": track, "start_s": round(s, 2),
               "end_s": None if e is None else round(e, 2), "conf_avg": cavg, "conf_max": cmax, "model": model,
               "evidence": None}
        if s > duration:  # file mode loops: started on the second pass
            dropped.append(inc)
            continue
        if fpath and (work / "evidence" / fpath).exists():
            name = f"{clip}_{hz}_{s:.0f}s_id{iid}.jpg"
            shutil.copyfile(work / "evidence" / fpath, OUT / "evidence" / "all" / name)
            inc["evidence"] = name
        incidents.append(inc)

    raw = {"clip": clip, "file": KEY[clip][0], "camera": CAMERA, "duration_s": duration, "fps": p["fps"],
           "width": p["width"], "height": p["height"], "settings": snap, "health": health,
           "incidents": incidents, "dropped_after_end": dropped}
    (OUT / "raw").mkdir(parents=True, exist_ok=True)
    (OUT / "raw" / f"{clip}.json").write_text(json.dumps(raw, indent=1))
    shutil.rmtree(work)
    print(f"{clip}: exit {rc}, clean stop {health['stopped_cleanly']}, processing from "
          f"{health['processing_starts_at_clip_s']:.1f} s, {len(incidents)} incident(s) "
          f"({len(dropped)} after the clip end dropped), perf {stats}, skip-aheads {len(skips)}")
    for inc in incidents:
        print(f"  {inc['hazard']} {mss(inc['start_s'])}-{mss(inc['end_s'])} avg {inc['conf_avg']} "
              f"max {inc['conf_max']}")
    return 0 if rc == 0 else 1


# --------------------------------------------------------------------------- score


def score_clip(raw: dict) -> tuple[list[dict], list[dict]]:
    """Returns (events with outcome, incidents with outcome)."""
    iv = intervals(raw["clip"], raw["duration_s"])
    events = [{"clip": raw["clip"], "hazard": lab, "start": a, "end": b, "match": None}
              for lab, a, b in iv if lab != "normal"]
    incs = [dict(i, clip=raw["clip"], outcome=None, event=None) for i in raw["incidents"]]
    for hz in HAZARDS:
        mine = sorted((i for i in incs if i["hazard"] == hz), key=lambda i: (i["start_s"], i["incident_id"]))
        for ev in sorted((e for e in events if e["hazard"] == hz), key=lambda e: e["start"]):
            for i in mine:
                if i["outcome"] is None and ev["start"] - MATCH_BEFORE_S <= i["start_s"] <= ev["end"] + MATCH_AFTER_S:
                    i["outcome"], i["event"], ev["match"] = "TP", ev, i
                    break
        for i in mine:
            if i["outcome"] is not None:
                continue
            if any(a <= i["start_s"] <= b for _, a, b in iv):
                dup = any(e["hazard"] == hz and e["match"] is not None and e["start"] <= i["start_s"] <= e["end"]
                          for e in events)
                i["outcome"] = "duplicate" if dup else "FP"
            else:
                i["outcome"] = "ignored"
    return events, incs


def cmd_score() -> int:
    raws = []
    for clip in KEY:
        f = OUT / "raw" / f"{clip}.json"
        if f.exists():
            raws.append(json.loads(f.read_text()))
    if len(raws) != len(KEY):
        print(f"warning: only {[r['clip'] for r in raws]} have been run")
    all_events, all_incs, per_clip = [], [], {}
    for raw in raws:
        ev, inc = score_clip(raw)
        all_events += ev
        all_incs += inc
        per_clip[raw["clip"]] = (raw, ev, inc, scored_length(intervals(raw["clip"], raw["duration_s"])))
    total_scored = sum(v[3] for v in per_clip.values())

    def row(name, evs, incs):
        tp = sum(1 for e in evs if e["match"] is not None)
        fn = len(evs) - tp
        fp = sum(1 for i in incs if i["outcome"] in ("FP", "duplicate"))
        dup = sum(1 for i in incs if i["outcome"] == "duplicate")
        prec = tp / (tp + fp) if tp + fp else None
        rec = tp / (tp + fn) if tp + fn else None
        f1 = 2 * prec * rec / (prec + rec) if prec and rec else (0.0 if prec is not None and rec is not None else None)
        delays = [e["match"]["start_s"] - e["start"] for e in evs if e["match"] is not None]
        return [name, len(evs), tp, fn, f"{fp}" + (f" ({dup} dup)" if dup else ""),
                "n/a" if prec is None else f"{prec:.2f}", "n/a" if rec is None else f"{rec:.2f}",
                "n/a" if f1 is None else f"{f1:.2f}",
                "-" if not delays else f"{sum(delays) / len(delays):.1f}", "-" if not delays else f"{max(delays):.1f}"]

    header = ["Hazard", "Events", "TP", "FN", "FP", "Precision", "Recall", "F1", "Mean delay s", "Max delay s"]
    rows = [row(hz, [e for e in all_events if e["hazard"] == hz], [i for i in all_incs if i["hazard"] == hz])
            for hz in HAZARDS]
    rows.append(row("Overall", all_events, all_incs))
    table = "\n".join(["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
                      + ["| " + " | ".join(str(c) for c in r) + " |" for r in rows])
    n_fp = sum(1 for i in all_incs if i["outcome"] in ("FP", "duplicate"))
    fph = n_fp / (total_scored / 3600) if total_scored else float("nan")
    e4 = per_clip.get("Evaluation_4")
    e4_fp = sum(1 for i in e4[2] if i["outcome"] in ("FP", "duplicate")) if e4 else None
    e4_fph = e4_fp / (e4[3] / 3600) if e4 else None
    fa = (f"False alerts per hour (all scored time, {total_scored:.1f} s = {total_scored / 3600:.4f} h): "
          f"{n_fp} FP -> {fph:.1f} FP/h\n"
          + (f"False alerts per hour (Evaluation_4 alone, {e4[3]:.1f} s): {e4_fp} FP -> {e4_fph:.1f} FP/h"
             if e4 else "Evaluation_4 not run"))

    # evidence of FPs and FN-adjacent incidents
    ev_dir = OUT / "evidence"
    for old in ev_dir.glob("*.jpg"):
        old.unlink()
    fns = [e for e in all_events if e["match"] is None]
    wanted = {}
    for i in all_incs:
        if i["outcome"] in ("FP", "duplicate"):
            wanted[(i["clip"], i["incident_id"])] = i
    for e in fns:
        for i in all_incs:
            if i["clip"] == e["clip"] and e["start"] - MATCH_BEFORE_S <= i["start_s"] <= e["end"] + MATCH_AFTER_S:
                i["fn_adjacent"] = True
                wanted[(i["clip"], i["incident_id"])] = i
    for i in wanted.values():
        if i.get("evidence"):
            base = f"{i['clip']}_{i['hazard']}_{i['start_s']:.0f}s"
            name, k = f"{base}.jpg", 2
            while (ev_dir / name).exists():
                name, k = f"{base}_{k}.jpg", k + 1
            shutil.copyfile(ev_dir / "all" / i["evidence"], ev_dir / name)
            i["evidence_out"] = name

    with (OUT / "incidents.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["clip", "camera", "hazard", "start_s", "end_s", "conf_avg", "conf_max", "outcome", "track_id",
                    "incident_id", "evidence"])
        for i in sorted(all_incs, key=lambda i: (i["clip"], i["start_s"])):
            w.writerow([i["clip"], i["camera"], i["hazard"], f"{i['start_s']:.1f}",
                        "" if i["end_s"] is None else f"{i['end_s']:.1f}", i["conf_avg"], i["conf_max"],
                        i["outcome"], "" if i["track_id"] is None else i["track_id"], i["incident_id"],
                        i.get("evidence_out") or i.get("evidence") or ""])

    commit = subprocess.run(["git", "log", "-1", "--oneline"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    model = raws[0]["incidents"][0]["model"] if raws and raws[0]["incidents"] else "v2_960_best.pt"
    md = [f"# RADS evaluation on 5 recorded clips", "",
          f"- Date: {datetime.now().isoformat(timespec='minutes')}",
          f"- Commit: `{commit}` (+ this uncommitted `scripts/eval_clips.py`)",
          f"- Model: `{model}` (`models/v2_960_best.pt`, imgsz from .env)",
          f"- Worker: `python -m worker.main --source1 <clip>`, 5 FPS (`--interval 0.2`), real time, only camera 1; "
          f"each clip played once against a throw-away copy of `rads.db` (incidents, evidence, alerts, "
          f"monitoring_pauses emptied); SIGTERM {STOP_AFTER_END_S:g} s after the clip end. File mode loops; "
          f"incidents starting after the clip end are dropped.",
          f"- Incident times are DB `start_time`/`end_time` (whole seconds, truncated) minus the reader's first frame "
          f"time, so they can be up to 1 s early. `start` = first violating frame of the rule window.",
          f"- Matching: same hazard, incident start in [event start − {MATCH_BEFORE_S:g} s, event end + "
          f"{MATCH_AFTER_S:g} s], earliest incident per event.", "",
          "## Clips", "",
          "| Clip | File | Camera | Duration s | Size / fps | Scored s | Processing from s | Frames processed / missed | Incidents | Dropped after end |",
          "|---|---|---|---|---|---|---|---|---|---|"]
    for clip, (raw, ev, inc, sc) in per_clip.items():
        h = raw["health"]
        pt = h["perf_total"]
        missed = sum(pt.get(k) or 0 for k in ("skipped", "stale", "errors"))
        md.append(f"| {clip} | {raw['file']} | {raw['camera']} | {raw['duration_s']:.2f} | {raw['width']}x"
                  f"{raw['height']} @ {raw['fps']:.2f} | {sc:.1f} | {h['processing_starts_at_clip_s']:.1f} | "
                  f"{pt.get('processed')} / {missed} | {len(inc)} | {len(raw['dropped_after_end'])} |")
    md.append(f"| **Total** | | | {sum(v[0]['duration_s'] for v in per_clip.values()):.2f} | | "
              f"**{total_scored:.1f}** | | | {len(all_incs)} | |")
    md += ["", "Run health: " + "; ".join(
        f"{c}: exit {v[0]['health']['exit_code']}, clean stop {v[0]['health']['stopped_cleanly']}, "
        f"skip-aheads {len(v[0]['health']['skip_aheads'])}, frame-size warning {v[0]['health']['frame_size_warning']}"
        for c, v in per_clip.items()), ""]
    md += ["## Results per hazard", "", table, "",
           "FP includes duplicates. Delay = incident start − event start (TPs only; negative = before the logged "
           "start).", "", "## False alerts per hour", "", "- " + fa.replace("\n", "\n- "), ""]
    if e4:
        md.append(f"Evaluation_4 is only {e4[3]:.1f} s long, so its FP/h rests on a very small sample.\n")
    md += ["## False negatives", ""]
    md += [f"- {e['clip']} {e['hazard']} {mss(e['start'])}–{mss(e['end'])}" for e in fns] or ["- none"]
    md += ["", "## False positives", ""]
    fps_ = [i for i in all_incs if i["outcome"] in ("FP", "duplicate")]
    md += [f"- {i['clip']} {i['hazard']} start {mss(i['start_s'])}" + (" (duplicate)" if i["outcome"] == "duplicate"
                                                                          else "") for i in fps_] or ["- none"]
    ign = [i for i in all_incs if i["outcome"] == "ignored"]
    if ign:
        md += ["", "Ignored (started in unscored time): " + ", ".join(
            f"{i['clip']} {i['hazard']} {mss(i['start_s'])}" for i in ign)]
    md += ["", "Evidence JPEGs of FPs and of every incident starting inside a missed event's matching window are in "
           "`evidence/`; all evidence JPEGs are in `evidence/all/`.", "", "## Timeline per clip", ""]
    for clip, (raw, ev, inc, sc) in per_clip.items():
        md.append(f"**{clip}**")
        md.append("")
        items = [(e["start"], f"- key {e['hazard']} {mss(e['start'])}–{mss(e['end'])}: "
                              + ("**TP**" if e["match"] else "**FN**")
                              + (f" (delay {e['match']['start_s'] - e['start']:+.1f} s)" if e["match"] else ""))
                 for e in ev]
        items += [(i["start_s"] + 0.001, f"  - incident {i['hazard']} {mss(i['start_s'])}–{mss(i['end_s'])} "
                                         f"conf {i['conf_avg']:.2f}/{i['conf_max']:.2f} → {i['outcome']}")
                  for i in inc]
        md += [t for _, t in sorted(items, key=lambda x: x[0])] or ["- no incidents"]
        md.append("")
    snap = raws[0]["settings"] if raws else None
    if snap:
        md += ["## Settings used (from the DB copy)", ""]
        md += [f"- zone {z['zone_id']} cam{z['camera_id']} {z['name']} ({z['type']}, active {z['active']}): "
               f"{z['polygon']}" for z in snap["zones"] if z["camera_id"] == CAMERA]
        md += [f"- rule {r['rule_id']} {r['hazard_id']} cam{r['camera_id']} enabled {r['enabled']} zones {r['zones']} "
               f"conf≥{r['conf_threshold']} window {r['window_s']:g} s ratio≥{r['min_ratio']} end_gap "
               f"{r['end_gap_s']:g} s cooldown {r['cooldown_s']:g} s" for r in snap["rules"] if r["camera_id"] == CAMERA]
    (OUT / "results.md").write_text("\n".join(md) + "\n")
    print(table)
    print()
    print(fa)
    return 0


def main(argv: list[str]) -> int:
    global SCRATCH
    if "--scratch" in argv:
        k = argv.index("--scratch")
        SCRATCH = Path(argv[k + 1])
        del argv[k:k + 2]
    if not argv:
        print(__doc__)
        return 2
    if argv[0] == "probe":
        return cmd_probe()
    if argv[0] == "run" and len(argv) == 2 and argv[1] in KEY:
        return cmd_run(argv[1])
    if argv[0] == "score":
        return cmd_score()
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
