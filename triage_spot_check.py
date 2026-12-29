"""Manual spot-check for backlog triage classifications.

Run from the Pictures repo root:
    .\\venvs\\windows-venv\\Scripts\\python.exe triage_spot_check.py

1. Runs invariant checks over 100% of files (count reconciliation,
   safe-lane purity, Live Photo pairing).
2. Draws a seeded random stratified sample and walks you through it:
   the photo opens, you judge it, THEN the classification is revealed
   and you score it. Your judgment, unbiased sample, machine arithmetic.
"""
import os
import random
import sys
from collections import Counter

sys.path.insert(0, '.')
from src import constants
from src.classes.workflows.BacklogTriage import classify_directory

SEED = 20261228
SAMPLES = [  # (stratum name, predicate, count)
    ('trusted', lambda a: a.tier == 'trusted', 10),
    ('probably-fine', lambda a: a.tier == 'probably-fine', 5),
    ('suspect:no_embedded_date',
     lambda a: 'no_embedded_date' in a.reasons, 3),
    ('suspect:save_time_stamped',
     lambda a: 'save_time_stamped' in a.reasons, 3),
    ('suspect:copy_day_cluster',
     lambda a: 'copy_day_cluster' in a.reasons, 3),
    ('proposal:high', lambda a: a.proposal_confidence == 'high', 10),
    ('proposal:medium', lambda a: a.proposal_confidence == 'medium', 10),
    ('proposal:low', lambda a: a.proposal_confidence == 'low', 5),
    ('proposal:none',
     lambda a: a.tier == 'suspect' and not a.proposal_confidence, 5),
]


def invariants(directory, assessments, ignored, live_movies):
    on_disk = sum(len(files) for _r, _d, files in os.walk(directory))
    accounted = (len(assessments) + len(live_movies)
                 + ignored['dot_underscore'] + ignored['ds_store'])
    print(f'files on disk: {on_disk}  accounted: {accounted}  '
          f'{"OK" if on_disk == accounted else "MISMATCH!"}')

    safe = [a for a in assessments if a.lane == 'safe']
    bad_safe = [a for a in safe
                if not a.embedded_date
                or 'save_time_stamped' in a.reasons]
    print(f'safe lane: {len(safe)}  without embedded date or with '
          f'save-time stamp: {len(bad_safe)}  '
          f'{"OK" if not bad_safe else "PROBLEM!"}')

    suspect = [a for a in assessments if a.tier == 'suspect']
    reasonless = [a for a in suspect if not a.reasons]
    print(f'suspect: {len(suspect)}  with no reason code: '
          f'{len(reasonless)}  {"OK" if not reasonless else "PROBLEM!"}')

    stills = {os.path.splitext(a.filepath)[0].lower()
              for a in assessments}
    orphans = [m for m in live_movies
               if os.path.splitext(m)[0].lower() not in stills]
    print(f'Live Photo movies excluded: {len(live_movies)}  '
          f'without matching still: {len(orphans)}  '
          f'{"OK" if not orphans else "PROBLEM!"}')

    exts = Counter(a.ext for a in assessments)
    print('extensions classified:', dict(sorted(exts.items())))


def main():
    directory = constants.NEW_MEDIA_DIR
    assessments, ignored, live_movies, _batch = classify_directory(
        directory)
    print('=== Invariants (100% of files) ===')
    invariants(directory, assessments, ignored, live_movies)

    rng = random.Random(SEED)
    sample = []
    seen = set()
    for name, predicate, count in SAMPLES:
        pool = [a for a in assessments
                if predicate(a) and a.filepath not in seen]
        for a in rng.sample(pool, min(count, len(pool))):
            seen.add(a.filepath)
            sample.append((name, a))
    # Live Photo pairs: judge the movie really is Live Photo motion.
    for movie in rng.sample(live_movies, min(5, len(live_movies))):
        sample.append(('live-photo-movie', movie))

    print(f'\n=== Blind sample: {len(sample)} items (seed {SEED}) ===')
    print('For each: look at the photo, form your own view of when it '
          'was taken / whether it belongs in its lane, then press '
          'Enter to reveal and score: e=exact/right, c=close, '
          'w=wrong, s=skip (cannot judge)')
    scores = Counter()
    for i, (stratum, item) in enumerate(sample, 1):
        path = item if isinstance(item, str) else item.filepath
        print(f'\n[{i}/{len(sample)}] {os.path.basename(path)}')
        if hasattr(os, 'startfile'):
            os.startfile(path)
        input('  your call first... press Enter to reveal: ')
        if isinstance(item, str):
            print('  triage says: Live Photo movie (excluded; fate '
                  'follows its still)')
        else:
            a = item
            print(f'  triage says: stratum={stratum} tier={a.tier} '
                  f'form={a.metadata_form} reasons={a.reasons}')
            print(f'    embedded={a.embedded_date} '
                  f'proposed={a.proposed_date} '
                  f'({a.proposal_confidence}) {a.proposal_evidence or ""}')
        verdict = input('  score [e/c/w/s]: ').strip().lower()
        scores[(stratum, verdict)] += 1

    print('\n=== Scores ===')
    for stratum, _p, _c in SAMPLES + [('live-photo-movie', None, 5)]:
        row = {v: scores.get((stratum, v), 0) for v in 'ecws'}
        if any(row.values()):
            print(f'{stratum}: exact={row["e"]} close={row["c"]} '
                  f'wrong={row["w"]} skip={row["s"]}')


if __name__ == '__main__':
    main()
