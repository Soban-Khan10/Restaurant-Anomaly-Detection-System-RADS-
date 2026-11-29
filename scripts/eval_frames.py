"""Frame-level evaluation of RADS on the 5 evaluation clips (one-off measurement script, not part of the app).

    .venv/bin/python scripts/eval_frames.py --scratch <dir> run      # detect every 0.2 s of every clip
    .venv/bin/python scripts/eval_frames.py --scratch <dir> report   # tables + diagnostics from the saved frames

Each sampled frame goes through the worker's own Detector and CameraPipeline (Camera 1's zones from a copy of the
database: ignore zones, ByteTrack, link_parts). Per hazard a frame is "detected" when (rule conf_threshold from the DB):
  H-01/H-06/H-08: a linked worker in the rule's zone has head_uncovered / no_apron / mask_off >= threshold
  H-04: a phone in the rule's zone >= threshold;  H-05: a bin_open in the rule's zone >= threshold.
Ground truth and ignored time come from scripts/eval_clips.py (KEY, intervals). Real rads_data/ is only read
(rads.db + WAL are copied to the scratch folder first).
"""
from __future__ import annotations

import json
import os
import shutil
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import eval_clips as EC  # noqa: E402  (answer key, intervals, clip paths)

OUT = EC.OUT
FRAMES_JSON = OUT / "raw" / "frame_level_frames.json"
EXAMPLES = OUT / "frame_level_examples"
SAMPLE_S = 0.2
CAMERA = 1
WORKER_HZ = {"H-01": "head", "H-06": "apron", "H-08": "mask"}
BAD = {"head": "uncovered", "apron": "no", "mask": "off"}


def load_ws(scratch: Path):
    """Worker settings from a copy of rads.db (+WAL)."""
    work = scratch / "eval_frames_db"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    for suffix in ("", "-wal"):
        src = EC.REAL_DATA / f"rads.db{suffix}"
        if src.exists():
            shutil.copyfile(src, work / f"rads.db{suffix}")
    os.environ["RADS_DATA_DIR"] = str(work)
    os.environ["RADS_DB_PATH"] = str(work / "rads.db")
    from sqlalchemy import create_engine
    from worker.settings import load_settings
    eng = create_engine(f"sqlite:///{work / 'rads.db'}")
    ws = load_settings(eng)
    eng.dispose()
    return ws, work


def rules_by_hazard(ws) -> dict:
    return {r.hazard_id: r for r in ws.rules_for(CAMERA)}


def frame_record(t: float, result, rules) -> dict:
    """Everything the report needs from one processed frame (small, JSON-able)."""
    workers = []
    for w in result.workers:
        workers.append({"id": w.track_id, "zones": list(w.zone_ids),
                        **{k: getattr(w, k) for k in ("head", "mask", "apron")},
                        "confs": {k: round(v, 4) for k, v in w.confs.items()}})
    objs = [{"cls": d["cls_name"], "conf": round(d["conf"], 4), "zones": list(z)} for d, z in result.objects]
    raw_parts = {}
    for d in result.dets:
        if d["cls_name"] in ("mask_off", "mask_on", "phone"):
            raw_parts[d["cls_name"]] = max(raw_parts.get(d["cls_name"], 0.0), round(d["conf"], 4))
    rec = {"t": round(t, 3), "workers": workers, "objects": objs, "raw_max": raw_parts, "det": {}}
    for hz, r in rules.items():
        if hz in WORKER_HZ:
            kind = WORKER_HZ[hz]
            rec["det"][hz] = any(set(r.zone_ids) & set(w["zones"]) and w[kind] == BAD[kind]
                                 and w["confs"].get(kind, 0) >= r.conf_threshold for w in workers)
        else:
            cls = "phone" if hz == "H-04" else "bin_open"
            rec["det"][hz] = any(o["cls"] == cls and set(r.zone_ids) & set(o["zones"])
                                 and o["conf"] >= r.conf_threshold for o in objs)
    return rec


def example_targets(clip: str, duration: float) -> list[float]:
    out = []
    for lab, a, b in EC.intervals(clip, duration):
        if lab == "H-08":
            out += [a + (b - a) * k / 4 for k in (1, 2, 3)]
    return out


def cmd_run(scratch: Path) -> int:
    import cv2
    from worker.detector import Detector
    from worker.draw import annotate
    from worker.main import CameraPipeline, zone_object_classes
    from worker.settings import load_settings  # noqa: F401  (import check)

    ws, work = load_ws(scratch)
    rules = rules_by_hazard(ws)
    det = Detector(ROOT / "models" / "v2_960_best.pt", imgsz=960, device="mps")
    det.warmup()
    EXAMPLES.mkdir(parents=True, exist_ok=True)
    data = {"settings": {hz: {"conf_threshold": r.conf_threshold, "window_s": r.window_s, "min_ratio": r.min_ratio,
                              "zone_ids": list(r.zone_ids)} for hz, r in rules.items()},
            "zones": [{"zone_id": z.zone_id, "name": z.name, "type": str(z.type)} for z in ws.zones_for(CAMERA)],
            "model": det.model_version, "device": det.device, "clips": {}}
    for clip in EC.KEY:
        path = EC.clip_path(clip)
        cap = cv2.VideoCapture(str(path), cv2.CAP_FFMPEG)
        fps = cap.get(cv2.CAP_PROP_FPS)
        n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        duration = n / fps
        pipe = CameraPipeline(CAMERA, ws.zones_for(CAMERA), 1.0 / SAMPLE_S, zone_object_classes(ws))
        targets = example_targets(clip, duration)
        frames, i, next_t, t_start = [], 0, 0.0, time.time()
        while True:
            ok = cap.grab()
            if not ok:
                break
            t = i / fps
            i += 1
            if t + 1e-6 < next_t:
                continue
            next_t += SAMPLE_S
            ok, img = cap.retrieve()
            if not ok:
                break
            dets = det.detect(img)
            result, _ = pipe.process(dets, img.shape[:2], t)
            rec = frame_record(t, result, rules)
            frames.append(rec)
            hit = [x for x in targets if t >= x]
            if hit:
                for x in hit:
                    targets.remove(x)
                lab = next(f"{a:.0f}-{b:.0f}" for l_, a, b in EC.intervals(clip, duration)
                           if l_ == "H-08" and a <= t <= b)
                ann = annotate(img, result, pipe.zones.zones, 1344,
                               [f"{clip} t={EC.mss(t)}  key: H-08 mask off {lab} s",
                                "mask states: " + (", ".join(f"id{w['id']} {w['mask']} "
                                                             f"{w['confs'].get('mask', 0):.2f}"
                                                             for w in rec["workers"]) or "no tracked worker")])
                cv2.imwrite(str(EXAMPLES / f"{clip}_H-08_{t:.0f}s.jpg"), ann)
        cap.release()
        data["clips"][clip] = {"duration_s": duration, "fps": fps, "frames": frames}
        print(f"{clip}: {len(frames)} frames in {time.time() - t_start:.0f} s", flush=True)
    FRAMES_JSON.parent.mkdir(parents=True, exist_ok=True)
    FRAMES_JSON.write_text(json.dumps(data))
    shutil.rmtree(work)
    return 0


# --------------------------------------------------------------------------- report


def label_at(iv, t: float) -> tuple[bool, set[str]]:
    """(in scored time, hazards positive at t)."""
    scored = any(a <= t <= b for _, a, b in iv)
    return scored, {lab for lab, a, b in iv if lab != "normal" and a <= t <= b}


def prf(tp, fp, fn):
    p = tp / (tp + fp) if tp + fp else None
    r = tp / (tp + fn) if tp + fn else None
    f = 2 * p * r / (p + r) if p and r else (0.0 if p is not None and r is not None else None)
    return ["n/a" if x is None else f"{x:.2f}" for x in (p, r, f)]


def conf_stats(confs: list[float]) -> str:
    if not confs:
        return "no detections"
    return (f"n={len(confs)}, mean {statistics.mean(confs):.2f}, median {statistics.median(confs):.2f}, "
            f">=0.45: {sum(c >= 0.45 for c in confs)}, >=0.35: {sum(c >= 0.35 for c in confs)}, "
            f">=0.25: {sum(c >= 0.25 for c in confs)}")


def best_share(frames: list[dict], window_s: float, is_viol, is_seen, min_seen: int) -> tuple[float, float]:
    """Best share of violation frames over any window_s window inside `frames`: (of all frames, rule-style
    violations / seen frames where seen >= min_seen; 0 if never enough seen)."""
    n = max(1, round(window_s / SAMPLE_S))
    best_all = best_rule = 0.0
    for k in range(max(1, len(frames) - n + 1)):
        w = frames[k:k + n]
        v = sum(1 for f in w if is_viol(f))
        s = sum(1 for f in w if is_seen(f))
        best_all = max(best_all, v / len(w))
        if s >= min_seen:
            best_rule = max(best_rule, v / s)
    return best_all, best_rule


def cmd_report() -> int:
    import math
    data = json.loads(FRAMES_JSON.read_text())
    st = data["settings"]
    rows, counts = [], {hz: dict(scored=0, pos=0, tp=0, fp=0, fn=0, tn=0) for hz in EC.HAZARDS}
    for clip, c in data["clips"].items():
        iv = EC.intervals(clip, c["duration_s"])
        for f in c["frames"]:
            scored, pos = label_at(iv, f["t"])
            if not scored:
                continue
            for hz in EC.HAZARDS:
                k = counts[hz]
                k["scored"] += 1
                p, d = hz in pos, f["det"][hz]
                k["pos"] += p
                k["tp" if p and d else "fn" if p else "fp" if d else "tn"] += 1
    tot = {k: sum(counts[h][k] for h in EC.HAZARDS) for k in counts["H-01"]}
    header = ["Hazard", "Frames scored", "Positive", "TP", "FP", "FN", "TN", "Precision", "Recall", "F1"]
    for name, k in list(counts.items()) + [("Overall", tot)]:
        rows.append([name, k["scored"], k["pos"], k["tp"], k["fp"], k["fn"], k["tn"], *prf(k["tp"], k["fp"], k["fn"])])
    table = "\n".join(["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
                      + ["| " + " | ".join(str(x) for x in r) + " |" for r in rows])

    def in_prep(w, hz):
        return set(st[hz]["zone_ids"]) & set(w["zones"])

    # ---- mask diagnostic
    thr8, ms8 = st["H-08"]["conf_threshold"], math.ceil(round(st["H-08"]["window_s"] / SAMPLE_S / 2, 6))
    mask_lines, mask_tot = [], dict(off=0, on=0, neither=0, noworker=0, frames=0, rawoff=0)
    mask_confs, raw_off_confs = [], []
    for clip, c in data["clips"].items():
        for lab, a, b in EC.intervals(clip, c["duration_s"]):
            if lab != "H-08":
                continue
            fr = [f for f in c["frames"] if a <= f["t"] <= b]
            cnt = dict(off=0, on=0, neither=0, noworker=0, rawoff=0)
            confs = []
            for f in fr:
                ws_ = [w for w in f["workers"] if in_prep(w, "H-08")]
                states = [w["mask"] for w in ws_]
                if not ws_:
                    cnt["noworker"] += 1
                if "off" in states:
                    cnt["off"] += 1
                    confs.append(max(w["confs"]["mask"] for w in ws_ if w["mask"] == "off"))
                elif "on" in states:
                    cnt["on"] += 1
                else:
                    cnt["neither"] += 1
                if "mask_off" in f["raw_max"]:
                    cnt["rawoff"] += 1
                    raw_off_confs.append(f["raw_max"]["mask_off"])
            is_viol = lambda f: any(in_prep(w, "H-08") and w["mask"] == "off" and w["confs"].get("mask", 0) >= thr8
                                    for w in f["workers"])
            is_seen = lambda f: any(in_prep(w, "H-08") and w["mask"] in ("on", "off")
                                    and w["confs"].get("mask", 0) >= thr8 for w in f["workers"])
            b_all, b_rule = best_share(fr, 5.0, is_viol, is_seen, ms8)
            mask_confs += confs
            for k in cnt:
                mask_tot[k] += cnt[k]
            mask_tot["frames"] += len(fr)
            mask_lines.append(
                f"| {clip} | {EC.mss(a)}–{EC.mss(b)} | {len(fr)} | {cnt['off']} | {cnt['on']} | {cnt['neither']} "
                f"({cnt['noworker']} no worker) | {cnt['rawoff']} | "
                f"{(statistics.mean(confs) if confs else float('nan')):.2f} | {b_all:.2f} | {b_rule:.2f} |")
    mask_summary = (
        f"H-08 mask diagnostic ({mask_tot['frames']} frames in 4 mask-off intervals, threshold {thr8}, "
        f"rule min_ratio {st['H-08']['min_ratio']} over {st['H-08']['window_s']:g} s, min seen {ms8}):\n"
        f"  linked face state: mask_off {mask_tot['off']}, mask_on {mask_tot['on']}, neither {mask_tot['neither']} "
        f"(of which no tracked worker in prep {mask_tot['noworker']})\n"
        f"  linked mask_off confidence: {conf_stats(mask_confs)}\n"
        f"  any mask_off box in frame (before linking, per-frame max): {conf_stats(raw_off_confs)}\n"
        "  best 5-s share per interval (mask_off>=thr / all frames | rule-style off/(on+off) >=thr): "
        + "; ".join(l.split("|")[1].strip() + " " + l.split("|")[2].strip() + ": "
                    + l.split("|")[9].strip() + " | " + l.split("|")[10].strip() for l in mask_lines))

    # ---- phone diagnostic
    thr4, win4 = st["H-04"]["conf_threshold"], st["H-04"]["window_s"]
    ph_lines, ph_tot = [], dict(prep=0, below=0, none=0, frames=0)
    ph_confs = []
    for clip, c in data["clips"].items():
        for lab, a, b in EC.intervals(clip, c["duration_s"]):
            if lab != "H-04":
                continue
            fr = [f for f in c["frames"] if a <= f["t"] <= b]
            cnt = dict(prep=0, below=0, none=0)
            confs = []
            for f in fr:
                ph = [o["conf"] for o in f["objects"] if o["cls"] == "phone" and set(st["H-04"]["zone_ids"]) & set(o["zones"])]
                if ph:
                    confs.append(max(ph))
                    cnt["prep" if max(ph) >= thr4 else "below"] += 1
                else:
                    cnt["none"] += 1
            is_viol = lambda f: any(o["cls"] == "phone" and set(st["H-04"]["zone_ids"]) & set(o["zones"])
                                    and o["conf"] >= thr4 for o in f["objects"])
            b5, _ = best_share(fr, 5.0, is_viol, lambda f: True, 0)
            bw, _ = best_share(fr, win4, is_viol, lambda f: True, 0)
            ph_confs += confs
            for k in cnt:
                ph_tot[k] += cnt[k]
            ph_tot["frames"] += len(fr)
            ph_lines.append(f"| {clip} | {EC.mss(a)}–{EC.mss(b)} | {len(fr)} | {cnt['prep']} | {cnt['below']} | "
                            f"{cnt['none']} | {(statistics.mean(confs) if confs else float('nan')):.2f} | {b5:.2f} | "
                            f"{bw:.2f} |")
    phone_summary = (
        f"H-04 phone diagnostic ({ph_tot['frames']} frames in 3 phone intervals, threshold {thr4}, rule min_ratio "
        f"{st['H-04']['min_ratio']} over {win4:g} s):\n"
        f"  phone in prep zone: >=thr {ph_tot['prep']}, below thr {ph_tot['below']}, no phone {ph_tot['none']}\n"
        f"  phone confidence (per-frame max): {conf_stats(ph_confs)}\n"
        "  best share of phone>=thr frames per interval (5 s | rule window): "
        + "; ".join(l.split("|")[1].strip() + " " + l.split("|")[2].strip() + ": " + l.split("|")[8].strip()
                    + " | " + l.split("|")[9].strip() for l in ph_lines))

    md = ["# RADS frame-level evaluation (5 clips, Camera 1)", "",
          f"- Frames sampled every {SAMPLE_S:g} s (5 FPS) from the clip timeline; model `{data['model']}`, imgsz 960, "
          f"device {data['device']}; worker `Detector` + `CameraPipeline.process` (Camera 1 zones from the DB, "
          f"ignore zones, ByteTrack at 5 FPS, `link_parts`), one fresh pipeline per clip.",
          "- Thresholds and zones from the DB rules: " + ", ".join(
              f"{hz} conf>={v['conf_threshold']} zones {v['zone_ids']}" for hz, v in st.items()),
          "- Per frame: H-01/06/08 = a linked worker in the rule zone with the violation part >= threshold; H-04 = "
          "phone in the rule zone >= threshold; H-05 = bin_open in the waste zone >= threshold. This is a per-frame "
          "view only: the rule engine additionally needs a window ratio, so incident results differ.",
          "- Ground truth / ignored time: the answer key in `scripts/eval_clips.py`. Frames in ignored time are skipped.",
          "", "## Per hazard (frames)", "", table, "",
          "## Mask diagnostic (H-08)", "",
          "Face state of the worker(s) in the prep zone: the linked mask part (the most confident mask box in the top "
          "third of the person box, any confidence >= 0.25). `mask_off` if any worker has mask_off linked.", "",
          "| Clip | Interval | Frames | mask_off | mask_on | neither | frames with any mask_off box | mean linked "
          "mask_off conf | best 5-s share (all frames) | best 5-s share (rule: off / seen) |",
          "|---|---|---|---|---|---|---|---|---|---|", *mask_lines, "",
          "```", mask_summary, "```", "",
          f"Rule needs ratio >= {st['H-08']['min_ratio']} of seen frames (mask_on/off >= {thr8}) with >= {ms8} seen in "
          f"{st['H-08']['window_s']:g} s. Example frames (3 per interval, detections drawn): `frame_level_examples/`.",
          "", "## Phone diagnostic (H-04)", "",
          "| Clip | Interval | Frames | phone >= thr | phone below thr | no phone | mean conf | best 5-s share | "
          f"best {win4:g}-s share |", "|---|---|---|---|---|---|---|---|---|", *ph_lines, "",
          "```", phone_summary, "```", ""]
    (OUT / "frame_level.md").write_text("\n".join(md) + "\n")
    print(table)
    print()
    print(mask_summary)
    print()
    print(phone_summary)
    return 0


def main(argv: list[str]) -> int:
    scratch = Path("/tmp")
    if "--scratch" in argv:
        k = argv.index("--scratch")
        scratch = Path(argv[k + 1])
        del argv[k:k + 2]
    if argv == ["run"]:
        return cmd_run(scratch)
    if argv == ["report"]:
        return cmd_report()
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
