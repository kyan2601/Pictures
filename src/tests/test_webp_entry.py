"""WebP support: entry extraction + triage classification."""
from datetime import datetime

from PIL import Image

from src import constants, helper
from src.classes.entities.WebPPictureEntry import WebPPictureEntry
from src.classes.workflows.BacklogTriage import classify_directory

NOW = datetime(2026, 12, 28, 12, 0, 0)
XMP = (b'<x:xmpmeta xmlns:x="adobe:ns:meta/">'
       b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
       b'<rdf:Description xmlns:exif="http://ns.adobe.com/exif/1.0/" '
       b'exif:DateTimeOriginal="2026-09-01T08:00:00"/>'
       b'</rdf:RDF></x:xmpmeta>')


def _webp(path, exif=False, xmp=False):
    img = Image.new('RGB', (320, 240), (200, 100, 50))
    kwargs = {}
    if exif:
        ex = Image.Exif()
        ex[36867] = '2026:10:05 14:30:00'
        ex[271] = 'Apple'
        ex[272] = 'iPhone 15'
        kwargs['exif'] = ex.tobytes()
    if xmp:
        kwargs['xmp'] = XMP
    img.save(path, **kwargs)
    return path


def _entry(path):
    entry = WebPPictureEntry.__new__(WebPPictureEntry)
    entry.filepath = str(path)
    entry._extract_metadata()
    return entry


def test_webp_is_known_picture_extension():
    assert constants.PictureExtension.WEBP.value == 'webp'
    assert 'webp' in constants.MEDIA_EXTENSIONS


def test_entry_reads_exif_date(tmp_path):
    entry = _entry(_webp(tmp_path / 'a.webp', exif=True))
    assert entry.dt == datetime(2026, 10, 5, 14, 30)
    assert (entry.width, entry.height) == (320, 240)
    assert entry.phash and entry.dhash


def test_entry_reads_xmp_date(tmp_path):
    entry = _entry(_webp(tmp_path / 'a.webp', xmp=True))
    assert entry.dt == datetime(2026, 9, 1, 8, 0)


def test_entry_stripped_falls_back_to_ctime(tmp_path):
    entry = _entry(_webp(tmp_path / 'a.webp'))
    assert entry.dt is not None
    assert entry.latitude is None


def test_parse_xmp_datetime_variants():
    assert helper.parse_xmp_datetime(XMP) == datetime(2026, 9, 1, 8, 0)
    assert helper.parse_xmp_datetime(b'') is None
    assert helper.parse_xmp_datetime(None) is None
    assert helper.parse_xmp_datetime(b'no dates here') is None


def test_triage_classifies_webp(tmp_path):
    _webp(tmp_path / 'withexif.webp', exif=True)
    _webp(tmp_path / 'xmponly.webp', xmp=True)
    _webp(tmp_path / 'stripped.webp')
    assessments, _ignored, _live, _batch = classify_directory(str(tmp_path), now=NOW)
    by_name = {a.filename: a for a in assessments}
    assert by_name['withexif.webp'].media_type == 'picture'
    assert by_name['withexif.webp'].tier == 'probably-fine'  # no GPS
    assert by_name['withexif.webp'].date_source == 'exif_original'
    assert by_name['xmponly.webp'].date_source == 'xmp'
    assert by_name['stripped.webp'].tier == 'suspect'
    assert 'no_embedded_date' in by_name['stripped.webp'].reasons
    assert by_name['stripped.webp'].metadata_form == 'stripped'
