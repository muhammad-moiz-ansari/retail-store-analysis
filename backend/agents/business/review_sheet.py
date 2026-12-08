"""A10 label capture: blind review clips and one CSV per reviewer, scored with clip_review's precision and kappa.

`build` takes the confirmed/unverified interactions the CV pipeline wrote for real clips
(data/acceptance/<run_id>/interaction.*), cuts a 10-20 s clip for each with track boxes, shuffles
them under opaque codes (R001, R002, ...) and writes into data/acceptance/review/:

    clips/R001.mp4 ...        the clips; nothing on screen or in a file name says what the CV decided
    labels_<reviewer>.csv     one per reviewer: item, clip, decision, note   <- THE HUMAN LABELS GO HERE
    key.json                  code -> run, event, CV verdict. Reviewers must not open this.

Reviewers fill only the `decision` column with confirmed, rejected or unsure (a real interaction
between the highlighted employee and customer / not one / cannot tell) and may add a note.

`score` reads the CSVs and writes review_report.json (precision per CV verdict, Cohen's kappa) and
disagreements.csv. Fill its `resolution` and `reason` columns, rerun `score`, and the report is final.
Nothing is ever filled in by this module: an empty decision is pending, never a label.

    python -m backend.agents.business.review_sheet build --reviewers saqib ruhab
    python -m backend.agents.business.review_sheet score --reviewers saqib ruhab
"""
import argparse
import csv
import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .clip_render import load_detections, render_review_clip
from .clip_review import (ClipCandidate, ClipSegment, ReviewLedger, ReviewVerdict, agreement, clip_bounds,
                          summarise)
from ..contracts import TimeWindow

ROOT = Path(__file__).resolve().parents[3]
ACCEPT = ROOT / 'data' / 'acceptance'
EPOCH = datetime(2026, 1, 1, tzinfo=timezone.utc)  # recordings carry no wall clock; offsets are all that matter here
MIN_ITEMS = 30
DECISIONS = ('confirmed', 'rejected', 'unsure')
ALIASES = {'a1_real_run1': 'IMG_8880_part1_sq640'}  # the first clip was processed under a different run id


def find_video(run_id, videos):
    stem = ALIASES.get(run_id, run_id)
    for path in sorted(Path(videos).iterdir()):
        if path.stem.removeprefix('Copy of ') == stem and path.suffix.lower() in ('.mov', '.mp4'):
            return path
    raise FileNotFoundError(f'No recording in {videos} for {run_id}')


def collect(accept=ACCEPT, videos=ROOT / 'dummydataset'):
    """Every confirmed or unverified interaction of every processed clip, as (candidate, run_dir, video, duration)."""
    found = []
    for run_dir in sorted(p for p in Path(accept).iterdir() if (p / 'interaction.interactions.json').is_file()):
        people = json.loads((run_dir / 'interaction.people.json').read_text(encoding='utf-8'))
        detections = json.loads((run_dir / 'interaction.detections.json').read_text(encoding='utf-8'))
        duration = max((d['timestamp'] for d in detections), default=0) + 1
        video = find_video(run_dir.name, videos)
        for n, row in enumerate(json.loads((run_dir / 'interaction.interactions.json').read_text(encoding='utf-8')), 1):
            if row.get('verdict') not in ('interaction', 'unverified'):
                continue
            start = EPOCH + timedelta(seconds=row['started_at'])
            end = EPOCH + timedelta(seconds=max(row['last_seen_at'], row['started_at'] + 1))
            candidate = ClipCandidate(event_id=f'{run_dir.name}-i{n}', kind='interaction', store_id='store-1', run_id=run_dir.name,
                                      camera_id='c2', zone_id='z2', window=TimeWindow(start=start, end=end),
                                      cv_verdict=row['verdict'], synthetic=False)
            found.append((candidate, run_dir, video, duration, (row['employee_track_id'], row['customer_track_id'])))
    return found


def build(reviewers, out=ACCEPT / 'review', accept=ACCEPT, videos=ROOT / 'dummydataset', seed=20261208, render=True):
    found = collect(accept, videos)
    random.Random(seed).shuffle(found)
    out = Path(out)
    (out / 'clips').mkdir(parents=True, exist_ok=True)
    key, rows = {}, []
    for index, (candidate, run_dir, video, duration, pair) in enumerate(found, 1):
        code = f'R{index:03d}'
        start = (candidate.window.start - EPOCH).total_seconds()
        end = (candidate.window.end - EPOCH).total_seconds()
        lo, hi = clip_bounds(start, end, duration)
        clip = out / 'clips' / f'{code}.mp4'
        if render:
            segment = ClipSegment(video_ref=candidate.run_id, offset_start_s=lo, offset_end_s=hi)
            render_review_clip(video, load_detections(run_dir / 'interaction.detections.json'), segment, clip,
                               highlight_tracks=pair, title=code)
        key[code] = {'event_id': candidate.event_id, 'run_id': candidate.run_id, 'cv_verdict': candidate.cv_verdict,
                     'employee_track': pair[0], 'customer_track': pair[1], 'clip_from_s': round(lo, 2), 'clip_to_s': round(hi, 2),
                     'source': video.name}
        rows.append({'item': code, 'clip': f'clips/{code}.mp4', 'decision': '', 'note': ''})
    (out / 'key.json').write_text(json.dumps(key, indent=1), encoding='utf-8')
    for reviewer in reviewers:
        path = out / f'labels_{reviewer}.csv'
        if path.exists():
            continue  # never overwrite labels a person has entered
        with path.open('w', newline='', encoding='utf-8') as handle:
            writer = csv.DictWriter(handle, fieldnames=['item', 'clip', 'decision', 'note'])
            writer.writeheader()
            writer.writerows(rows)
    return {'items': len(rows), 'meets_minimum': len(rows) >= MIN_ITEMS, 'out': str(out)}


def read_labels(path):
    labels = {}
    with Path(path).open(newline='', encoding='utf-8') as handle:
        for row in csv.DictReader(handle):
            decision = (row.get('decision') or '').strip().lower()
            if decision and decision not in DECISIONS:
                raise ValueError(f"{path}: {row['item']} has decision {decision!r}; use one of {DECISIONS}")
            if decision:
                labels[row['item']] = (decision, (row.get('note') or '').strip())
    return labels


def score(reviewers, out=ACCEPT / 'review'):
    if len(reviewers) != 2:
        raise ValueError('Scoring needs exactly two reviewers')
    out = Path(out)
    key = json.loads((out / 'key.json').read_text(encoding='utf-8'))
    candidates = [ClipCandidate(event_id=v['event_id'], kind='interaction', store_id='store-1', run_id=v['run_id'], camera_id='c2',
                                zone_id='z2', window=TimeWindow(start=EPOCH, end=EPOCH + timedelta(seconds=1)),
                                cv_verdict=v['cv_verdict'], synthetic=False) for v in key.values()]
    by_code = {code: v['event_id'] for code, v in key.items()}
    ledger, per, now = ReviewLedger(known_event_ids=by_code.values()), {}, datetime.now(timezone.utc)
    for reviewer in reviewers:
        per[reviewer] = read_labels(out / f'labels_{reviewer}.csv')
        for code, (decision, note) in per[reviewer].items():
            ledger.record(ReviewVerdict(event_id=by_code[code], reviewer_id=reviewer, decision=decision, reviewed_at=now, note=note or None))
    summary = summarise(candidates, ledger, second_reviewer_pair=tuple(reviewers))
    # Disagreements get a row to resolve; a filled-in resolution makes the final label.
    resolutions = {}
    path = out / 'disagreements.csv'
    if path.exists():
        with path.open(newline='', encoding='utf-8') as handle:
            for row in csv.DictReader(handle):
                if (row.get('resolution') or '').strip().lower() in DECISIONS:
                    resolutions[row['item']] = (row['resolution'].strip().lower(), (row.get('reason') or '').strip())
    a, b = per[reviewers[0]], per[reviewers[1]]
    differ = [c for c in key if c in a and c in b and a[c][0] != b[c][0]]
    with path.open('w', newline='', encoding='utf-8') as handle:
        writer = csv.DictWriter(handle, fieldnames=['item', 'clip', *reviewers, 'resolution', 'reason'])
        writer.writeheader()
        for code in differ:
            resolution, reason = resolutions.get(code, ('', ''))
            writer.writerow({'item': code, 'clip': f'clips/{code}.mp4', reviewers[0]: a[code][0], reviewers[1]: b[code][0],
                             'resolution': resolution, 'reason': reason})
    final = {c: (resolutions[c][0] if c in differ and c in resolutions else a[c][0]) for c in key if c in a and c in b and (c not in differ or c in resolutions)}
    confirmed, rejected = list(final.values()).count('confirmed'), list(final.values()).count('rejected')
    report = {
        'source': 'real', 'items': len(key), 'reviewed_by': {r: len(per[r]) for r in reviewers},
        'both_complete': all(len(per[r]) == len(key) for r in reviewers),
        'disagreements': len(differ), 'disagreements_resolved': sum(c in resolutions for c in differ),
        'percent_agreement': summary.agreement.percent_agreement, 'cohen_kappa': summary.agreement.cohen_kappa,
        'precision_by_cv_verdict': {s.cv_verdict: {'events': s.events, 'confirmed': s.confirmed, 'rejected': s.rejected,
                                                  'unsure': s.unsure, 'pending': s.pending, 'precision': s.precision}
                                    for s in summary.by_verdict},
        'final_precision': confirmed / (confirmed + rejected) if confirmed + rejected else None,
        'final_counts': {'confirmed': confirmed, 'rejected': rejected, 'unsure': list(final.values()).count('unsure')},
    }
    report['a10_met'] = (report['items'] >= MIN_ITEMS and report['both_complete'] and len(differ) == report['disagreements_resolved']
                         and report['cohen_kappa'] is not None)
    (out / 'review_report.json').write_text(json.dumps(report, indent=1), encoding='utf-8')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('command', choices=('build', 'score'))
    parser.add_argument('--reviewers', nargs=2, required=True, metavar=('FIRST', 'SECOND'))
    parser.add_argument('--out', default=str(ACCEPT / 'review'))
    parser.add_argument('--no-render', action='store_true', help='build the sheets and key without cutting clips')
    args = parser.parse_args()
    result = (build(args.reviewers, args.out, render=not args.no_render) if args.command == 'build'
              else score(args.reviewers, args.out))
    print(json.dumps(result, indent=1))


if __name__ == '__main__':
    main()
