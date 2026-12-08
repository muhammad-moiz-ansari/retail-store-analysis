"""Render a footfall illustration: a recorded clip with a counting line and a live IN/OUT counter.

Uses the real directional counter (backend/events/footfall.py::entrance_crossings, the same settings the event store
ingestion uses) on a run's detections, so the counts on screen are exactly the rows ingestion would write for that line.

This is an ILLUSTRATION of how the counter behaves. The default clips are interior aisle footage and the line is placed
by hand, so the counts are not store footfall and have not been validated on a labelled entrance clip. The video says so.

python scripts/footfall_overlay.py --run-dir data/acceptance/IMG_8890_part2_sq640 \
    --video "dummydataset/Copy of IMG_8890_part2_sq640.MOV" --line 0.6 --out dummyoutputs/footfall/IMG_8890_part2_footfall.mp4
"""
import argparse
import json
import subprocess
import sys
from bisect import bisect_right
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cv2  # noqa: E402

from backend.events.footfall import entrance_crossings  # noqa: E402

ROLE = {"employee": (0, 180, 255), "customer": (255, 180, 0), "unknown": (160, 160, 160)}  # BGR
GREEN, RED, WHITE = (80, 200, 80), (60, 60, 230), (255, 255, 255)
HOLD_S, FLASH_S = 0.75, 1.5  # keep a detection this long between samples; keep a crossing highlighted this long


def crossings(detections, size, line, in_direction):
    """[(time, track_id, 'in'|'out')] from the same foot-point x samples ingestion feeds the counter."""
    xs = {}
    for frame in detections:
        for person in frame["people"]:
            x1, _, x2, _ = person["bbox"]
            xs.setdefault(person["track_id"], []).append((frame["timestamp"], ((x1 + x2) / 2) / size[0]))
    found = [(t, track, direction) for track, samples in xs.items()
             for direction, t in entrance_crossings(samples, line, in_direction)]
    return sorted(found)


def label(frame, text, origin, color, scale=0.6, thickness=2):
    (w, h), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, scale, thickness)
    x, y = origin
    cv2.rectangle(frame, (x - 4, y - h - 6), (x + w + 4, y + 6), (0, 0, 0), -1)
    cv2.putText(frame, text, (x, y), cv2.FONT_HERSHEY_SIMPLEX, scale, color, thickness)


def render(video, detections, line, in_direction, out, note):
    cap = cv2.VideoCapture(str(video))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    width, height = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    events = crossings(detections, (width, height), line, in_direction)
    times = [d["timestamp"] for d in detections]
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    raw = out.with_suffix(".raw.mp4")
    writer = cv2.VideoWriter(str(raw), cv2.VideoWriter_fourcc(*"mp4v"), fps, (width, height))
    lx, index = int(line * width), 0
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        t = index / fps
        index += 1
        # counting line, with the side that counts as "in"
        cv2.line(frame, (lx, 0), (lx, height), WHITE, 2)
        arrow_x = lx + 70 if in_direction == "right" else lx - 70
        cv2.arrowedLine(frame, (lx + (12 if in_direction == "right" else -12), 48), (arrow_x, 48), GREEN, 3, tipLength=0.35)
        label(frame, "IN", (arrow_x + (8 if in_direction == "right" else -34), 54), GREEN, 0.55)
        # people at this moment, held between the sampled detections
        i = bisect_right(times, t) - 1
        people = detections[i]["people"] if i >= 0 and t - times[i] <= HOLD_S else []
        recent = {track: (direction, when) for when, track, direction in events if 0 <= t - when <= FLASH_S}
        for person in people:
            x1, y1, x2, y2 = map(int, person["bbox"])
            color = ROLE.get(person.get("role"), ROLE["unknown"])
            flash = recent.get(person["track_id"])
            cv2.rectangle(frame, (x1, y1), (x2, y2), GREEN if flash and flash[0] == "in" else RED if flash else color, 5 if flash else 2)
            cv2.circle(frame, (int((x1 + x2) / 2), y2), 5, WHITE, -1)  # the foot point the counter uses
            label(frame, f'#{person["track_id"]}' + (f" {flash[0].upper()}" if flash else ""), (x1, max(18, y1 - 6)), color, 0.5)
        n_in = sum(1 for when, _, d in events if d == "in" and when <= t)
        n_out = sum(1 for when, _, d in events if d == "out" and when <= t)
        label(frame, f"IN {n_in}   OUT {n_out}   NET {n_in - n_out:+d}", (10, 30), WHITE, 0.8, 2)
        label(frame, f"t={t:5.1f}s  counter: directional, hysteresis + hold", (10, 58), (200, 200, 200), 0.45, 1)
        cv2.rectangle(frame, (0, height - 30), (width, height), (0, 0, 150), -1)
        cv2.putText(frame, note, (8, height - 10), cv2.FONT_HERSHEY_SIMPLEX, 0.45, WHITE, 1)
        writer.write(frame)
    cap.release()
    writer.release()
    web = encode_h264(raw, out, fps)
    raw.unlink(missing_ok=True)
    return events, web


def encode_h264(source_path, target, fps):
    """Browser/PowerPoint-playable copy (OpenCV writes MPEG-4 Part 2)."""
    import av

    rate = Fraction(fps).limit_denominator(1000)
    with av.open(str(source_path)) as source, av.open(str(target), "w", options={"movflags": "faststart"}) as copy:
        video = source.streams.video[0]
        stream = copy.add_stream("libx264", rate=rate)
        stream.width, stream.height, stream.pix_fmt = video.width // 2 * 2, video.height // 2 * 2, "yuv420p"
        stream.options = {"crf": "22", "preset": "veryfast"}
        stream.codec_context.time_base = 1 / rate
        for number, frame in enumerate(source.decode(video)):
            frame = frame.reformat(width=stream.width, height=stream.height, format="yuv420p")
            frame.pts, frame.time_base = number, 1 / rate
            copy.mux(stream.encode(frame))
        copy.mux(stream.encode())
    return target


def detect(video, folder):
    """Track people in the video (no pose judge) and return the folder holding interaction.detections.json."""
    folder.mkdir(parents=True, exist_ok=True)
    root = Path(__file__).resolve().parents[1]
    command = [sys.executable, "-u", "-m", "backend.interaction.cli", str(video), "--output", str(folder / "detect.mp4"),
               "--judge", "off", "--every", "3", "--track-every", "3"]
    subprocess.run(command, cwd=root, check=True, env={**__import__("os").environ, "PYTHONPATH": str(root)})
    return folder


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--run-dir", type=Path, help="folder holding interaction.detections.json; omit to detect people first")
    parser.add_argument("--video", type=Path, required=True)
    parser.add_argument("--line", type=float, required=True, help="vertical line, 0-1 of the frame width")
    parser.add_argument("--in-direction", choices=("left", "right"), default="right")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--note", default="ILLUSTRATION: aisle footage, line placed by hand. Counts are NOT validated store footfall.")
    args = parser.parse_args()
    if args.run_dir:
        detections_file = args.run_dir / "interaction.detections.json"
    else:
        detections_file = detect(args.video, args.out.parent / "detect") / "detect.detections.json"
    detections = json.loads(detections_file.read_text(encoding="utf-8"))
    events, path = render(args.video, sorted(detections, key=lambda d: d["timestamp"]), args.line, args.in_direction, args.out, args.note)
    for t, track, direction in events:
        print(f"{t:6.1f}s  track #{track}  {direction.upper()}")
    n_in = sum(1 for _, _, d in events if d == "in")
    args.out.with_suffix(".json").write_text(json.dumps({
        "line": args.line, "in_direction": args.in_direction, "in": n_in, "out": len(events) - n_in,
        "crossings": [{"time": round(t, 1), "track_id": track, "direction": d} for t, track, d in events]}), encoding="utf-8")
    print(f"wrote {path}")


if __name__ == "__main__":
    main()
