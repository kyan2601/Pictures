import os
import re
from datetime import datetime, timedelta

import pandas as pd
from prettytable import PrettyTable

from src import constants, helper
from src.classes.entities.EventsMetadataFile import EventsMetadataFile
from src.classes.entities.MetadataFile import MetadataFile
from src.classes.workflows.GallerySite import GallerySite


def _human_size(num_bytes):
    size = float(num_bytes)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if size < 1024 or unit == 'TB':
            return f'{size:.1f} {unit}'
        size /= 1024


def _media_type(filepath):
    ext = filepath.rsplit('.', 1)[-1].lower() if '.' in str(filepath) else ''
    if ext in [e.value for e in constants.PictureExtension]:
        return 'picture'
    if ext in [e.value for e in constants.VideoExtension]:
        return 'video'
    return 'other'


def _has_text(value):
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return False
    return str(value).strip() != ''


class LibraryStats:
    """Prints library-wide statistics: file counts, storage, annotation
    coverage, hash coverage, events, and review status."""

    def run(self, years=None):
        years = years if years else helper.get_years_with_metadata()
        per_year = {}
        for year in years:
            per_year[year] = self._stats_for_year(MetadataFile.get_instance(year).df)
        if not per_year:
            print('No metadata found.')
            return per_year
        self._print_tables(per_year)
        self._print_library_wide()
        return per_year

    @staticmethod
    def _stats_for_year(df):
        stats = {
            'files': 0, 'pictures': 0, 'videos': 0, 'other': 0,
            'bytes': 0, 'picture_bytes': 0, 'video_bytes': 0,
            'missing_files': 0,
            'titled': 0, 'tagged': 0, 'with_people': 0, 'commented': 0,
            'highlights': 0, 'in_events': 0, 'pictures_with_hash': 0,
            'with_location': 0, 'with_gps': 0,
            'months': {},
        }
        if df is None or df.empty:
            return stats
        for _, row in df.iterrows():
            stats['files'] += 1
            media_type = _media_type(row['filepath'])
            stats[media_type + 's' if media_type != 'other' else 'other'] += 1

            filepath = row['filepath']
            if filepath and os.path.exists(filepath):
                size = os.path.getsize(filepath)
                stats['bytes'] += size
                if media_type == 'picture':
                    stats['picture_bytes'] += size
                elif media_type == 'video':
                    stats['video_bytes'] += size
            else:
                stats['missing_files'] += 1

            if _has_text(row.get('title')):
                stats['titled'] += 1
            if _has_text(row.get('tags')):
                stats['tagged'] += 1
            if _has_text(row.get('people')):
                stats['with_people'] += 1
            if _has_text(row.get('comments')):
                stats['commented'] += 1
            if row.get('is_highlight') == 1:
                stats['highlights'] += 1
            if _has_text(row.get('event_id')):
                stats['in_events'] += 1
            if media_type == 'picture' and _has_text(row.get('phash')):
                stats['pictures_with_hash'] += 1
            if _has_text(row.get('location_city')):
                stats['with_location'] += 1
            if pd.notna(row.get('latitude')) and pd.notna(row.get('longitude')):
                stats['with_gps'] += 1

            dt = row.get('dt')
            month = dt.strftime('%Y-%m') if pd.notna(dt) else 'unknown'
            stats['months'][month] = stats['months'].get(month, 0) + 1
        return stats

    def _print_tables(self, per_year):
        totals = {key: 0 for key in
                  ('files', 'pictures', 'videos', 'other', 'bytes', 'missing_files')}

        overview = PrettyTable(['Year', 'Files', 'Pictures', 'Videos', 'Storage', 'Missing files'])
        overview.align = 'r'
        overview.align['Year'] = 'l'
        for year in sorted(per_year):
            s = per_year[year]
            for key in totals:
                totals[key] += s[key]
            overview.add_row([year, s['files'], s['pictures'], s['videos'],
                              _human_size(s['bytes']), s['missing_files']])
        overview.add_row(['TOTAL', totals['files'], totals['pictures'], totals['videos'],
                          _human_size(totals['bytes']), totals['missing_files']])
        print(overview)

        coverage = PrettyTable(['Year', 'Titled', 'Tagged', 'People', 'Comments',
                                'Highlights', 'In events', 'Pictures w/ hash'])
        coverage.align = 'r'
        coverage.align['Year'] = 'l'
        for year in sorted(per_year):
            s = per_year[year]
            coverage.add_row([year, f"{s['titled']}/{s['files']}", f"{s['tagged']}/{s['files']}",
                              f"{s['with_people']}/{s['files']}", f"{s['commented']}/{s['files']}",
                              s['highlights'], s['in_events'],
                              f"{s['pictures_with_hash']}/{s['pictures']}"])
        print(coverage)

        months = PrettyTable(['Month', 'Files'])
        months.align = 'r'
        months.align['Month'] = 'l'
        all_months = {}
        for s in per_year.values():
            for month, count in s['months'].items():
                all_months[month] = all_months.get(month, 0) + count
        for month in sorted(all_months):
            months.add_row([month, all_months[month]])
        print(months)

    def _print_library_wide(self):
        try:
            event_count = len(EventsMetadataFile.get_instance().df)
        except RuntimeError:
            event_count = 0
        total_pages, pending_pages = GallerySite(constants.REVIEW_DIR).get_review_stats()
        print(f'Events: {event_count}')
        print(f'Review pages: {total_pages} total, {pending_pages} pending')

    # ------------------------------------------------------------------
    # Library health page: the run() numbers as a persistent gallery page,
    # with coverage percentages and a biggest-gaps summary, so cleanup
    # effort can be aimed at the years/dimensions that need it most.
    # ------------------------------------------------------------------

    HEALTH_CATEGORY = 'library-health'

    # (stats key, denominator key, display label)
    _COVERAGE_DIMENSIONS = [
        ('titled', 'files', 'Titled'),
        ('tagged', 'files', 'Tagged'),
        ('with_people', 'files', 'People'),
        ('with_location', 'files', 'Location'),
        ('with_gps', 'files', 'GPS'),
        ('pictures_with_hash', 'pictures', 'Hashed'),
    ]

    @staticmethod
    def _pct(part, whole):
        return f'{100 * part / whole:.0f}%' if whole else '—'

    @staticmethod
    def _pct_value(part, whole):
        return 100 * part / whole if whole else 0.0

    def _bar_html(self, label, part, whole):
        pct = self._pct_value(part, whole)
        level = 'good' if pct >= 90 else 'ok' if pct >= 60 else 'low'
        return (f'<div class="bar-row"><span class="bar-name">{label}</span>'
                f'<span class="bar-track"><span class="bar-fill {level}" '
                f'style="width:{pct:.0f}%"></span></span>'
                f'<span class="bar-pct">{self._pct(part, whole)}</span></div>')

    def _bars_html(self, stats):
        rows = ''.join(
            self._bar_html(label, stats[key], stats[denom])
            for key, denom, label in self._COVERAGE_DIMENSIONS)
        return f'<div class="bars">{rows}</div>'

    @staticmethod
    def _cards_html(cards):
        inner = ''.join(
            f'<div class="stat-card"><div class="stat-value">{value}</div>'
            f'<div class="stat-label">{label}</div></div>'
            for value, label in cards)
        return f'<div class="dash-cards">{inner}</div>'

    # (stats key, denominator key, label, action when missing)
    _GAP_ACTIONS = {
        'titled': 'Titles are manual (annotate); no bulk source yet.',
        'tagged': 'Tags are manual (annotate); automated tagging '
                  'would move this.',
        'with_people': 'Run faces scan, name clusters, then faces apply.',
        'with_location': 'Run location enrich --execute to derive '
                         'city/country from GPS.',
        'with_gps': 'No GPS embedded; location inheritance could '
                    'fill some from neighbours.',
        'pictures_with_hash': 'Run cleanup to backfill pixel hashes.',
    }

    @staticmethod
    def _backup_directory_time(path):
        """Best available creation time for a backup directory.

        Timestamp-prefixed backup names are authoritative. For manually
        named backup folders, fall back to directory mtime so they still
        appear in the housekeeping nudge.
        """
        name = os.path.basename(path)
        match = re.match(r'(\d{14})(?:_|$)', name)
        if match:
            try:
                return datetime.strptime(match.group(1), '%Y%m%d%H%M%S')
            except ValueError:
                pass
        return datetime.fromtimestamp(os.path.getmtime(path))

    @staticmethod
    def _directory_size(path):
        total = 0
        for dirpath, dirnames, filenames in os.walk(path):
            # Do not follow symlinked directories out of the backup tree.
            dirnames[:] = [
                dirname for dirname in dirnames
                if not os.path.islink(os.path.join(dirpath, dirname))]
            for filename in filenames:
                filepath = os.path.join(dirpath, filename)
                try:
                    if not os.path.islink(filepath):
                        total += os.path.getsize(filepath)
                except OSError:
                    continue
        return total

    @classmethod
    def _old_backup_summary(cls, now=None, retention_days=30):
        """Summarize backup folders older than the retention window.

        Read-only: this only powers a manual-review nudge on the health
        page. It never deletes or schedules cleanup.
        """
        summary = {'count': 0, 'bytes': 0, 'oldest': None,
                   'retention_days': retention_days}
        if not os.path.isdir(constants.BACKUP_DIR):
            return summary
        cutoff = (now or datetime.now()) - timedelta(days=retention_days)
        for name in os.listdir(constants.BACKUP_DIR):
            path = os.path.join(constants.BACKUP_DIR, name)
            if not os.path.isdir(path) or os.path.islink(path):
                continue
            try:
                created = cls._backup_directory_time(path)
            except OSError:
                continue
            if created >= cutoff:
                continue
            summary['count'] += 1
            summary['bytes'] += cls._directory_size(path)
            if summary['oldest'] is None or created < summary['oldest']:
                summary['oldest'] = created
        return summary

    def _health_sections(self, per_year):
        totals = {}
        for s in per_year.values():
            for key, value in s.items():
                if isinstance(value, int):
                    totals[key] = totals.get(key, 0) + value
        years = sorted(per_year)
        span = (f'{years[0]}' if years[0] == years[-1]
                else f'{years[0]}–{years[-1]}')

        # -- Current state: verdict first ------------------------------
        missing = totals.get('missing_files', 0)
        if missing:
            verdict = (f'<p class="verdict">{totals["files"]:,} files · '
                       f'<span class="low">{missing:,} missing on '
                       f'disk</span> · {_human_size(totals["bytes"])}</p>')
        else:
            verdict = (f'<p class="verdict">{totals["files"]:,} files · '
                       f'<span class="good">all present on disk</span> · '
                       f'{_human_size(totals["bytes"])} · {span}</p>')
        context = (
            f'<div class="context-strip">'
            f'<span><strong>{totals["pictures"]:,}</strong> photos</span>'
            f'<span><strong>{totals["videos"]:,}</strong> videos</span>'
            f'<span><strong>{totals["highlights"]:,}</strong> '
            f'highlights</span>'
            f'<span><strong>{totals["in_events"]:,}</strong> in '
            f'events</span>'
            f'<span><strong>{len(years)}</strong> years</span></div>')
        sections = [{'heading': 'Current state', 'note': '', 'items': [],
                     'html': verdict + context}]

        # -- Integrity first; enrichment is not urgency ----------------
        gaps = []
        for key, denom, label in self._COVERAGE_DIMENSIONS:
            total_missing = totals[denom] - totals[key]
            if total_missing <= 0:
                continue
            worst_year = max(
                years, key=lambda y: per_year[y][denom] - per_year[y][key])
            worst_missing = (per_year[worst_year][denom]
                             - per_year[worst_year][key])
            gaps.append((total_missing, key, label, worst_year,
                         worst_missing, per_year[worst_year][denom],
                         totals[denom]))
        gaps.sort(reverse=True)

        if missing:
            sections.append({
                'heading': 'Needs your attention',
                'note': 'Integrity issues only.',
                'items': [],
                'html': (
                    '<div class="attention-list">'
                    '<div class="attention-row low">'
                    f'<div><div class="attention-count">{missing:,}</div>'
                    '<div class="attention-share">files</div></div>'
                    '<div><span class="attention-title">Metadata rows '
                    'whose files are missing on disk</span>'
                    '<div class="attention-desc">Run cleanup --year '
                    '&lt;year&gt; to inspect; do not execute blindly.'
                    '</div></div></div></div>'),
            })

        backups = self._old_backup_summary()
        if backups['count']:
            oldest = backups['oldest'].strftime('%Y-%m-%d')
            folder_word = 'folder' if backups['count'] == 1 else 'folders'
            sections.append({
                'heading': 'Housekeeping',
                'note': 'Manual review only; nothing is deleted '
                        'automatically.',
                'items': [],
                'html': (
                    '<div class="attention-list">'
                    '<div class="attention-row">'
                    f'<div><div class="attention-count">'
                    f'{backups["count"]:,}</div>'
                    '<div class="attention-share">old backups</div></div>'
                    '<div><span class="attention-title">'
                    f'{backups["count"]:,} backup {folder_word} older '
                    f'than {backups["retention_days"]} days</span>'
                    '<div class="attention-desc">'
                    f'{_human_size(backups["bytes"])} total · oldest '
                    f'{oldest}. Review manually when certain; '
                    'cleanup-backups defaults to a dry run.'
                    '</div></div></div></div>'),
            })

        rows = []
        for total_missing, key, label, worst_year, worst_missing, \
                worst_denom, denom_total in gaps:
            pct_missing = self._pct(total_missing, denom_total)
            rows.append(
                '<div class="attention-row">'
                f'<div><div class="attention-count">'
                f'{total_missing:,}</div>'
                f'<div class="attention-share">{pct_missing} '
                f'without</div></div>'
                f'<div><span class="attention-title">{label} '
                f'coverage</span>'
                f'<div class="attention-desc">Largest gap in '
                f'{worst_year} ({worst_missing:,} of {worst_denom:,}). '
                f'{self._GAP_ACTIONS.get(key, "")}</div></div></div>')
        if not rows:
            rows.append('<p class="dash-sub">No enrichment gaps found.</p>')
        sections.append({
            'heading': 'Enrichment opportunities',
            'note': 'Expected coverage gaps, ranked by files without '
                    'each kind of metadata. These are optional '
                    'improvements, not integrity problems or urgent '
                    'cleanup.',
            'items': [],
            'html': f'<div class="attention-list">{"".join(rows)}</div>',
        })

        # -- Coverage --------------------------------------------------
        sections.append({
            'heading': 'Coverage',
            'note': 'Share of files carrying each kind of metadata.',
            'items': [],
            'html': self._bars_html(totals),
        })

        # -- By year ---------------------------------------------------
        year_cards = []
        for year in sorted(per_year, reverse=True):
            s = per_year[year]
            year_cards.append(
                f'<div class="lane-card">'
                f'<div class="lane-name">{year}'
                f'<span class="lane-pct">{s["files"]:,} files · '
                f'{_human_size(s["bytes"])}</span></div>'
                f'{self._bars_html(s)}</div>')
        sections.append({
            'heading': 'By year',
            'note': '',
            'items': [],
            'html': ('<div class="proposal-cards">'
                     + ''.join(year_cards) + '</div>'),
        })

        # -- Context: files by month -----------------------------------
        all_months = {}
        for s in per_year.values():
            for month, count in s['months'].items():
                all_months[month] = all_months.get(month, 0) + count
        recent = sorted(all_months)[-24:]
        peak = max((all_months[m] for m in recent), default=1)
        month_rows = ''.join(
            f'<div class="bar-row"><span class="bar-name">{m}</span>'
            f'<span class="bar-track"><span class="bar-fill" '
            f'style="width:{100 * all_months[m] / peak:.0f}%"></span>'
            f'</span><span class="bar-pct">{all_months[m]:,}</span>'
            f'</div>' for m in recent)
        sections.append({
            'heading': 'Context',
            'note': 'Files by capture month, most recent 24 months.',
            'items': [],
            'html': f'<div class="bars wide">{month_rows}</div>',
        })
        return sections

    def build_health_page(self, regenerate=False):
        """Builds (or serves) review/library-health/index.html: per-year
        annotation/location/hash coverage with a biggest-gaps summary.
        Re-running serves the saved page; regenerate=True rebuilds it."""
        page_path = os.path.join(
            constants.REVIEW_DIR, self.HEALTH_CATEGORY, 'index.html')
        if os.path.exists(page_path) and not regenerate:
            print(f'Library health page already exists: {page_path}')
            print('Serving the existing page. '
                  'Re-run with --regenerate to rebuild it.')
            return page_path

        per_year = {}
        for year in helper.get_years_with_metadata():
            per_year[year] = self._stats_for_year(MetadataFile.get_instance(year).df)
        if not per_year:
            print('No metadata found.')
            return None

        sections = self._health_sections(per_year)
        written = GallerySite(constants.REVIEW_DIR).add_page(
            self.HEALTH_CATEGORY, 'index', 'Library Health', sections)
        total_files = sum(s['files'] for s in per_year.values())
        print(f'Library health: {total_files} file(s) across '
              f'{len(per_year)} year(s).')
        print(f'Page: {written}')
        return written
