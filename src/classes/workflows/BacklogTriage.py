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
from src.classes.workflows.LibraryStats import _human_size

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

# Dashboard display copy: plain-English titles/descriptions/actions for
# the HTML report. Presentation only -- tiers, lanes, reason codes, and
# forms above are unchanged.
FORM_TITLES = {
    FORM_FULL_CAPTURE: 'Full capture metadata',
    FORM_PARTIAL: 'Partial embedded metadata',
    FORM_STRIPPED: 'Stripped metadata',
    FORM_SAVE_TIME_STAMPED: 'Save-time stamped',
    FORM_SCREENSHOT_LIKE: 'Screenshot-like',
    FORM_UNKNOWN: 'Unknown form',
}

FORM_DESCRIPTIONS = {
    FORM_FULL_CAPTURE: 'Capture date, camera, GPS, and dimensions all '
                       'embedded — date can be trusted.',
    FORM_PARTIAL: 'Some capture metadata embedded, some missing.',
    FORM_STRIPPED: 'No capture date, camera, or GPS survived — '
                   'nothing to date the file by.',
    FORM_SAVE_TIME_STAMPED: 'The only timestamp is when the file was '
                            'saved/downloaded, not when it was taken.',
    FORM_SCREENSHOT_LIKE: 'PNG or screen-sized image with no camera '
                          'fingerprint.',
    FORM_UNKNOWN: 'Evidence matches no known metadata form.',
}

REASON_TITLES = {
    'zero_byte': 'Zero-byte files',
    'unsupported_extension': 'Unsupported file types',
    'unreadable': 'Unreadable / corrupt files',
    'no_embedded_date': 'No capture date embedded',
    'png_no_date': 'PNGs with no embedded date',
    'future_date': 'Date is in the future',
    'epoch_date': 'Placeholder / epoch date',
    'midnight_timestamp': 'Date-only (midnight) timestamp',
    'filename_date_mismatch': 'Filename date disagrees with embedded date',
    'capture_after_mtime': 'Capture date after file modification',
    'modified_before_capture': 'Modified date before capture date',
    'copy_day_cluster': 'Bulk-copy timestamp cluster',
    'save_time_stamped': 'Save/download timestamp, not capture time',
    'modified_date_only': 'Only a modified date embedded',
    'exif_modified_gap': 'Modified long after capture (edited?)',
    'no_camera_fingerprint': 'No camera make/model',
    'no_gps': 'No GPS coordinates',
    'sequence_break': 'Sequence-number order disagrees with dates',
}

REASON_ACTIONS = {
    'zero_byte': 'Re-copy from the source or delete — there is no '
                 'image data to ingest.',
    'unsupported_extension': 'Move out of the backlog or convert to a '
                             'supported format first.',
    'unreadable': 'Re-copy from the source; exclude until the file '
                  'parses cleanly.',
    'no_embedded_date': 'Eyeball and assign a date (assign-date) before '
                        'ingest, or ingest would file these under '
                        'copy day.',
    'png_no_date': 'Assign a date manually if keeping; screenshots '
                   'often only need month-level accuracy.',
    'future_date': 'Check the real date and assign it manually — the '
                   'embedded stamp cannot be right.',
    'epoch_date': 'Treat as undated: assign a date manually.',
    'midnight_timestamp': 'Day may be right, time is a placeholder — '
                          'confirm the day before ingest.',
    'filename_date_mismatch': 'Decide which date is real; the two '
                              'signals disagree.',
    'capture_after_mtime': 'Inspect before ingest — one of the '
                           'timestamps is wrong.',
    'modified_before_capture': 'Inspect before ingest — the embedded '
                               'dates contradict each other.',
    'copy_day_cluster': 'These arrived in a bulk copy with no embedded '
                        'date — assign dates by session.',
    'save_time_stamped': 'Date shown is when the file was saved, not '
                         'taken — assign the real date by session.',
    'modified_date_only': 'No action needed; ingest dates these by '
                          'their modified stamp.',
    'exif_modified_gap': 'No action needed; likely edited after '
                         'capture, capture date still trusted.',
    'no_camera_fingerprint': 'No action needed; date is embedded but '
                             'camera info is missing.',
    'no_gps': 'No action needed; location enrichment will skip these.',
    'sequence_break': 'Worth a glance — may be received/edited files '
                      'mixed into a camera sequence.',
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
    # Date proposal for suspect files (see _apply_date_proposals):
    # a suggested capture date with confidence + evidence, for human
    # approval. Never applied automatically.
    proposed_date: datetime = None
    proposal_confidence: str = None  # 'high' | 'medium' | 'low'
    proposal_evidence: str = None
    proposal_range_start: datetime = None
    proposal_range_end: datetime = None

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
    with helper.suppress_benign_exif_warnings():
        return _read_jpeg_tags_impl(filepath)


def _read_jpeg_tags_impl(filepath):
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
    """HEIC, PNG, and WebP via PIL: IFD0 + Exif IFD (DateTimeOriginal
    36867) + GPS IFD, plus PNG text chunks and XMP packets."""
    register_heif_opener()
    with PIL.Image.open(filepath) as image:
        image.load()
        width, height = image.size
        exif_data = image.getexif()
        text_chunks = dict(getattr(image, 'text', {}) or {})
        xmp = image.info.get('xmp')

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

    # DateTimeOriginal normally lives in the Exif IFD, but some
    # writers (WebP especially) put it in IFD0; check both.
    tags['capture_date'] = (
        _parse_exif_datetime(exif_ifd.get(36867))
        or _parse_exif_datetime(exif_ifd.get(36868))
        or _parse_exif_datetime(exif_data.get(36867))
        or _parse_exif_datetime(exif_data.get(36868)))
    tags['modified_date'] = _parse_exif_datetime(exif_data.get(306))
    if tags['capture_date']:
        tags['date_source'] = 'exif_original'

    if not tags['capture_date']:
        xmp_date = helper.parse_xmp_datetime(xmp)
        if xmp_date:
            tags['capture_date'] = xmp_date
            tags['date_source'] = 'xmp'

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
    if assessment.ext in ('heic', 'png', 'webp'):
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



# ----------------------------------------------------------------------
# Date proposals for suspect files.
#
# Evidence, strongest first: filename-embedded date; bracketing by
# trusted neighbours in an ordering (camera sequence IMG_####, or an
# export batch "Name - N of M" whose trusted anchors validate as
# chronological); nearest trusted neighbour; save/download date as an
# upper bound only. Proposals carry confidence + evidence and are
# never applied automatically -- they exist for human approval.
# ----------------------------------------------------------------------

_BATCH_PATTERN = re.compile(r'^(.*?)\s+-\s+(\d+)\s+of\s+(\d+)\b')
_CONFIDENCE_RANK = {'high': 3, 'medium': 2, 'low': 1}


def _is_anchor(assessment):
    """Trusted enough to vouch for a neighbour's date."""
    return (assessment.lane == 'safe' and assessment.embedded_date
            and assessment.date_source != 'exif_modified'
            and 'save_time_stamped' not in assessment.reasons)


def _ordering_groups(assessments):
    """Yield (label, [(position, assessment), ...] sorted, validated).

    Two orderings: camera sequence counters, and export batches.
    A batch ordering is only trusted when its anchors' embedded dates
    are (near-)monotonic in batch position -- validated from the data,
    not assumed.
    """
    sequences = defaultdict(list)
    batches = defaultdict(list)
    for a in assessments:
        seq = re.match(r'^(IMG|DSC)[_-]?(\d{3,6})(?:\D|$)',
                       a.filename, re.IGNORECASE)
        if seq:
            sequences[seq.group(1).upper()].append((int(seq.group(2)), a))
        batch = _BATCH_PATTERN.match(a.filename)
        if batch:
            key = (os.path.dirname(a.filepath),
                   batch.group(1).strip().lower(), int(batch.group(3)))
            batches[key].append((int(batch.group(2)), a))

    for prefix, members in sequences.items():
        yield f'{prefix} sequence', sorted(members), True
    for (_dir, prefix, total), members in batches.items():
        members = sorted(members)
        anchors = [(pos, a) for pos, a in members if _is_anchor(a)]
        validated = False
        if len(anchors) >= 3:
            pairs = list(zip(anchors, anchors[1:]))
            inversions = sum(
                1 for (_, prev), (_, nxt) in pairs
                if nxt.embedded_date < prev.embedded_date - timedelta(days=1))
            validated = inversions <= max(0, len(pairs) // 10)
        yield f'"{prefix} - N of {total}" batch', members, validated


def _bracket_candidate(label, members, target):
    """Proposal from trusted neighbours around target in an ordering."""
    positions = [pos for pos, _ in members]
    target_pos = next(pos for pos, a in members if a is target)
    prev_anchor = next(
        ((pos, a) for pos, a in reversed(members)
         if pos < target_pos and _is_anchor(a)), None)
    next_anchor = next(
        ((pos, a) for pos, a in members
         if pos > target_pos and _is_anchor(a)), None)

    if prev_anchor and next_anchor:
        (p_pos, p), (n_pos, n) = prev_anchor, next_anchor
        if n.embedded_date < p.embedded_date:
            return None  # ordering breaks here; do not guess
        span = n.embedded_date - p.embedded_date
        fraction = ((target_pos - p_pos) / (n_pos - p_pos)
                    if n_pos > p_pos else 0.5)
        # Nearest-anchor estimator, chosen by leave-one-out evaluation
        # on the real backlog (2026-12-28): photos cluster at events,
        # so interpolation lands between clusters on days nothing was
        # taken. Nearest-anchor exact-day rates: 94.8% at span<=36h,
        # 56.5% at span<=7d (vs interpolation 93.9% / 26.9%).
        proposed = (p.embedded_date if fraction <= 0.5
                    else n.embedded_date)
        if span <= timedelta(hours=36):
            confidence = 'high'
        elif span <= timedelta(days=7):
            confidence = 'medium'
        elif span <= timedelta(days=90):
            confidence = 'low'
        else:
            return None
        evidence = (f'bracketed in {label} by {p.filename} '
                    f'({p.embedded_date:%Y-%m-%d}) and {n.filename} '
                    f'({n.embedded_date:%Y-%m-%d})')
        return (confidence, proposed, evidence,
                p.embedded_date, n.embedded_date)

    anchor = prev_anchor or next_anchor
    if anchor:
        pos, a = anchor
        if abs(target_pos - pos) <= 2:
            side = 'after' if prev_anchor else 'before'
            evidence = (f'immediately {side} trusted {a.filename} '
                        f'({a.embedded_date:%Y-%m-%d}) in {label}')
            return ('low', a.embedded_date, evidence,
                    a.embedded_date, a.embedded_date)
    return None


def _apply_date_proposals(assessments):
    """Attach a proposed capture date to each suspect file, if the
    evidence supports one. Returns batch-ordering validation stats."""
    candidates = defaultdict(list)
    batch_stats = {'groups': 0, 'validated': 0}
    for label, members, validated in _ordering_groups(assessments):
        if 'batch' in label:
            batch_stats['groups'] += 1
            batch_stats['validated'] += 1 if validated else 0
        if not validated:
            continue
        member_set = {id(a) for _, a in members}
        for _, a in members:
            if a.tier != TIER_SUSPECT:
                continue
            candidate = _bracket_candidate(label, members, a)
            if candidate:
                candidates[id(a)].append(candidate)

    for a in assessments:
        if a.tier != TIER_SUSPECT:
            continue
        options = list(candidates.get(id(a), []))
        if a.filename_date:
            confidence = ('medium' if 'filename_date_mismatch' in a.reasons
                          else 'high')
            options.append((confidence, a.filename_date,
                            'date embedded in filename',
                            a.filename_date, a.filename_date))
        if a.download_date:
            options.append(('low', None,
                            f'captured on/before save date '
                            f'{a.download_date:%Y-%m-%d} (upper bound only)',
                            None, a.download_date))
        if not options:
            continue

        def rank(option):
            confidence, _date, _ev, start, end = option
            width = ((end - start).total_seconds()
                     if start and end else float('inf'))
            return (_CONFIDENCE_RANK[confidence], -width)

        confidence, proposed, evidence, start, end = max(options, key=rank)
        if ('save_time_stamped' in a.reasons and proposed
                and 'filename' not in evidence):
            # Batch position of a save-time-stamped file reflects save
            # order, not capture spacing (WeChat clusters saved days
            # later); spot-check found these a day off. Downgrade.
            confidence = {'high': 'medium', 'medium': 'low',
                          'low': 'low'}[confidence]
            evidence += ('; downgraded: save-time-stamped file, batch '
                         'position may reflect save order')
        if (proposed and a.download_date
                and proposed > a.download_date + timedelta(days=1)):
            # Proposal postdates the save: evidence conflicts, say so.
            confidence = {'high': 'medium', 'medium': 'low',
                          'low': 'low'}[confidence]
            evidence += (f'; conflicts with save date '
                         f'{a.download_date:%Y-%m-%d}')
        a.proposed_date = proposed
        a.proposal_confidence = confidence
        a.proposal_evidence = evidence
        a.proposal_range_start = start
        a.proposal_range_end = end
    return batch_stats


def classify_directory(directory, now=None):
    """Classify every decision-bearing file under `directory`.

    Returns (assessments, ignored, live_photo_movies, batch_stats),
    where `ignored` counts junk files needing no action
    ({'dot_underscore': n, 'ds_store': n}). Suspect assessments carry
    date proposals. Dot-underscore (AppleDouble) files, .DS_Store
    files, and Live Photo movies are counted but not classified:
    process-new already sweeps the first and third to backup, .DS_Store
    needs no action at all, and a Live Photo movie needs no decision
    of its own -- its fate follows its still. Lane counts therefore
    cover only files needing a decision.
    """
    now = now or datetime.now()
    filepaths = []
    ignored = {'dot_underscore': 0, 'ds_store': 0}
    for root, _dirs, files in os.walk(directory):
        for name in files:
            if name.startswith('._'):
                ignored['dot_underscore'] += 1
            elif name == '.DS_Store':
                ignored['ds_store'] += 1
            else:
                filepaths.append(os.path.join(root, name))

    live_photo_movies = helper.identify_live_photo_movies(filepaths)
    live_set = set(live_photo_movies)
    assessments = [_classify_one(fp, now) for fp in sorted(filepaths)
                   if fp not in live_set]

    _apply_copy_day_clusters(assessments)
    _apply_sequence_breaks(assessments)
    batch_stats = _apply_date_proposals(assessments)
    return assessments, ignored, live_photo_movies, batch_stats


def summarize(assessments, ignored=None, live_photo_movies=0,
              batch_stats=None, duplicate_groups=None):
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

    proposals = {}
    for confidence in ('high', 'medium', 'low', 'none'):
        members = [a for a in assessments if a.tier == TIER_SUSPECT
                   and (a.proposal_confidence or 'none') == confidence]
        proposals[confidence] = {
            'count': len(members),
            'examples': [
                {'filename': a.filename,
                 'proposed': (a.proposed_date.strftime('%Y-%m-%d')
                              if a.proposed_date else None),
                 'evidence': a.proposal_evidence}
                for a in members[:5]],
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
        'live_photo_movies': live_photo_movies,
        'dot_underscore': (ignored or {}).get('dot_underscore', 0),
        'ds_store': (ignored or {}).get('ds_store', 0),
        'duplicate_groups': len(duplicate_groups),
        'duplicate_files': sum(len(g) for g in duplicate_groups),
        'unsupported': [a.filename for a in assessments
                        if a.media_type == 'unsupported'],
        'proposals': proposals,
        'batch_stats': batch_stats or {'groups': 0, 'validated': 0},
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
        (assessments, ignored, live_photo_movies,
         batch_stats) = self.scan(now=now)
        summary = summarize(assessments, ignored,
                            live_photo_movies=len(live_photo_movies),
                            batch_stats=batch_stats)
        self._print_summary(summary)
        site = GallerySite(constants.REVIEW_DIR)
        page_path = site.add_page(
            self.CATEGORY, 'index', 'Backlog Preflight',
            self._sections(summary))
        proposals_path = site.add_page(
            self.CATEGORY, 'proposals', 'Proposed Dates',
            self._proposal_sections(assessments))
        print(f'Page: {page_path}')
        print(f'Proposals page: {proposals_path}')
        summary['page_path'] = page_path
        summary['proposals_page_path'] = proposals_path
        summary['assessments'] = assessments
        summary['live_photo_movie_paths'] = live_photo_movies
        return summary


    def _proposal_sections(self, assessments):
        """Full proposal list page sections: every suspect file grouped
        by confidence, with thumbnail, proposed date, and evidence.
        Review only -- no approval/apply machinery yet."""
        suspect = [a for a in assessments if a.tier == TIER_SUSPECT]
        groups = [
            ('high', 'High confidence — bulk-approve candidates'),
            ('medium', 'Medium confidence — review by session'),
            ('low', 'Low confidence / bound only — individual calls'),
            ('none', 'No proposal — needs session triage'),
        ]
        sections = []
        for confidence, heading in groups:
            members = [a for a in suspect
                       if (a.proposal_confidence or 'none') == confidence]
            members.sort(key=lambda a: (a.proposed_date or a.best_date
                                        or a.ctime, a.filename))
            items = []
            for a in members:
                if a.proposed_date:
                    label = (f"{a.proposed_date:%Y-%m-%d} · "
                             f"{confidence}")
                elif confidence == 'low':
                    label = 'bound only · low'
                else:
                    label = 'no proposal'
                details = []
                if a.proposal_evidence:
                    details.append(a.proposal_evidence)
                if (a.proposal_range_start and a.proposal_range_end
                        and a.proposal_range_start.date()
                        != a.proposal_range_end.date()):
                    details.append(
                        f"range {a.proposal_range_start:%Y-%m-%d} … "
                        f"{a.proposal_range_end:%Y-%m-%d}")
                details.append(
                    f"{a.metadata_form} · {', '.join(a.reasons)}")
                items.append({'filepath': a.filepath, 'label': label,
                              'details': details})
            note = (f'{len(members)} file(s). Proposals only — nothing '
                    f'is applied without approval.')
            sections.append({'heading': heading, 'note': note,
                             'items': items})
        return sections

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
        suspect = s['lanes']['needs-review']
        if suspect:
            props = s['proposals']
            print(f"Proposed dates for {suspect} needs-review file(s): "
                  f"{props['high']['count']} high, "
                  f"{props['medium']['count']} medium, "
                  f"{props['low']['count']} low, "
                  f"{props['none']['count']} no proposal "
                  f"(batch orderings validated: "
                  f"{s['batch_stats']['validated']}/"
                  f"{s['batch_stats']['groups']})")
            for confidence in ('high', 'medium', 'low'):
                for ex in props[confidence]['examples'][:3]:
                    when = ex['proposed'] or '—'
                    print(f"  [{confidence}] {ex['filename']}: {when} "
                          f"({ex['evidence']})")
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
        print(f"Live Photo movies: {s['live_photo_movies']} "
              f"(excluded above; removed to backup at ingest)")
        print(f"Dot-underscore files: {s['dot_underscore']} "
              f"(ignored)")
        print(f".DS_Store files: {s['ds_store']} (ignored)")
        print(f"Exact duplicates within backlog: {s['duplicate_groups']} "
              f"group(s), {s['duplicate_files']} file(s) (count only, no action)")
        if s['unsupported']:
            print('Unsupported files: ' + ', '.join(s['unsupported'][:10])
                  + (' …' if len(s['unsupported']) > 10 else ''))

    # ------------------------------------------------------------------
    # Dashboard page (same cards/bars idiom as the library health page)
    # ------------------------------------------------------------------

    @staticmethod
    def _pct(part, whole):
        return 100 * part / whole if whole else 0.0

    @classmethod
    def _pct_text(cls, part, whole):
        return f'{cls._pct(part, whole):.0f}%' if whole else '—'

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

    # -- Section 1: verdict + lanes ------------------------------------

    def _verdict_html(self, s):
        total = s['files']
        lanes = s['lanes']
        if not total and s['live_photo_movies']:
            verdict = (f'<p class="verdict">No files need a decision — '
                       f'only {s["live_photo_movies"]:,} Live Photo '
                       f'movie(s), removed to backup at ingest.</p>')
        elif not total:
            verdict = ('<p class="verdict">Backlog is empty — '
                       'nothing to triage.</p>')
        elif lanes['needs-review'] == 0 and lanes['problem'] == 0:
            verdict = (f'<p class="verdict">{total:,} file(s), '
                       f'<span class="v-good">all safe to ingest</span>'
                       f'.</p>')
        else:
            verdict = (
                f'<p class="verdict">{total:,} files · '
                f'<span class="v-good">{self._pct_text(lanes["safe"], total)} '
                f'safe to ingest</span> · '
                f'<span class="v-ok">{lanes["needs-review"]:,} need '
                f'review</span> · '
                f'<span class="v-low">{lanes["problem"]:,} '
                f'problem(s)</span></p>')
        tiers = s['tiers']
        sub = (f'<p class="verdict-sub">Read-only scan of '
               f'{html.escape(self.directory)} — nothing moved. '
               f'{tiers[TIER_TRUSTED]:,} trusted · '
               f'{tiers[TIER_PROBABLY_FINE]:,} probably-fine · '
               f'{tiers[TIER_SUSPECT]:,} suspect · '
               f'{tiers[TIER_PROBLEM]:,} problem. '
               f'{s["live_photo_movies"]:,} Live Photo movie(s) excluded '
               f'from counts — removed to backup at ingest.</p>')

        lane_defs = [
            ('safe', 'good', 'Safe lane',
             'Embedded capture date trusted — ready for ingest.'),
            ('needs-review', 'ok', 'Needs review',
             'Date not trusted — eyeball / assign a date before ingest.'),
            ('problem', 'low', 'Problem',
             'Corrupt, empty, or unsupported — fix or exclude first.'),
        ]
        segments = ''.join(
            f'<span class="lane-seg {level}" '
            f'style="width:{self._pct(lanes[lane], total):.1f}%" '
            f'title="{name}: {lanes[lane]:,}"></span>'
            for lane, level, name, _ in lane_defs if lanes[lane])
        stack = (f'<div class="lane-stack" role="img" '
                 f'aria-label="Lane proportions">{segments}</div>'
                 if total else '')
        legend = ''.join(
            f'<span><span class="dot {level}"></span>{name} '
            f'{lanes[lane]:,} ({self._pct_text(lanes[lane], total)})</span>'
            for lane, level, name, _ in lane_defs)
        cards = ''.join(
            f'<div class="lane-card {level}'
            f'{" empty" if not lanes[lane] else ""}">'
            f'<div class="lane-count">{lanes[lane]:,}</div>'
            f'<div class="lane-name">{name}'
            f'<span class="lane-pct">'
            f'{self._pct_text(lanes[lane], total)}</span></div>'
            f'<div class="lane-action">{action}</div></div>'
            for lane, level, name, action in lane_defs)
        strip = (
            f'<div class="context-strip">'
            f'<span><strong>{s["pictures"]:,}</strong> photos</span>'
            f'<span><strong>{s["videos"]:,}</strong> videos</span>'
            f'<span><strong>{_human_size(s["bytes"])}</strong> total</span>'
            f'<span><strong>{s["with_gps"]:,}/{s["media_files"]:,}</strong> '
            f'with GPS</span>'
            f'<span><strong>{s["live_photo_movies"]:,}</strong> '
            f'Live Photo movies (excluded)</span>'
            f'<span><strong>{s["duplicate_groups"]:,}</strong> '
            f'exact-duplicate group(s)</span></div>')
        return (verdict + sub + stack
                + f'<div class="lane-legend">{legend}</div>'
                + f'<div class="lane-cards">{cards}</div>' + strip)

    # -- Section 2: needs your attention --------------------------------

    def _attention_html(self, s):
        total = s['files']
        groups = [
            (TIER_PROBLEM, 'low',
             'Problems — cannot ingest as-is',
             'No problem files. Nothing corrupt, empty, or unsupported.'),
            (TIER_SUSPECT, 'ok',
             'Date not trusted — review before ingest',
             'No suspect dates. Every file carries a trustworthy '
             'capture date.'),
            (TIER_PROBABLY_FINE, 'muted',
             'Minor gaps — safe lane, for your awareness',
             'No minor metadata gaps flagged.'),
        ]
        parts = ['<p class="dash-sub">Ranked by count within each '
                 'group. Counts overlap — one file can carry several '
                 'flags.</p>']
        for tier, level, title, empty_text in groups:
            rows = [(code, entry) for code, entry in s['reasons'].items()
                    if REASON_TIERS.get(code) == tier]
            rows.sort(key=lambda item: -item[1]['count'])
            parts.append(
                f'<h3 class="attention-group-title {level}">{title}</h3>')
            if not rows:
                parts.append(f'<div class="empty-note"><strong>✓</strong> '
                             f'{empty_text}</div>')
                continue
            rendered = []
            for code, entry in rows:
                examples = ' · '.join(html.escape(e)
                                       for e in entry['examples'])
                rendered.append(
                    f'<div class="attention-row {level}">'
                    f'<div><div class="attention-count">'
                    f'{entry["count"]:,}</div>'
                    f'<div class="attention-share">'
                    f'{self._pct_text(entry["count"], total)} of files'
                    f'</div></div>'
                    f'<div><div class="attention-title">'
                    f'{html.escape(REASON_TITLES.get(code, code))}'
                    f'<span class="reason-code">{html.escape(code)}</span>'
                    f'</div>'
                    f'<div class="attention-desc">'
                    f'{html.escape(REASON_LABELS.get(code, code))}.</div>'
                    f'<div class="attention-action">'
                    f'{html.escape(REASON_ACTIONS.get(code, ""))}</div>'
                    f'<div class="examples" title="{examples}">'
                    f'e.g. {examples}</div>'
                    f'</div></div>')
            parts.append(f'<div class="attention-list">'
                         f'{"".join(rendered)}</div>')
        return ''.join(parts)


    # -- Section 2b: proposed dates --------------------------------------

    def _proposals_html(self, s):
        suspect = s['lanes']['needs-review']
        if not suspect:
            return ('<div class="empty-note"><strong>✓</strong> '
                    'No needs-review files, so no dates to propose.</div>')
        props = s['proposals']
        levels = {'high': 'good', 'medium': 'ok', 'low': 'muted',
                  'none': 'low'}
        labels = {'high': 'High confidence',
                  'medium': 'Medium confidence',
                  'low': 'Low confidence / bound only',
                  'none': 'No proposal'}
        cards = ''.join(
            f'<div class="lane-card {levels[c]}'
            f'{" empty" if not props[c]["count"] else ""}">'
            f'<div class="lane-count">{props[c]["count"]:,}</div>'
            f'<div class="lane-name">{labels[c]}'
            f'<span class="lane-pct">'
            f'{self._pct_text(props[c]["count"], suspect)}</span></div>'
            f'</div>'
            for c in ('high', 'medium', 'low', 'none'))
        rows = []
        for confidence in ('high', 'medium', 'low'):
            for ex in props[confidence]['examples'][:3]:
                when = ex['proposed'] or '—'
                evidence = html.escape(ex['evidence'] or '')
                rows.append(
                    f'<div class="proposal-row {levels[confidence]}">'
                    f'<span class="proposal-date">{when}</span>'
                    f'<span class="proposal-main">'
                    f'<span class="proposal-file">'
                    f'{html.escape(ex["filename"])}</span> '
                    f'<span class="proposal-evidence" '
                    f'title="{evidence}">{evidence}</span></span>'
                    f'<span class="proposal-chip">{confidence}</span>'
                    f'</div>')
        intro = ('<p class="dash-sub">Suggested capture dates for '
                 'needs-review files, from filename dates and trusted '
                 'neighbours in camera sequences / validated export '
                 'batches. Proposals only — nothing is applied without '
                 f'approval. Batch orderings validated as chronological: '
                 f'{s["batch_stats"]["validated"]}/'
                 f'{s["batch_stats"]["groups"]}. '
                 f'<a href="proposals.html">View all {suspect:,} '
                 f'proposals →</a></p>')
        examples = (f'<div class="proposal-list">{"".join(rows)}</div>'
                    if rows else '')
        return (intro + f'<div class="proposal-cards">{cards}</div>'
                + examples)

    # -- Section 3: metadata forms ---------------------------------------

    def _forms_html(self, s):
        total = s['files']
        form_levels = {FORM_FULL_CAPTURE: 'good', FORM_PARTIAL: 'ok',
                       FORM_STRIPPED: 'low', FORM_SAVE_TIME_STAMPED: 'low',
                       FORM_SCREENSHOT_LIKE: 'ok', FORM_UNKNOWN: 'low'}
        ordered = sorted(s['by_form'].items(),
                         key=lambda item: -item[1]['count'])
        cards = []
        for form, entry in ordered:
            split = ' · '.join(
                f'<span class="dot {level}"></span>{entry["lanes"][lane]:,} '
                f'{label}'
                for lane, level, label in
                (('safe', 'good', 'safe'),
                 ('needs-review', 'ok', 'review'),
                 ('problem', 'low', 'problem'))
                if entry['lanes'][lane]) or '—'
            examples = ' · '.join(html.escape(e) for e in entry['examples'])
            pct = self._pct(entry['count'], total)
            cards.append(
                f'<div class="form-card {form_levels[form]}'
                f'{" zero" if not entry["count"] else ""}">'
                f'<div class="form-card-head">'
                f'<span class="form-card-title">'
                f'{html.escape(FORM_TITLES[form])}</span>'
                f'<span class="form-card-count">{entry["count"]:,} · '
                f'{self._pct_text(entry["count"], total)}</span></div>'
                f'<span class="bar-label-code">{html.escape(form)}</span>'
                f'<span class="bar-track"><span class="bar-fill '
                f'{form_levels[form]}" style="width:{pct:.0f}%"></span>'
                f'</span>'
                f'<div class="form-card-desc">'
                f'{html.escape(FORM_DESCRIPTIONS[form])}</div>'
                f'<div class="form-card-split">{split}</div>'
                + (f'<div class="examples">e.g. {examples}</div>'
                   if examples else '')
                + '</div>')
        intro = ('<p class="dash-sub">The form each file\'s metadata '
                 'arrived in — not where it came from. Filename patterns '
                 '(e.g. WeChat mmexport) are evidence for the '
                 'save-time-stamped form, not a source claim. Dots show '
                 'how each form splits across lanes.</p>')
        return intro + f'<div class="form-grid">{"".join(cards)}</div>'

    # -- Section 4: context ----------------------------------------------

    def _context_html(self, s):
        cards = []
        if s['by_month']:
            peak = max(s['by_month'].values())
            bars = ''.join(
                self._bar_html(month, count, peak, level='',
                               value_text=f'{count:,}')
                for month, count in s['by_month'].items())
            cards.append(
                '<div class="context-card"><h3>By month '
                '(best-available date)</h3>'
                '<p class="dash-sub">Embedded date where present, else '
                'filename date, else copy-day ctime — suspect files '
                'may sit in the wrong month.</p>'
                f'<div class="bars">{bars}</div></div>')
        if s['by_ext']:
            peak = max(s['by_ext'].values())
            bars = ''.join(
                self._bar_html(ext, count, peak, level='',
                               value_text=f'{count:,}')
                for ext, count in s['by_ext'].items())
            cards.append(
                '<div class="context-card"><h3>By extension</h3>'
                f'<div class="bars">{bars}</div></div>')
        facts = [
            ('GPS embedded',
             f'{s["with_gps"]:,} / {s["media_files"]:,} media '
             f'({self._pct_text(s["with_gps"], s["media_files"])})'),
            ('Live Photo movies (excluded from counts)',
             f'{s["live_photo_movies"]:,} — removed to backup at ingest'),
            ('Exact duplicates in backlog',
             f'{s["duplicate_groups"]:,} group(s), '
             f'{s["duplicate_files"]:,} file(s) — count only'),
            ('Dot-underscore (AppleDouble, ignored)',
             f'{s["dot_underscore"]:,}'),
            ('.DS_Store (ignored)', f'{s["ds_store"]:,}'),
            ('Unsupported files', f'{len(s["unsupported"]):,}'),
            ('Total size', _human_size(s['bytes'])),
        ]
        fact_rows = ''.join(
            f'<div class="kv-row"><span class="kv-label">{label}</span>'
            f'<span class="kv-value">{value}</span></div>'
            for label, value in facts)
        cards.append('<div class="context-card"><h3>Other signals</h3>'
                     f'{fact_rows}</div>')
        return f'<div class="context-grid">{"".join(cards)}</div>'

    # -- Section 5: details (collapsible) ---------------------------------

    def _details_html(self, s):
        tiers = s['tiers']
        parts = [
            f'<p class="dash-sub">Scanned directory: '
            f'{html.escape(self.directory)} (read-only, nothing moved). '
            f'Tiers: {tiers[TIER_TRUSTED]:,} trusted · '
            f'{tiers[TIER_PROBABLY_FINE]:,} probably-fine · '
            f'{tiers[TIER_SUSPECT]:,} suspect · '
            f'{tiers[TIER_PROBLEM]:,} problem. Safe lane = trusted + '
            f'probably-fine; needs-review = suspect.</p>']
        if s['unsupported']:
            shown = s['unsupported'][:50]
            names = ' · '.join(html.escape(name) for name in shown)
            more = (f' … and {len(s["unsupported"]) - len(shown):,} more'
                    if len(s['unsupported']) > len(shown) else '')
            parts.append(
                f'<p class="dash-sub">Unsupported files '
                f'({len(s["unsupported"]):,}):</p>'
                f'<p class="filename-list">{names}{more}</p>')
        return ('<details class="dash-details">'
                '<summary>Scan details &amp; definitions</summary>'
                + ''.join(parts) + '</details>')

    def _sections(self, s):
        return [
            {'heading': 'Current state', 'note': '', 'items': [],
             'html': self._verdict_html(s)},
            {'heading': 'Needs your attention', 'note': '', 'items': [],
             'html': self._attention_html(s)},
            {'heading': 'Proposed dates', 'note': '', 'items': [],
             'html': self._proposals_html(s)},
            {'heading': 'Metadata forms', 'note': '', 'items': [],
             'html': self._forms_html(s)},
            {'heading': 'Context', 'note': '', 'items': [],
             'html': self._context_html(s)},
            {'heading': 'Details', 'note': '', 'items': [],
             'html': self._details_html(s)},
        ]
