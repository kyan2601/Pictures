"""Leave-one-out evaluation of the date-proposal engine.

Run from the Pictures repo root:
    .\\venvs\\windows-venv\\Scripts\\python.exe proposal_loo.py

For every trusted (anchor) file in a validated ordering, hide its date
and propose one from its neighbours -- exactly as the engine does for
suspect files -- then compare against its known embedded date.
Hundreds of labeled trials from your own backlog: exact-day rate,
within-1-day rate, mean absolute error, and signed bias, per bracket
span and per estimator variant. Read-only; changes nothing.
"""
import os
import random
import sys
from collections import defaultdict
from datetime import timedelta

sys.path.insert(0, '.')
from src import constants
from src.classes.workflows.BacklogTriage import (
    _is_anchor, _ordering_groups, classify_directory)

ESTIMATORS = ['interpolate', 'nearest-anchor', 'prev-anchor',
              'next-anchor', 'midpoint', 'interp-rounded']


def bracket(members, target, anchor_ok=_is_anchor):
    target_pos = next(pos for pos, a in members if a is target)
    prev = next(((pos, a) for pos, a in reversed(members)
                 if pos < target_pos and anchor_ok(a)), None)
    nxt = next(((pos, a) for pos, a in members
                if pos > target_pos and anchor_ok(a)), None)
    return target_pos, prev, nxt


def estimates(target_pos, prev, nxt):
    (p_pos, p), (n_pos, n) = prev, nxt
    span = n.embedded_date - p.embedded_date
    fraction = ((target_pos - p_pos) / (n_pos - p_pos)
                if n_pos > p_pos else 0.5)
    interp = p.embedded_date + span * fraction
    # Round interpolation to nearest calendar day (noon pivot) instead
    # of flooring the datetime to its date.
    rounded = interp + timedelta(hours=12)
    return {
        'interpolate': interp,
        'nearest-anchor': (p.embedded_date if fraction <= 0.5
                           else n.embedded_date),
        'prev-anchor': p.embedded_date,
        'next-anchor': n.embedded_date,
        'midpoint': p.embedded_date + span / 2,
        'interp-rounded': rounded,
    }


def bucket(span):
    if span <= timedelta(hours=36):
        return 'span<=36h (high)'
    if span <= timedelta(days=7):
        return 'span<=7d (medium)'
    if span <= timedelta(days=90):
        return 'span<=90d (low)'
    return None


def main():
    assessments, _ignored, _live, _batch = classify_directory(
        constants.NEW_MEDIA_DIR)

    # errors[bucket][estimator] = list of signed day errors
    # (proposed date - actual date, in whole days)
    errors = defaultdict(lambda: defaultdict(list))
    trials = 0
    seen = set()
    for label, members, validated in _ordering_groups(assessments):
        if not validated:
            continue
        for _pos, target in members:
            if not _is_anchor(target) or id(target) in seen:
                continue
            target_pos, prev, nxt = bracket(members, target)
            if not (prev and nxt):
                continue
            span = nxt[1].embedded_date - prev[1].embedded_date
            if span < timedelta(0):
                continue
            name = bucket(span)
            if name is None:
                continue
            seen.add(id(target))
            trials += 1
            actual = target.embedded_date.date()
            for estimator, proposed in estimates(
                    target_pos, prev, nxt).items():
                error = (proposed.date() - actual).days
                errors[name][estimator].append(error)
                errors['ALL'][estimator].append(error)

    print(f'Leave-one-out trials: {trials} trusted files with a '
          f'bracketing pair\n')
    for name in ['span<=36h (high)', 'span<=7d (medium)',
                 'span<=90d (low)', 'ALL']:
        if name not in errors:
            continue
        print(f'== {name} ==')
        print(f'{"estimator":<16} {"n":>5} {"exact%":>7} '
              f'{"within1%":>9} {"MAE(d)":>7} {"bias(d)":>8}')
        for estimator in ESTIMATORS:
            errs = errors[name][estimator]
            if not errs:
                continue
            n = len(errs)
            exact = sum(1 for e in errs if e == 0) / n * 100
            within1 = sum(1 for e in errs if abs(e) <= 1) / n * 100
            mae = sum(abs(e) for e in errs) / n
            bias = sum(errs) / n
            print(f'{estimator:<16} {n:>5} {exact:>6.1f}% '
                  f'{within1:>8.1f}% {mae:>7.2f} {bias:>+8.2f}')
        print()

    # Masked-density simulation: LOO brackets are tighter than real
    # suspect brackets (immediate neighbours are anchors). Mask 30% of
    # anchors as pretend-suspects over repeated rounds to mimic the
    # real anchor density (~13% suspect, clustered).
    print('== masked-density simulation (30% masked, 20 rounds) ==')
    groups = [(label, members) for label, members, validated
              in _ordering_groups(assessments) if validated]
    masked_errors = defaultdict(lambda: defaultdict(list))
    for round_no in range(20):
        rng = random.Random(1000 + round_no)
        for _label, members in groups:
            anchors = [a for _pos, a in members if _is_anchor(a)]
            masked = {id(a) for a in anchors if rng.random() < 0.3}
            if not masked:
                continue
            anchor_ok = lambda a: _is_anchor(a) and id(a) not in masked
            for _pos, target in members:
                if id(target) not in masked:
                    continue
                target_pos, prev, nxt = bracket(members, target,
                                                anchor_ok)
                if not (prev and nxt):
                    continue
                span = nxt[1].embedded_date - prev[1].embedded_date
                if span < timedelta(0):
                    continue
                name = bucket(span)
                if name is None:
                    continue
                actual = target.embedded_date.date()
                for estimator, proposed in estimates(
                        target_pos, prev, nxt).items():
                    error = (proposed.date() - actual).days
                    masked_errors[name][estimator].append(error)
                    masked_errors['ALL'][estimator].append(error)
    for name in ['span<=36h (high)', 'span<=7d (medium)',
                 'span<=90d (low)', 'ALL']:
        if name not in masked_errors:
            continue
        print(f'-- {name} --')
        for estimator in ESTIMATORS:
            errs = masked_errors[name][estimator]
            if not errs:
                continue
            n = len(errs)
            exact = sum(1 for e in errs if e == 0) / n * 100
            within1 = sum(1 for e in errs if abs(e) <= 1) / n * 100
            mae = sum(abs(e) for e in errs) / n
            bias = sum(errs) / n
            print(f'{estimator:<16} {n:>5} {exact:>6.1f}% '
                  f'{within1:>8.1f}% {mae:>7.2f} {bias:>+8.2f}')
        print()

    # Filename-date proposals, evaluated on trusted files that have one.
    fn_errors = [(a.filename_date.date() - a.embedded_date.date()).days
                 for a in assessments
                 if _is_anchor(a) and a.filename_date]
    if fn_errors:
        n = len(fn_errors)
        exact = sum(1 for e in fn_errors if e == 0) / n * 100
        print(f'filename-date: n={n} exact={exact:.1f}% '
              f'bias={sum(fn_errors) / n:+.2f}d')


if __name__ == '__main__':
    main()
