"""Read-only backlog preflight for the `new/` folder.

Scans a directory of not-yet-ingested media and classifies every file by
how much its capture date can be trusted, *without moving or modifying
anything*. The existing media entries silently fall back to filesystem
ctime when embedded dates are missing, which files a copied backlog under
copy-day; this module reads the raw embedded tags directly so the fallback
is visible instead of silent.

Tiers (see REASON_TIERS for the machine-readable reason codes):

- ``trusted``       embedded capture date, all cross-checks consistent.
- ``probably-fine`` embedded capture date, only minor gaps (no GPS, no
                    camera make/model, modified-date-only, ...).
- ``suspect``       no embedded date (ingest would use ctime), or an
                    implausible / contradicted date. Needs a human look
                    (e.g. ``assign-date``) before ingest.
- ``problem``       corrupt, zero-byte, or unsupported extension.

Lanes group tiers for action: safe = trusted + probably-fine,
needs-review = suspect, problem = problem.

Each file also gets a metadata-form profile describing the form its
metadata arrived in — not where it came from. Identifying the exact
source is not the goal (self-taken, AirDrop, and shared-album photos
arrive in the same full-capture form, for example); what matters for
triage is which form a file is in: ``full_embedded_capture``,
``partial_embedded``, ``stripped``, ``save_time_stamped`` (the only
timestamp is a save/download time, e.g. WeChat's
``mmexport<epoch>.jpg`` — such files are routed to needs-review
regardless of how plausible that timestamp looks), ``screenshot_like``,
or ``unknown_form`` when the evidence matches no known form. Filename
patterns are evidence for a form, not a source claim, and known
save-time patterns are registered as data in
``SAVE_TIME_EVIDENCE_PATTERNS`` so new ones can be added without
rewriting the classifier.

The classifier (`classify_directory` / `BacklogTriage.scan`) is deliberately
separate from the report rendering so safe-lane ingest and the session
triage page can reuse the same assessments.
"""

import hashlib
import html
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import exif
import ffmpeg
import PIL.Image
from pillow_heif import register_heif_opener
from prettytable import PrettyTable

from src import constants, helper
from src.classes.workflows.GallerySite import GallerySite
from src.classes.workflows.LibraryStats import LibraryStats, _human_size

TIER_TRUSTED = 'trusted'
TIER_PROBABLY_FINE = 'probably-fine'
TIER_SUSPECT = 'suspect'
TIER_PROBLEM = 'problem'

# Reason code -> the worst tier that reason alone can force. A file's tier
# is the worst tier among its reasons (trusted = no reasons at all).
REASON_TIERS = {
    # problem: cannot / should not be ingested as-is
    'zero_byte': TIER_PROBLEM,
    'unsupported_extension': TIER_PROBLEM,
    'unreadable': TIER_PROBLEM,
    # suspect: date missing, implausible, or contradicted
    'no_embedded_date': TIER_SUSPECT,
    'png_no_date': TIER_SUSPECT,
    'future_date': TIER_SUSPECT,
    'epoch_date': TIER_SUSPECT,
    'midnight_timestamp': TIER_SUSPECT,
    'filename_date_mismatch': TIER_SUSPECT,
    'capture_after_mtime': TIER_SUSPECT,
    'modified_before_capture': TIER_SUSPECT,
    'copy_day_cluster': TIER_SUSPECT,
    'save_time_stamped': TIER_SUSPECT,
    # probably-fine: embedded date present, minor gaps only
    'modified_date_only': TIER_PROBABLY_FINE,
    'exif_modified_gap': TIER_PROBABLY_FINE,
    'no_camera_fingerprint': TIER_PROBABLY_FINE,
    'no_gps': TIER_PROBABLY_FINE,
    'sequence_break': TIER_PROBABLY_FINE,
}

REASON_LABELS = {
    'zero_byte': 'Zero-byte file',
    'unsupported_extension': 'Unsupported extension',
    'unreadable': 'Unreadable / corrupt',
    'no_embedded_date': 'No embedded capture date (ingest would use copy-day ctime)',
    'png_no_date': 'PNG with no embedded date',
    'future_date': 'Embedded date is in the future',
    'epoch_date': 'Embedded date is an epoch/default placeholder',
    'midnight_timestamp': 'Embedded date is exactly midnight (date-only stamp)',
    'filename_date_mismatch': 'Filename date disagrees with embedded date',
    'capture_after_mtime': 'Capture date is after file modification time',
    'modified_before_capture': 'EXIF modified date is before capture date',
    'copy_day_cluster': 'No embedded date and ctime falls in a bulk-copy cluster',
    'save_time_stamped': 'Timestamp is a save/download time, not a capture '
                         'time (e.g. WeChat mmexport filename, or embedded '
                         'date matching file save time with no camera '
                         'fingerprint)',
    'modified_date_only': 'Only a modified date is embedded, no capture date',
    'exif_modified_gap': 'EXIF modified date is far from capture date (edited?)',
    'no_camera_fingerprint': 'No camera make/model embedded',
    'no_gps': 'No GPS coordinates embedded',
    'sequence_break': 'Camera sequence number order disagrees with dates',
}

_TIER_RANK = {TIER_TRUSTED: 0, TIER_PROBABLY_FINE: 1,
              TIER_SUSPECT: 2, TIER_PROBLEM: 3}

# Metadata forms: the form a file's metadata arrived in, inferred from
# evidence in the file. This is deliberately not source attribution --
# several sources arrive in the same form, and anything matching no
# known form stays unknown_form rather than being forced into a bucket.
FORM_FULL_CAPTURE = 'full_embedded_capture'
FORM_PARTIAL = 'partial_embedded'
FORM_STRIPPED = 'stripped'
FORM_SAVE_TIME_STAMPED = 'save_time_stamped'
FORM_SCREENSHOT_LIKE = 'screenshot_like'
FORM_UNKNOWN = 'unknown_form'
FORMS = (FORM_FULL_CAPTURE, FORM_PARTIAL, FORM_STRIPPED,
         FORM_SAVE_TIME_STAMPED, FORM_SCREENSHOT_LIKE, FORM_UNKNOWN)
FORM_LABELS = {
    FORM_FULL_CAPTURE: 'Full embedded capture metadata (capture date + '
                       'camera + GPS + dimensions)',
    FORM_PARTIAL: 'Partial embedded metadata (some capture metadata, '
                  'some missing)',
    FORM_STRIPPED: 'Stripped (no capture date, camera, or GPS)',
    FORM_SAVE_TIME_STAMPED: 'Save-time stamped (only timestamp is a '
                            'save/download time, not capture time)',
    FORM_SCREENSHOT_LIKE: 'Screenshot-like (PNG / screen dimensions, '
                          'no camera fingerprint)',
    FORM_UNKNOWN: 'Unknown form',
}

# Filename-embedded dates, most specific first. Each captures YYYYMMDD and
# optionally HHMMSS.
_FILENAME_DATE_PATTERNS = [
    re.compile(r'Screenshot[_-](\d{8})[_-](\d{6})', re.IGNORECASE),
    re.compile(r'Screenshot[_-](\d{8})', re.IGNORECASE),
    re.compile(r'IMG[-_](\d{8})[-_]WA\d+', re.IGNORECASE),
    re.compile(r'PXL[_-](\d{8})[_-](\d{6})', re.IGNORECASE),
    re.compile(r'(?:IMG|VID|DSC)[_-](\d{8})[_-](\d{6})', re.IGNORECASE),
    re.compile(r'(?<!\d)(\d{8})[_-](\d{6})(?!\d)'),
    re.compile(r'(?<!\d)(\d{8})(?!\d)'),
]

_SEQUENCE_PATTERN = re.compile(r'^(?:IMG|DSC)[_-]?(\d{3,6})(?:\D|$)', re.IGNORECASE)

# Known save-time filename patterns, as data. Each pattern is evidence
# for the save_time_stamped form, not a source claim; adding a new one
# (another messaging app, an export tool) means adding an entry here,
# not touching the classifier. Fields:
#   name          evidence id recorded on the assessment
#   markers       substrings matched case-insensitively against the path
#   epoch_pattern optional regex capturing a download/save epoch (s or
#                 ms) from the filename — save time, never capture time
#   reason_code   reason added when the pattern matches
SAVE_TIME_EVIDENCE_PATTERNS = (
    {
        # WeChat saves: mmexport<epoch-ms>.jpg, wx_camera_* in-app
        # captures, microMsg cache paths. The stamped time is when the
        # image was saved, so the date is not a capture date.
        'name': 'wechat_mmexport',
        'markers': ('mmexport', 'wx_camera', 'micromsg', 'wechat'),
        'epoch_pattern': re.compile(
            r'(?:mmexport|wx_camera[_-]?|micromsg[_-]?)(\d{10,13})(?!\d)',
            re.IGNORECASE),
        'reason_code': 'save_time_stamped',
    },
)
# An embedded date this close to the file's own save/copy times, with no
# camera fingerprint or GPS, looks like a save-time stamp rather than a
# capture time.
_SAVED_DATE_WINDOW = timedelta(days=1)
# Phone screenshots are ~19.5:9; camera photos rarely exceed 16:9.
_SCREEN_ASPECT_MIN = 1.9

# Dates at/before this year are treated as device-default placeholders.
_EPOCH_YEAR_CUTOFF = 1980
_PLACEHOLDER_DATES = {(2000, 1, 1)}
# Grace windows so timezone offsets don't manufacture false suspects.
_FUTURE_GRACE = timedelta(days=1)
_MTIME_GRACE = timedelta(days=2)
_FILENAME_DATE_TOLERANCE = timedelta(days=1)
_MODIFIED_GAP = timedelta(days=365)
# A ctime bucket (one clock hour) holding at least this many dateless files
# looks like a bulk copy rather than a capture session.
_COPY_CLUSTER_MIN = 10


@dataclass
class FileAssessment:
    filepath: str
    filename: str
    ext: str
    media_type: str  # 'picture' | 'video' | 'unsupported'
    size_bytes: int
    tier: str = TIER_TRUSTED
    reasons: list = field(default_factory=list)
    date_source: str = 'none'  # e.g. 'exif_original', 'quicktime', 'filename', 'ctime'
    embedded_date: datetime = None
    best_date: datetime = None  # best available date for grouping/reporting
    has_gps: bool = False
    camera: str = None
    width: int = None
    height: int = None
    metadata_form: str = FORM_UNKNOWN
    form_evidence: str = None  # matched evidence-pattern name, if any
    download_date: datetime = None  # save/export time, never capture time
    ctime: datetime = None
    mtime: datetime = None
    filename_date: datetime = None
    sequence_number: int = None
    is_live_photo_movie: bool = False

    @property
    def lane(self):
        if self.tier in (TIER_TRUSTED, TIER_PROBABLY_FINE):
            return 'safe'
        if self.tier == TIER_SUSPECT:
            return 'needs-review'
        return 'problem'

    def add_reason(self, code):
        if code not in self.reasons:
            self.reasons.append(code)
        forced = REASON_TIERS[code]
        if _TIER_RANK[forced] > _TIER_RANK[self.tier]:
            self.tier = forced


def _parse_exif_datetime(value):
    if not value:
        return None
    try:
        return datetime.strptime(str(value).strip(), '%Y:%m:%d %H:%M:%S')
    except (ValueError, TypeError):
        return None


def _parse_iso_datetime(value):
    if not value:
        return None
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        for fmt in ('%Y-%m-%d %H:%M:%S', '%Y:%m:%d %H:%M:%S', '%Y-%m-%d'):
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    # Compare in naive local terms like the rest of the codebase; embedded
    # offsets are dropped (grace windows absorb the shift).
    return parsed.replace(tzinfo=None)


def parse_filename_date(filename):
    """Best-effort date embedded in a filename, or None."""
    stem = os.path.splitext(filename)[0]
    for pattern in _FILENAME_DATE_PATTERNS:
        match = pattern.search(stem)
        if not match:
            continue
        date_part = match.group(1)
        time_part = match.group(2) if match.lastindex and match.lastindex >= 2 else None
        try:
            if time_part:
                return datetime.strptime(date_part + time_part, '%Y%m%d%H%M%S')
            return datetime.strptime(date_part, '%Y%m%d')
        except ValueError:
            continue
    return None


def _sequence_number(filename):
    match = _SEQUENCE_PATTERN.match(filename)
    return int(match.group(1)) if match else None


def _parse_epoch_value(value):
    epoch_seconds = value / 1000 if value > 10 ** 11 else value
    try:
        parsed = datetime.fromtimestamp(epoch_seconds)
    except (OverflowError, OSError, ValueError):
        return None
    return parsed if 2010 <= parsed.year <= 2100 else None


def match_save_time_evidence(filepath):
    """Match a file against the SAVE_TIME_EVIDENCE_PATTERNS registry.

    Returns (pattern, download_date) for the first matching pattern, or
    (None, None). The download date is when the file was saved/exported
    (e.g. the epoch in WeChat's ``mmexport<epoch-ms>.jpg``) — evidence
    about the save, never about capture, so it is kept separate from
    capture-date handling.
    """
    haystack = filepath.replace('\\', '/').lower()
    filename = os.path.basename(filepath)
    for pattern in SAVE_TIME_EVIDENCE_PATTERNS:
        if not any(marker in haystack for marker in pattern['markers']):
            continue
        download_date = None
        epoch_pattern = pattern.get('epoch_pattern')
        if epoch_pattern:
            match = epoch_pattern.search(filename)
            if match:
                download_date = _parse_epoch_value(int(match.group(1)))
        return pattern, download_date
    return None, None


# ----------------------------------------------------------------------
# Raw embedded-tag readers. Each returns a dict with any of:
#   capture_date, modified_date, date_source, has_gps, camera
# and raises on unreadable/corrupt input.
# ----------------------------------------------------------------------

def _read_jpeg_tags(filepath):
    # Validate the image actually decodes; the exif lib alone happily
    # "parses" some truncated files.
    with PIL.Image.open(filepath) as image:
        width, height = image.size
        image.verify()
    img = exif.Image(filepath)
    tags = {'has_gps': False, 'camera': None,
            'width': width, 'height': height}
    if not img.has_exif:
        return tags
    tags['capture_date'] = _parse_exif_datetime(
        helper.try_except(lambda: img['datetime_original'], None))
    tags['modified_date'] = _parse_exif_datetime(
        helper.try_except(lambda: img['datetime'], None))
    if tags['capture_date']:
        tags['date_source'] = 'exif_original'
    make = helper.try_except(lambda: img['make'], None)
    model = helper.try_except(lambda: img['model'], None)
    tags['camera'] = ' '.join(str(p).strip() for p in (make, model) if p) or None
    tags['has_gps'] = bool(
        helper.try_except(lambda: img['gps_latitude'], None)
        and helper.try_except(lambda: img['gps_longitude'], None))
    return tags


def _read_pil_tags(filepath):
    """HEIC and PNG via PIL: IFD0 + Exif IFD (DateTimeOriginal 36867) +
    GPS IFD, plus PNG text chunks."""
    register_heif_opener()
    with PIL.Image.open(filepath) as image:
        image.load()
        width, height = image.size
        exif_data = image.getexif()
        text_chunks = dict(getattr(image, 'text', {}) or {})

    tags = {'has_gps': False, 'camera': None,
            'width': width, 'height': height}
    exif_ifd = {}
    gps_ifd = {}
    try:
        exif_ifd = exif_data.get_ifd(0x8769) or {}
    except Exception:
        pass
    try:
        gps_ifd = exif_data.get_ifd(0x8825) or {}
    except Exception:
        pass

    tags['capture_date'] = (
        _parse_exif_datetime(exif_ifd.get(36867))
        or _parse_exif_datetime(exif_ifd.get(36868)))
    tags['modified_date'] = _parse_exif_datetime(exif_data.get(306))
    if tags['capture_date']:
        tags['date_source'] = 'exif_original'

    if not tags['capture_date'] and not tags['modified_date']:
        for key in ('Creation Time', 'creation_time', 'CreateDate',
                    'DateTimeOriginal', 'date:create'):
            parsed = _parse_iso_datetime(text_chunks.get(key))
            if parsed:
                tags['capture_date'] = parsed
                tags['date_source'] = 'png_text'
                break

    make, model = exif_data.get(271), exif_data.get(272)
    tags['camera'] = ' '.join(str(p).strip() for p in (make, model) if p) or None
    tags['has_gps'] = bool(gps_ifd.get(2) and gps_ifd.get(4))
    return tags


def _read_video_tags(filepath):
    data = ffmpeg.probe(filepath)
    streams = data.get('streams') or []
    if not any(s.get('codec_type') == 'video' for s in streams):
        raise ValueError(f'No video stream in {filepath}')
    fmt_tags = (data.get('format') or {}).get('tags') or {}
    stream_tags = {}
    for stream in streams:
        stream_tags.update(stream.get('tags') or {})
    all_tags = {**stream_tags, **fmt_tags}

    video_stream = next(s for s in streams
                        if s.get('codec_type') == 'video')
    tags = {'has_gps': False, 'camera': None,
            'width': video_stream.get('width'),
            'height': video_stream.get('height')}
    for key, source in (('com.apple.quicktime.creationdate', 'quicktime'),
                        ('creation_time', 'creation_time')):
        parsed = _parse_iso_datetime(all_tags.get(key))
        if parsed:
            tags['capture_date'] = parsed
            tags['date_source'] = source
            break
    make = (all_tags.get('com.apple.quicktime.make')
            or all_tags.get('com.android.manufacturer'))
    model = (all_tags.get('com.apple.quicktime.model')
             or all_tags.get('com.android.model'))
    tags['camera'] = ' '.join(str(p).strip() for p in (make, model) if p) or None
    tags['has_gps'] = bool(
        all_tags.get('com.apple.quicktime.location.ISO6709')
        or all_tags.get('location'))
    return tags


def _read_tags(assessment):
    if assessment.ext in ('jpg', 'jpeg'):
        return _read_jpeg_tags(assessment.filepath)
    if assessment.ext in ('heic', 'png'):
        return _read_pil_tags(assessment.filepath)
    return _read_video_tags(assessment.filepath)


def _assess_metadata_form(assessment, capture, modified):
    """Profile the form this file's metadata arrived in.

    Evidence-based and deliberately conservative: anything matching no
    known form stays ``unknown_form``. Save-time evidence (a matched
    filename pattern, or an embedded date that coincides with the
    file's save/copy times) wins over other forms, because it changes
    what the timestamp means.
    """
    if assessment.form_evidence or 'save_time_stamped' in assessment.reasons:
        assessment.metadata_form = FORM_SAVE_TIME_STAMPED
        return
    if capture and assessment.camera and assessment.has_gps \
            and assessment.width and assessment.height:
        assessment.metadata_form = FORM_FULL_CAPTURE
        return
    screen_shaped = bool(
        assessment.width and assessment.height
        and max(assessment.width, assessment.height)
        / min(assessment.width, assessment.height) >= _SCREEN_ASPECT_MIN)
    if not assessment.camera and assessment.media_type == 'picture' and (
            assessment.ext == 'png' or screen_shaped
            or assessment.filename.lower().startswith('screenshot')):
        assessment.metadata_form = FORM_SCREENSHOT_LIKE
        return
    if not capture and not modified and not assessment.camera \
            and not assessment.has_gps:
        assessment.metadata_form = FORM_STRIPPED
        return
    if capture or modified or assessment.camera or assessment.has_gps:
        assessment.metadata_form = FORM_PARTIAL
        return
    assessment.metadata_form = FORM_UNKNOWN


def _classify_one(filepath, now):
    filename = os.path.basename(filepath)
    ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
    if ext in [e.value for e in constants.PictureExtension]:
        media_type = 'picture'
    elif ext in [e.value for e in constants.VideoExtension]:
        media_type = 'video'
    else:
        media_type = 'unsupported'

    stat = os.stat(filepath)
    assessment = FileAssessment(
        filepath=filepath, filename=filename, ext=ext,
        media_type=media_type, size_bytes=stat.st_size,
        ctime=datetime.fromtimestamp(stat.st_ctime),
        mtime=datetime.fromtimestamp(stat.st_mtime),
        filename_date=parse_filename_date(filename),
        sequence_number=_sequence_number(filename))

    if stat.st_size == 0:
        assessment.add_reason('zero_byte')
        assessment.best_date = assessment.filename_date or assessment.ctime
        return assessment
    if media_type == 'unsupported':
        assessment.add_reason('unsupported_extension')
        assessment.best_date = assessment.filename_date or assessment.ctime
        return assessment

    try:
        tags = _read_tags(assessment)
    except Exception:
        assessment.add_reason('unreadable')
        assessment.best_date = assessment.filename_date or assessment.ctime
        return assessment

    capture = tags.get('capture_date')
    modified = tags.get('modified_date')
    assessment.has_gps = bool(tags.get('has_gps'))
    assessment.camera = tags.get('camera')
    assessment.width = tags.get('width')
    assessment.height = tags.get('height')
    assessment.embedded_date = capture or modified

    pattern, download_date = match_save_time_evidence(filepath)
    if pattern:
        assessment.form_evidence = pattern['name']
        assessment.download_date = download_date
        # Save-time evidence: the timestamp is a save/download time,
        # not capture time, so never let the file into the safe lane
        # on the strength of it.
        assessment.add_reason(pattern['reason_code'])

    if capture:
        assessment.date_source = tags.get('date_source', 'embedded')
    elif modified:
        assessment.date_source = 'exif_modified'
        assessment.add_reason('modified_date_only')
    else:
        assessment.add_reason('no_embedded_date')
        if ext == 'png':
            assessment.add_reason('png_no_date')
        if assessment.filename_date:
            assessment.date_source = 'filename'
        elif assessment.download_date:
            # Grouping date only; explicitly a save time, not capture.
            assessment.date_source = 'save_time'
        else:
            assessment.date_source = 'ctime'

    embedded = assessment.embedded_date
    if embedded:
        if embedded > now + _FUTURE_GRACE:
            assessment.add_reason('future_date')
        if embedded.year <= _EPOCH_YEAR_CUTOFF or \
                (embedded.year, embedded.month, embedded.day) in _PLACEHOLDER_DATES:
            assessment.add_reason('epoch_date')
        if (embedded.hour, embedded.minute, embedded.second) == (0, 0, 0):
            assessment.add_reason('midnight_timestamp')
        if embedded > assessment.mtime + _MTIME_GRACE:
            assessment.add_reason('capture_after_mtime')
        if capture and modified:
            if modified < capture - _MTIME_GRACE:
                assessment.add_reason('modified_before_capture')
            elif modified - capture > _MODIFIED_GAP:
                assessment.add_reason('exif_modified_gap')
        if assessment.filename_date and abs(
                assessment.filename_date - embedded) > _FILENAME_DATE_TOLERANCE:
            assessment.add_reason('filename_date_mismatch')

    if embedded:
        if not assessment.camera:
            assessment.add_reason('no_camera_fingerprint')
        if not assessment.has_gps:
            assessment.add_reason('no_gps')
        if not assessment.camera and not assessment.has_gps \
                and not assessment.form_evidence:
            # Generic save-time stamp: embedded date coincides with the
            # file's own save/copy times and nothing ties it to a camera.
            save_times = [t for t in (assessment.ctime, assessment.mtime)
                          if t]
            if save_times and min(abs(embedded - t) for t in save_times) \
                    <= _SAVED_DATE_WINDOW:
                assessment.add_reason('save_time_stamped')

    _assess_metadata_form(assessment, capture, modified)
    assessment.best_date = (embedded or assessment.filename_date
                            or assessment.download_date or assessment.ctime)
    return assessment


def _apply_copy_day_clusters(assessments):
    """Dateless files whose ctime lands in an hour bucket shared by many
    other dateless files were almost certainly bulk-copied that hour;
    their ctime says nothing about capture."""
    dateless = [a for a in assessments
                if 'no_embedded_date' in a.reasons and a.ctime]
    buckets = Counter(a.ctime.replace(minute=0, second=0, microsecond=0)
                      for a in dateless)
    for assessment in dateless:
        bucket = assessment.ctime.replace(minute=0, second=0, microsecond=0)
        if buckets[bucket] >= _COPY_CLUSTER_MIN:
            assessment.add_reason('copy_day_cluster')


def _apply_sequence_breaks(assessments):
    """IMG_#### counters only increase, so a file whose embedded date is a
    wild outlier versus its sequence neighbours is probably misdated.
    Neighbour comparison (rather than global monotonicity) keeps counter
    resets, second devices, and re-exports from flagging whole runs."""
    sequenced = sorted(
        (a for a in assessments
         if a.sequence_number is not None and a.embedded_date),
        key=lambda a: a.sequence_number)
    for i in range(1, len(sequenced) - 1):
        prev_date = sequenced[i - 1].embedded_date
        next_date = sequenced[i + 1].embedded_date
        date = sequenced[i].embedded_date
        if abs(next_date - prev_date) <= timedelta(days=7) and \
                abs(date - prev_date) > timedelta(days=7) and \
                abs(date - next_date) > timedelta(days=7):
            sequenced[i].add_reason('sequence_break')


def _exact_duplicate_groups(assessments):
    """Groups of byte-identical files. Hashes only same-size candidates."""
    by_size = defaultdict(list)
    for assessment in assessments:
        if assessment.size_bytes > 0:
            by_size[assessment.size_bytes].append(assessment)
    groups = []
    for same_size in by_size.values():
        if len(same_size) < 2:
            continue
        by_hash = defaultdict(list)
        for assessment in same_size:
            digest = hashlib.sha256()
            try:
                with open(assessment.filepath, 'rb') as f:
                    for chunk in iter(lambda: f.read(1024 * 1024), b''):
                        digest.update(chunk)
            except OSError:
                continue
            by_hash[digest.hexdigest()].append(assessment)
        groups.extend(g for g in by_hash.values() if len(g) > 1)
    return groups


def classify_directory(directory, now=None):
    """Classify every file under `directory` (recursively, read-only).

    Returns (assessments, dot_underscore_count). Dot-underscore
    (AppleDouble) files are counted but not classified: process-new
    already sweeps them to backup.
    """
    now = now or datetime.now()
    filepaths = []
    dot_underscore = 0
    for root, _dirs, files in os.walk(directory):
        for name in files:
            if name.startswith('._'):
                dot_underscore += 1
            else:
                filepaths.append(os.path.join(root, name))

    assessments = [_classify_one(fp, now) for fp in sorted(filepaths)]

    live_movies = set(helper.identify_live_photo_movies(
        [a.filepath for a in assessments if a.media_type != 'unsupported']))
    for assessment in assessments:
        assessment.is_live_photo_movie = assessment.filepath in live_movies

    _apply_copy_day_clusters(assessments)
    _apply_sequence_breaks(assessments)
    return assessments, dot_underscore


def summarize(assessments, dot_underscore=0, duplicate_groups=None):
    """Aggregate assessments into the report summary dict."""
    if duplicate_groups is None:
        duplicate_groups = _exact_duplicate_groups(assessments)

    tiers = Counter(a.tier for a in assessments)
    lanes = Counter(a.lane for a in assessments)
    reasons = {}
    for assessment in assessments:
        for code in assessment.reasons:
            entry = reasons.setdefault(code, {'count': 0, 'examples': []})
            entry['count'] += 1
            if len(entry['examples']) < 3:
                entry['examples'].append(assessment.filename)

    by_form = {}
    for form in FORMS:
        members = [a for a in assessments if a.metadata_form == form]
        by_form[form] = {
            'count': len(members),
            'examples': [a.filename for a in members[:3]],
            'lanes': {lane: sum(1 for a in members if a.lane == lane)
                      for lane in ('safe', 'needs-review', 'problem')},
        }

    by_month = Counter(
        a.best_date.strftime('%Y-%m') if a.best_date else 'unknown'
        for a in assessments)
    by_ext = Counter(a.ext or '(none)' for a in assessments)
    media = [a for a in assessments if a.media_type != 'unsupported']

    return {
        'files': len(assessments),
        'pictures': sum(1 for a in assessments if a.media_type == 'picture'),
        'videos': sum(1 for a in assessments if a.media_type == 'video'),
        'bytes': sum(a.size_bytes for a in assessments),
        'tiers': {tier: tiers.get(tier, 0) for tier in
                  (TIER_TRUSTED, TIER_PROBABLY_FINE, TIER_SUSPECT, TIER_PROBLEM)},
        'lanes': {lane: lanes.get(lane, 0)
                  for lane in ('safe', 'needs-review', 'problem')},
        'reasons': dict(sorted(reasons.items(),
                               key=lambda item: -item[1]['count'])),
        'by_form': by_form,
        'by_month': dict(sorted(by_month.items())),
        'by_ext': dict(sorted(by_ext.items(), key=lambda item: -item[1])),
        'with_gps': sum(1 for a in media if a.has_gps),
        'media_files': len(media),
        'live_photo_movies': sum(1 for a in assessments if a.is_live_photo_movie),
        'dot_underscore': dot_underscore,
        'duplicate_groups': len(duplicate_groups),
        'duplicate_files': sum(len(g) for g in duplicate_groups),
        'unsupported': [a.filename for a in assessments
                        if a.media_type == 'unsupported'],
    }


class BacklogTriage:
    """Backlog preflight report: terminal summary + dashboard page.

    Read-only with respect to the backlog itself; the only write is the
    report page under review/backlog/. Always rebuilds (a preflight is a
    snapshot, not a persistent page).
    """

    CATEGORY = 'backlog'

    def __init__(self, directory=None):
        self.directory = directory or constants.NEW_MEDIA_DIR

    def scan(self, now=None):
        """Reusable entry point for safe-lane ingest / session triage."""
        return classify_directory(self.directory, now=now)

    def report(self, now=None):
        if not os.path.isdir(self.directory):
            print(f'Backlog directory does not exist: {self.directory}')
            return None
        assessments, dot_underscore = self.scan(now=now)
        summary = summarize(assessments, dot_underscore)
        self._print_summary(summary)
        page_path = GallerySite(constants.REVIEW_DIR).add_page(
            self.CATEGORY, 'index', 'Backlog Preflight',
            self._sections(summary))
        print(f'Page: {page_path}')
        summary['page_path'] = page_path
        summary['assessments'] = assessments
        return summary

    # ------------------------------------------------------------------
    # Terminal summary
    # ------------------------------------------------------------------

    def _print_summary(self, s):
        print(f"Backlog preflight: {self.directory} (read-only)")
        print(f"{s['files']} file(s): {s['pictures']} photo(s), "
              f"{s['videos']} video(s), {_human_size(s['bytes'])}")
        lanes = PrettyTable(['Lane', 'Files'])
        lanes.align = 'r'
        lanes.align['Lane'] = 'l'
        lanes.add_row(['safe (trusted + probably-fine)', s['lanes']['safe']])
        lanes.add_row(['needs-review (suspect)', s['lanes']['needs-review']])
        lanes.add_row(['problem', s['lanes']['problem']])
        print(lanes)
        tiers = s['tiers']
        print(f"Tiers: {tiers[TIER_TRUSTED]} trusted, "
              f"{tiers[TIER_PROBABLY_FINE]} probably-fine, "
              f"{tiers[TIER_SUSPECT]} suspect, {tiers[TIER_PROBLEM]} problem")
        if s['reasons']:
            print('Reasons:')
            for code, entry in s['reasons'].items():
                examples = ', '.join(entry['examples'])
                print(f"  {code}: {entry['count']} "
                      f"({REASON_LABELS.get(code, code)}) e.g. {examples}")
        print('Metadata forms (form metadata arrived in, not source):')
        for form, entry in s['by_form'].items():
            if not entry['count']:
                continue
            examples = ', '.join(entry['examples'])
            print(f"  {form}: {entry['count']} "
                  f"({FORM_LABELS[form]}) e.g. {examples}")
        if s['by_month']:
            print('By month (best-available date): '
                  + ', '.join(f"{m}={c}" for m, c in s['by_month'].items()))
        if s['by_ext']:
            print('By extension: '
                  + ', '.join(f"{e}={c}" for e, c in s['by_ext'].items()))
        print(f"GPS: {s['with_gps']}/{s['media_files']} media file(s)")
        print(f"Live Photo movies: {s['live_photo_movies']}")
        print(f"Dot-underscore files: {s['dot_underscore']}")
        print(f"Exact duplicates within backlog: {s['duplicate_groups']} "
              f"group(s), {s['duplicate_files']} file(s) (count only, no action)")
        if s['unsupported']:
            print('Unsupported files: ' + ', '.join(s['unsupported'][:10])
                  + (' …' if len(s['unsupported']) > 10 else ''))

    # ------------------------------------------------------------------
    # Dashboard page (same cards/bars idiom as the library health page)
    # ------------------------------------------------------------------

    @staticmethod
    def _bar_html(label, part, whole, level=None, value_text=None):
        pct = 100 * part / whole if whole else 0.0
        if level is None:
            level = 'good' if pct >= 90 else 'ok' if pct >= 60 else 'low'
        if value_text is None:
            value_text = f'{pct:.0f}%' if whole else '—'
        return (f'<div class="bar-row"><span class="bar-name">'
                f'{html.escape(str(label))}</span>'
                f'<span class="bar-track"><span class="bar-fill {level}" '
                f'style="width:{pct:.0f}%"></span></span>'
                f'<span class="bar-pct">{value_text}</span></div>')

    def _sections(self, s):
        total = s['files']
        glance = LibraryStats._cards_html([
            (f"{total:,}", 'Files'),
            (f"{s['pictures']:,}", 'Photos'),
            (f"{s['videos']:,}", 'Videos'),
            (_human_size(s['bytes']), 'Storage'),
            (f"{s['lanes']['safe']:,}", 'Safe lane'),
            (f"{s['lanes']['needs-review']:,}", 'Needs review'),
            (f"{s['lanes']['problem']:,}", 'Problem'),
        ])
        lane_bars = ''.join([
            self._bar_html(f"Safe ({s['lanes']['safe']})",
                           s['lanes']['safe'], total, level='good'),
            self._bar_html(f"Needs review ({s['lanes']['needs-review']})",
                           s['lanes']['needs-review'], total, level='ok'),
            self._bar_html(f"Problem ({s['lanes']['problem']})",
                           s['lanes']['problem'], total, level='low'),
        ])
        tiers = s['tiers']
        tier_line = (f'<p class="dash-sub">{tiers[TIER_TRUSTED]} trusted · '
                     f'{tiers[TIER_PROBABLY_FINE]} probably-fine · '
                     f'{tiers[TIER_SUSPECT]} suspect · '
                     f'{tiers[TIER_PROBLEM]} problem — read-only scan of '
                     f'{html.escape(self.directory)}, nothing moved.</p>')
        sections = [{'heading': 'Backlog at a glance', 'note': '',
                     'items': [],
                     'html': glance + f'<div class="bars">{lane_bars}</div>'
                     + tier_line}]

        form_levels = {FORM_FULL_CAPTURE: 'good', FORM_PARTIAL: 'ok',
                       FORM_STRIPPED: 'low', FORM_SAVE_TIME_STAMPED: 'low',
                       FORM_SCREENSHOT_LIKE: 'ok', FORM_UNKNOWN: 'low'}
        form_bars = ''.join(
            self._bar_html(f"{form} ({entry['count']})",
                           entry['count'], total,
                           level=form_levels[form])
            for form, entry in s['by_form'].items() if entry['count'])
        form_lines = [
            '<p class="dash-sub">The form each file\'s metadata arrived '
            'in — not where it came from. Filename patterns (e.g. '
            'WeChat mmexport) are evidence for the save-time-stamped '
            'form, not a source claim.</p>']
        for form, entry in s['by_form'].items():
            if not entry['count']:
                continue
            examples = ', '.join(html.escape(e) for e in entry['examples'])
            form_lines.append(
                f'<p class="dash-sub"><strong>{html.escape(form)}</strong> '
                f'× {entry["count"]} — {html.escape(FORM_LABELS[form])}. '
                f'e.g. {examples}</p>')
        sections.append({
            'heading': 'Metadata forms', 'note': '', 'items': [],
            'html': f'<div class="bars">{form_bars}</div>'
                    + ''.join(form_lines)})

        if s['reasons']:
            lines = []
            for code, entry in s['reasons'].items():
                examples = ', '.join(html.escape(e) for e in entry['examples'])
                lines.append(
                    f'<p class="dash-sub"><strong>{html.escape(code)}</strong> '
                    f'× {entry["count"]} — '
                    f'{html.escape(REASON_LABELS.get(code, code))}. '
                    f'e.g. {examples}</p>')
            sections.append({'heading': 'Why files are flagged', 'note': '',
                             'items': [], 'html': ''.join(lines)})

        if s['by_month']:
            peak = max(s['by_month'].values())
            bars = ''.join(
                self._bar_html(month, count, peak, level='',
                               value_text=str(count))
                for month, count in s['by_month'].items())
            sections.append({
                'heading': 'By month (best-available date)', 'note': '',
                'items': [],
                'html': '<p class="dash-sub">Embedded date where present, '
                        'else filename date, else copy-day ctime.</p>'
                        f'<div class="bars">{bars}</div>'})

        detail_lines = [
            'By extension: ' + ', '.join(
                f'{ext}={count}' for ext, count in s['by_ext'].items()),
            f"GPS embedded: {s['with_gps']}/{s['media_files']} media files",
            f"Live Photo movies: {s['live_photo_movies']}",
            f"Dot-underscore (AppleDouble) files: {s['dot_underscore']}",
            f"Exact duplicates within backlog: {s['duplicate_groups']} "
            f"group(s), {s['duplicate_files']} file(s) — count only, "
            f"no action taken",
        ]
        if s['unsupported']:
            shown = ', '.join(html.escape(name)
                              for name in s['unsupported'][:20])
            detail_lines.append('Unsupported files: ' + shown
                                + (' …' if len(s['unsupported']) > 20 else ''))
        sections.append({
            'heading': 'Details', 'note': '', 'items': [],
            'html': ''.join(f'<p class="dash-sub">{line}</p>'
                            for line in detail_lines)})
        return sections
