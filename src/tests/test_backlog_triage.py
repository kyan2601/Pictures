import os
from datetime import datetime, timedelta

import exif
import pytest
from PIL import Image
from PIL.PngImagePlugin import PngInfo
from pillow_heif import register_heif_opener

from src.classes.workflows import BacklogTriage as bt
from src.classes.workflows.BacklogTriage import (
    BacklogTriage, FileAssessment, classify_directory,
    match_save_time_evidence, parse_filename_date, summarize)

NOW = datetime(2026, 12, 21, 12, 0, 0)


def _jpeg(path, color=(200, 100, 50), original=None, modified=None,
          make=None, model=None, gps=False):
    Image.new('RGB', (16, 16), color).save(path)
    if not any([original, modified, make, model, gps]):
        return path
    img = exif.Image(str(path))
    if original:
        img.datetime_original = original
    if modified:
        img.datetime = modified
    if make:
        img.make = make
    if model:
        img.model = model
    if gps:
        img.gps_latitude = (40.0, 42.0, 0.0)
        img.gps_latitude_ref = 'N'
        img.gps_longitude = (74.0, 0.0, 0.0)
        img.gps_longitude_ref = 'W'
    path.write_bytes(img.get_file())
    return path


def _classify(tmp_path):
    assessments, ignored, _live, _batch = classify_directory(
        str(tmp_path), now=NOW)
    return {a.filename: a for a in assessments}, ignored


class TestFilenameDate:
    @pytest.mark.parametrize('filename,expected', [
        ('Screenshot_20261001_120000.png', datetime(2026, 10, 1, 12)),
        ('Screenshot_20261001.png', datetime(2026, 10, 1)),
        ('IMG-20261001-WA0001.jpg', datetime(2026, 10, 1)),
        ('PXL_20261001_120000123.jpg', datetime(2026, 10, 1, 12)),
        ('20261001_120000.jpg', datetime(2026, 10, 1, 12)),
        ('IMG_1234.jpg', None),
        ('holiday.jpg', None),
    ])
    def test_patterns(self, filename, expected):
        assert parse_filename_date(filename) == expected


class TestTiers:
    def test_trusted_jpeg(self, tmp_path):
        _jpeg(tmp_path / 'IMG_1001.jpg', original='2026:10:05 14:30:00',
              modified='2026:10:05 14:30:05', make='Apple',
              model='iPhone 15', gps=True)
        by_name, _ = _classify(tmp_path)
        a = by_name['IMG_1001.jpg']
        assert a.tier == bt.TIER_TRUSTED
        assert a.lane == 'safe'
        assert a.reasons == []
        assert a.date_source == 'exif_original'
        assert a.embedded_date == datetime(2026, 10, 5, 14, 30)
        assert a.has_gps and a.camera == 'Apple iPhone 15'

    def test_probably_fine_missing_gps_and_camera(self, tmp_path):
        _jpeg(tmp_path / 'IMG_1002.jpg', original='2026:10:05 14:30:00')
        by_name, _ = _classify(tmp_path)
        a = by_name['IMG_1002.jpg']
        assert a.tier == bt.TIER_PROBABLY_FINE
        assert set(a.reasons) == {'no_camera_fingerprint', 'no_gps'}

    def test_no_embedded_date_is_suspect(self, tmp_path):
        _jpeg(tmp_path / 'IMG_1003.jpg')
        by_name, _ = _classify(tmp_path)
        a = by_name['IMG_1003.jpg']
        assert a.tier == bt.TIER_SUSPECT
        assert a.lane == 'needs-review'
        assert 'no_embedded_date' in a.reasons
        assert a.date_source == 'ctime'

    def test_png_screenshot_no_date(self, tmp_path):
        Image.new('RGB', (16, 16)).save(
            tmp_path / 'Screenshot_20261001_120000.png')
        by_name, _ = _classify(tmp_path)
        a = by_name['Screenshot_20261001_120000.png']
        assert a.tier == bt.TIER_SUSPECT
        assert {'no_embedded_date', 'png_no_date'} <= set(a.reasons)
        # Filename date is still the best available grouping date.
        assert a.best_date == datetime(2026, 10, 1, 12)
        assert a.date_source == 'filename'

    def test_png_text_chunk_date(self, tmp_path):
        info = PngInfo()
        info.add_text('Creation Time', '2026-10-01T10:00:00')
        Image.new('RGB', (16, 16)).save(tmp_path / 'export.png', pnginfo=info)
        by_name, _ = _classify(tmp_path)
        a = by_name['export.png']
        assert a.date_source == 'png_text'
        assert a.tier == bt.TIER_PROBABLY_FINE

    def test_heic_datetime_original_and_gps(self, tmp_path):
        register_heif_opener()
        ex = Image.Exif()
        ex[271] = 'Apple'
        ex[272] = 'iPhone 15'
        ex[306] = '2026:10:05 14:30:05'
        ex.get_ifd(0x8769)[36867] = '2026:10:05 14:30:00'
        gps = ex.get_ifd(0x8825)
        gps[1], gps[2] = 'N', (40.0, 42.0, 0.0)
        gps[3], gps[4] = 'W', (74.0, 0.0, 0.0)
        Image.new('RGB', (16, 16), (10, 120, 200)).save(
            tmp_path / 'IMG_1004.heic', exif=ex.tobytes())
        by_name, _ = _classify(tmp_path)
        a = by_name['IMG_1004.heic']
        assert a.tier == bt.TIER_TRUSTED
        assert a.embedded_date == datetime(2026, 10, 5, 14, 30)
        assert a.has_gps

    @pytest.mark.parametrize('original,reason', [
        ('2027:06:01 10:00:00', 'future_date'),
        ('1970:01:01 00:00:01', 'epoch_date'),
        ('2000:01:01 10:00:00', 'epoch_date'),
        ('2026:10:05 00:00:00', 'midnight_timestamp'),
    ])
    def test_implausible_dates_are_suspect(self, tmp_path, original, reason):
        _jpeg(tmp_path / 'IMG_1005.jpg', original=original,
              make='Apple', model='iPhone 15', gps=True)
        by_name, _ = _classify(tmp_path)
        a = by_name['IMG_1005.jpg']
        assert a.tier == bt.TIER_SUSPECT
        assert reason in a.reasons

    def test_filename_date_mismatch(self, tmp_path):
        _jpeg(tmp_path / 'IMG_20261001_120000.jpg',
              original='2026:09:01 12:00:00', make='Apple',
              model='iPhone 15', gps=True)
        by_name, _ = _classify(tmp_path)
        a = by_name['IMG_20261001_120000.jpg']
        assert a.tier == bt.TIER_SUSPECT
        assert 'filename_date_mismatch' in a.reasons

    def test_modified_only_and_gap(self, tmp_path):
        _jpeg(tmp_path / 'a.jpg', modified='2026:10:05 14:30:00',
              make='Apple', model='iPhone 15', gps=True)
        _jpeg(tmp_path / 'b.jpg', color=(1, 2, 3),
              original='2024:10:05 14:30:00', modified='2026:10:05 14:30:00',
              make='Apple', model='iPhone 15', gps=True)
        by_name, _ = _classify(tmp_path)
        assert by_name['a.jpg'].tier == bt.TIER_PROBABLY_FINE
        assert 'modified_date_only' in by_name['a.jpg'].reasons
        assert 'exif_modified_gap' in by_name['b.jpg'].reasons

    def test_capture_after_mtime(self, tmp_path):
        path = _jpeg(tmp_path / 'IMG_1006.jpg',
                     original='2026:10:05 14:30:00', make='Apple',
                     model='iPhone 15', gps=True)
        old = datetime(2026, 9, 1).timestamp()
        os.utime(path, (old, old))
        by_name, _ = _classify(tmp_path)
        assert 'capture_after_mtime' in by_name['IMG_1006.jpg'].reasons
        assert by_name['IMG_1006.jpg'].tier == bt.TIER_SUSPECT


class TestMetadataForms:
    """Forms describe how metadata arrived, not where a file came from."""

    def test_full_embedded_capture_form(self, tmp_path):
        _jpeg(tmp_path / 'IMG_1101.jpg', original='2026:10:05 14:30:00',
              make='Apple', model='iPhone 15', gps=True)
        by_name, _ = _classify(tmp_path)
        assert by_name['IMG_1101.jpg'].metadata_form == \
            bt.FORM_FULL_CAPTURE

    def test_partial_embedded_form(self, tmp_path):
        _jpeg(tmp_path / 'IMG_1102.jpg', original='2026:10:05 14:30:00')
        by_name, _ = _classify(tmp_path)
        a = by_name['IMG_1102.jpg']
        assert a.metadata_form == bt.FORM_PARTIAL
        assert a.lane == 'safe'

    def test_stripped_form(self, tmp_path):
        _jpeg(tmp_path / 'IMG_1103.jpg')
        by_name, _ = _classify(tmp_path)
        assert by_name['IMG_1103.jpg'].metadata_form == bt.FORM_STRIPPED

    def test_screenshot_like_forms(self, tmp_path):
        Image.new('RGB', (16, 16)).save(
            tmp_path / 'Screenshot_20261001_120000.png')
        Image.new('RGB', (100, 220)).save(tmp_path / 'tall.jpg')
        by_name, _ = _classify(tmp_path)
        assert by_name['Screenshot_20261001_120000.png'].metadata_form == \
            bt.FORM_SCREENSHOT_LIKE
        assert by_name['tall.jpg'].metadata_form == bt.FORM_SCREENSHOT_LIKE

    def test_unknown_form_for_problem_files(self, tmp_path):
        (tmp_path / 'broken.jpg').write_bytes(b'not a jpeg' * 10)
        (tmp_path / 'notes.txt').write_text('hello')
        by_name, _ = _classify(tmp_path)
        assert by_name['broken.jpg'].metadata_form == bt.FORM_UNKNOWN
        assert by_name['notes.txt'].metadata_form == bt.FORM_UNKNOWN

    def test_wechat_mmexport_epoch_is_save_time_not_capture(self, tmp_path):
        saved = datetime(2026, 12, 20, 15, 0, 0)
        epoch_ms = int(saved.timestamp() * 1000)
        _jpeg(tmp_path / f'mmexport{epoch_ms}.jpg')
        by_name, _ = _classify(tmp_path)
        a = by_name[f'mmexport{epoch_ms}.jpg']
        assert a.metadata_form == bt.FORM_SAVE_TIME_STAMPED
        assert a.form_evidence == 'wechat_mmexport'
        assert a.download_date == saved
        assert a.date_source == 'save_time'
        assert 'save_time_stamped' in a.reasons
        assert a.tier == bt.TIER_SUSPECT
        assert a.lane == 'needs-review'

    def test_wechat_name_never_safe_even_with_full_metadata(self, tmp_path):
        epoch_ms = int(datetime(2026, 12, 20, 15, 0, 0).timestamp() * 1000)
        _jpeg(tmp_path / f'mmexport{epoch_ms}.jpg',
              original='2026:12:20 15:00:00', make='Apple',
              model='iPhone 15', gps=True)
        by_name, _ = _classify(tmp_path)
        a = by_name[f'mmexport{epoch_ms}.jpg']
        assert a.metadata_form == bt.FORM_SAVE_TIME_STAMPED
        assert a.lane == 'needs-review'

    def test_wx_camera_and_micromsg_evidence(self, tmp_path):
        _jpeg(tmp_path / 'wx_camera_123456.jpg')
        subdir = tmp_path / 'microMsg'
        subdir.mkdir()
        _jpeg(subdir / 'photo.jpg', color=(1, 1, 1))
        by_name, _ = _classify(tmp_path)
        assert by_name['wx_camera_123456.jpg'].metadata_form == \
            bt.FORM_SAVE_TIME_STAMPED
        assert by_name['photo.jpg'].metadata_form == \
            bt.FORM_SAVE_TIME_STAMPED
        assert by_name['photo.jpg'].lane == 'needs-review'

    def test_generic_save_time_stamp(self, tmp_path):
        # Embedded date coincides with file save time, no camera/GPS:
        # a save-time stamp, not a capture time.
        path = _jpeg(tmp_path / 'saved.jpg',
                     original='2026:12:20 15:00:00')
        stamp = datetime(2026, 12, 20, 15, 0, 0).timestamp()
        os.utime(path, (stamp, stamp))
        by_name, _ = _classify(tmp_path)
        a = by_name['saved.jpg']
        assert 'save_time_stamped' in a.reasons
        assert a.metadata_form == bt.FORM_SAVE_TIME_STAMPED
        assert a.lane == 'needs-review'

    def test_match_save_time_evidence(self):
        pattern, download = match_save_time_evidence(
            '/new/mmexport1766000000000.jpg')
        assert pattern['name'] == 'wechat_mmexport'
        assert download == datetime.fromtimestamp(1766000000)
        assert match_save_time_evidence('/new/IMG_1234.jpg') == (None, None)


class TestProblems:
    def test_corrupt_zero_byte_and_unsupported(self, tmp_path):
        (tmp_path / 'broken.jpg').write_bytes(b'not a jpeg at all' * 10)
        (tmp_path / 'empty.jpg').write_bytes(b'')
        (tmp_path / 'notes.txt').write_text('hello')
        (tmp_path / 'anim.gif').write_bytes(b'GIF89a' + b'\x00' * 20)
        by_name, _ = _classify(tmp_path)
        assert by_name['broken.jpg'].tier == bt.TIER_PROBLEM
        assert 'unreadable' in by_name['broken.jpg'].reasons
        assert 'zero_byte' in by_name['empty.jpg'].reasons
        assert 'unsupported_extension' in by_name['notes.txt'].reasons
        assert 'unsupported_extension' in by_name['anim.gif'].reasons
        assert all(a.lane == 'problem' for a in by_name.values())

    def test_corrupt_video_does_not_crash_scan(self, tmp_path):
        (tmp_path / 'clip.mov').write_bytes(b'garbage' * 100)
        _jpeg(tmp_path / 'IMG_1007.jpg', original='2026:10:05 14:30:00')
        by_name, _ = _classify(tmp_path)
        assert by_name['clip.mov'].tier == bt.TIER_PROBLEM
        assert by_name['IMG_1007.jpg'].tier == bt.TIER_PROBABLY_FINE

    def test_dot_underscore_counted_not_classified(self, tmp_path):
        (tmp_path / '._IMG_1008.jpg').write_bytes(b'x' * 10)
        _jpeg(tmp_path / 'IMG_1008.jpg', original='2026:10:05 14:30:00')
        by_name, ignored = _classify(tmp_path)
        assert ignored == {'dot_underscore': 1, 'ds_store': 0}
        assert list(by_name) == ['IMG_1008.jpg']


class TestVideoTags:
    def test_mp4_creation_time(self, tmp_path, monkeypatch):
        (tmp_path / 'VID_1.mp4').write_bytes(b'\x00' * 100)
        monkeypatch.setattr(bt.ffmpeg, 'probe', lambda fp: {
            'streams': [{'codec_type': 'video', 'tags': {}}],
            'format': {'tags': {
                'creation_time': '2026-10-05T14:30:00.000000Z',
                'location': '+40.7-074.0/',
                'com.android.manufacturer': 'Google',
                'com.android.model': 'Pixel 8',
            }}})
        by_name, _ = _classify(tmp_path)
        a = by_name['VID_1.mp4']
        assert a.tier == bt.TIER_TRUSTED
        assert a.date_source == 'creation_time'
        assert a.has_gps and a.camera == 'Google Pixel 8'

    def test_m4v_quicktime_tags(self, tmp_path, monkeypatch):
        # M4V is an MP4-family container; Apple-written files carry
        # QuickTime tags instead of generic creation_time.
        (tmp_path / 'Imports - 96 of 283.m4v').write_bytes(b'\x00' * 100)
        monkeypatch.setattr(bt.ffmpeg, 'probe', lambda fp: {
            'streams': [{'codec_type': 'video', 'width': 1920,
                         'height': 1080, 'tags': {}}],
            'format': {'tags': {
                'com.apple.quicktime.creationdate':
                    '2026-10-05T14:30:00-0400',
                'com.apple.quicktime.location.ISO6709':
                    '+40.7128-074.0060+010.000/',
                'com.apple.quicktime.make': 'Apple',
                'com.apple.quicktime.model': 'iPhone 15',
            }}})
        by_name, _ = _classify(tmp_path)
        a = by_name['Imports - 96 of 283.m4v']
        assert a.media_type == 'video'
        assert a.tier == bt.TIER_TRUSTED
        assert a.date_source == 'quicktime'
        assert a.has_gps and a.camera == 'Apple iPhone 15'

    def test_m4v_without_embedded_date_is_suspect(self, tmp_path,
                                                  monkeypatch):
        (tmp_path / 'clip.m4v').write_bytes(b'\x00' * 100)
        monkeypatch.setattr(bt.ffmpeg, 'probe', lambda fp: {
            'streams': [{'codec_type': 'video', 'tags': {}}],
            'format': {'tags': {'major_brand': 'M4V '}}})
        by_name, _ = _classify(tmp_path)
        a = by_name['clip.m4v']
        assert a.tier == bt.TIER_SUSPECT
        assert 'no_embedded_date' in a.reasons

    def test_mov_without_creation_date_is_suspect(self, tmp_path, monkeypatch):
        (tmp_path / 'IMG_1009.mov').write_bytes(b'\x00' * 100)
        monkeypatch.setattr(bt.ffmpeg, 'probe', lambda fp: {
            'streams': [{'codec_type': 'video', 'tags': {}}],
            'format': {'tags': {}}})
        by_name, _ = _classify(tmp_path)
        a = by_name['IMG_1009.mov']
        assert a.tier == bt.TIER_SUSPECT
        assert 'no_embedded_date' in a.reasons


class TestBatchSignals:
    def _assessment(self, name, **kwargs):
        defaults = dict(filepath=f'/new/{name}', filename=name, ext='jpg',
                        media_type='picture', size_bytes=100)
        defaults.update(kwargs)
        return FileAssessment(**defaults)

    def test_copy_day_cluster(self):
        base = datetime(2026, 12, 20, 15, 0, 0)
        assessments = []
        for i in range(12):
            a = self._assessment(f'IMG_{2000 + i}.jpg',
                                 ctime=base + timedelta(seconds=i * 30))
            a.add_reason('no_embedded_date')
            assessments.append(a)
        lonely = self._assessment('IMG_3000.jpg',
                                  ctime=base - timedelta(days=3))
        lonely.add_reason('no_embedded_date')
        assessments.append(lonely)
        bt._apply_copy_day_clusters(assessments)
        assert all('copy_day_cluster' in a.reasons for a in assessments[:12])
        assert 'copy_day_cluster' not in lonely.reasons

    def test_sequence_break(self, tmp_path):
        _jpeg(tmp_path / 'IMG_4001.jpg', original='2026:10:01 10:00:00',
              make='Apple', model='iPhone 15', gps=True)
        _jpeg(tmp_path / 'IMG_4002.jpg', color=(9, 9, 9),
              original='2026:11:20 10:00:00', make='Apple',
              model='iPhone 15', gps=True)
        _jpeg(tmp_path / 'IMG_4003.jpg', color=(5, 5, 5),
              original='2026:10:02 10:00:00', make='Apple',
              model='iPhone 15', gps=True)
        by_name, _ = _classify(tmp_path)
        assert 'sequence_break' in by_name['IMG_4002.jpg'].reasons
        assert by_name['IMG_4002.jpg'].tier == bt.TIER_PROBABLY_FINE
        assert 'sequence_break' not in by_name['IMG_4001.jpg'].reasons
        assert 'sequence_break' not in by_name['IMG_4003.jpg'].reasons


class TestSummaryAndReport:
    def _seed_backlog(self, directory):
        directory.mkdir(parents=True, exist_ok=True)
        _jpeg(directory / 'IMG_5001.jpg', original='2026:10:05 14:30:00',
              modified='2026:10:05 14:30:05', make='Apple',
              model='iPhone 15', gps=True)
        _jpeg(directory / 'IMG_5002.jpg', color=(3, 3, 3))  # no EXIF
        Image.new('RGB', (16, 16)).save(
            directory / 'Screenshot_20261101_090000.png')
        dup = _jpeg(directory / 'IMG_5003.jpg', color=(7, 7, 7),
                    original='2026:11:02 10:00:00', make='Apple',
                    model='iPhone 15', gps=True)
        (directory / 'IMG_5004.jpg').write_bytes(dup.read_bytes())
        (directory / 'IMG_5001.mov').write_bytes(b'garbage' * 50)
        (directory / '._IMG_5001.jpg').write_bytes(b'x' * 10)
        (directory / 'readme.txt').write_text('hi')
        (directory / '.DS_Store').write_bytes(b'\x00' * 100)
        return directory

    def test_summary_counts(self, tmp_path):
        backlog = self._seed_backlog(tmp_path / 'new')
        assessments, ignored, live, _batch = classify_directory(
            str(backlog), now=NOW)
        s = summarize(assessments, ignored,
                      live_photo_movies=len(live))
        # The IMG_5001.mov Live Photo movie is excluded from every
        # decision count (even though it is corrupt): lanes cover only
        # files needing a decision.
        assert s['files'] == 6
        assert s['pictures'] == 5 and s['videos'] == 0
        assert s['lanes']['safe'] == 3          # 5001 + duplicate pair
        assert s['lanes']['needs-review'] == 2  # no-EXIF + screenshot
        assert s['lanes']['problem'] == 1       # txt only
        assert s['live_photo_movies'] == 1
        assert [os.path.basename(fp) for fp in live] == ['IMG_5001.mov']
        assert s['dot_underscore'] == 1
        assert s['ds_store'] == 1  # ignored, not a problem file
        assert s['duplicate_groups'] == 1 and s['duplicate_files'] == 2
        assert s['unsupported'] == ['readme.txt']
        assert s['by_month']['2026-10'] == 1
        assert s['by_month']['2026-11'] == 3
        assert s['reasons']['no_embedded_date']['count'] == 2
        assert s['with_gps'] == 3
        # Metadata-form distribution: duplicate pair + 5001 are full
        # capture form, no-EXIF is stripped, PNG is screenshot-like,
        # unsupported is unknown form.
        assert s['by_form'][bt.FORM_FULL_CAPTURE]['count'] == 3
        assert s['by_form'][bt.FORM_STRIPPED]['count'] == 1
        assert s['by_form'][bt.FORM_SCREENSHOT_LIKE]['count'] == 1
        assert s['by_form'][bt.FORM_UNKNOWN]['count'] == 1
        assert s['by_form'][bt.FORM_SAVE_TIME_STAMPED]['count'] == 0
        assert s['by_form'][bt.FORM_FULL_CAPTURE]['lanes']['safe'] == 3

    def test_report_builds_page_and_moves_nothing(self, tmp_root, capsys):
        backlog = self._seed_backlog(tmp_root / 'new')
        before = sorted(p.name for p in backlog.iterdir())
        summary = BacklogTriage(directory=str(backlog)).report(now=NOW)
        assert sorted(p.name for p in backlog.iterdir()) == before
        page = tmp_root / 'review' / 'backlog' / 'index.html'
        assert summary['page_path'] == str(page)
        page_html = page.read_text()
        assert 'Backlog Preflight' in page_html
        assert 'Safe lane' in page_html
        assert 'no_embedded_date' in page_html
        assert 'Metadata forms' in page_html
        assert 'full_embedded_capture' in page_html
        index_html = (tmp_root / 'review' / 'index.html').read_text()
        assert 'Backlog' in index_html
        out = capsys.readouterr().out
        assert 'needs-review (suspect)' in out
        assert 'Live Photo movies: 1 (excluded above' in out
        assert 'Live Photo movies (excluded)' in page_html
        assert 'Metadata forms' in out
        assert 'full_embedded_capture: 3' in out

    def test_orphan_mov_counts_as_video(self, tmp_path):
        # A .mov with no matching still is a real clip, not a Live
        # Photo movie: it stays in the decision counts.
        backlog = tmp_path / 'new'
        backlog.mkdir()
        (backlog / 'clip.mov').write_bytes(b'garbage' * 50)
        assessments, _dot, live, _batch = classify_directory(
            str(backlog), now=NOW)
        assert live == []
        assert [a.filename for a in assessments] == ['clip.mov']

    def test_only_live_photo_movies(self, tmp_root):
        backlog = tmp_root / 'new'
        backlog.mkdir()
        _jpeg(backlog / 'IMG_6001.jpg', original='2026:11:02 10:00:00',
              make='Apple', model='iPhone 15', gps=True)
        (backlog / 'IMG_6001.mov').write_bytes(b'garbage' * 50)
        summary = BacklogTriage(directory=str(backlog)).report(now=NOW)
        assert summary['files'] == 1
        assert summary['live_photo_movies'] == 1
        assert summary['lanes']['safe'] == 1

    def test_report_builds_proposals_page(self, tmp_root, capsys):
        backlog = self._seed_backlog(tmp_root / 'new')
        summary = BacklogTriage(directory=str(backlog)).report(now=NOW)
        proposals = tmp_root / 'review' / 'backlog' / 'proposals.html'
        assert summary['proposals_page_path'] == str(proposals)
        page_html = proposals.read_text()
        assert 'Proposed Dates' in page_html
        assert 'High confidence' in page_html
        assert 'No proposal' in page_html
        # Every suspect file appears on the full list.
        for name in ('IMG_5002.jpg', 'Screenshot_20261101_090000.png'):
            assert name in page_html
        # Dashboard links to it.
        dashboard = (tmp_root / 'review' / 'backlog'
                     / 'index.html').read_text()
        assert 'proposals.html' in dashboard
        assert 'Proposals page:' in capsys.readouterr().out

    def test_report_missing_directory(self, tmp_root, capsys):
        assert BacklogTriage(
            directory=str(tmp_root / 'nope')).report(now=NOW) is None
        assert 'does not exist' in capsys.readouterr().out

    def test_empty_backlog(self, tmp_root):
        backlog = tmp_root / 'new'
        backlog.mkdir()
        summary = BacklogTriage(directory=str(backlog)).report(now=NOW)
        assert summary['files'] == 0
        assert os.path.exists(summary['page_path'])


def _summary(**overrides):
    """Fabricated summarize() dict for rendering tests."""
    s = {
        'files': 1240, 'pictures': 1180, 'videos': 60,
        'bytes': 5_000_000_000,
        'tiers': {'trusted': 900, 'probably-fine': 68,
                  'suspect': 260, 'problem': 12},
        'lanes': {'safe': 968, 'needs-review': 260, 'problem': 12},
        'reasons': {
            'no_embedded_date': {'count': 200,
                                 'examples': ['IMG_0001.jpg']},
            'save_time_stamped': {'count': 80,
                                  'examples': ['mmexport1766000000000.jpg']},
            'unreadable': {'count': 12, 'examples': ['broken.mov']},
            'no_gps': {'count': 300, 'examples': ['IMG_0002.jpg']},
        },
        'by_form': {
            form: {'count': 0, 'examples': [],
                   'lanes': {'safe': 0, 'needs-review': 0, 'problem': 0}}
            for form in bt.FORMS},
        'by_month': {'2026-10': 500, '2026-11': 740},
        'by_ext': {'jpg': 1000, 'heic': 180, 'mov': 60},
        'with_gps': 800, 'media_files': 1240,
        'live_photo_movies': 30, 'dot_underscore': 4, 'ds_store': 2,
        'duplicate_groups': 3, 'duplicate_files': 6,
        'unsupported': ['notes.txt'],
        'proposals': {
            'high': {'count': 120, 'examples': [
                {'filename': 'IMG_4501.jpg', 'proposed': '2026-07-14',
                 'evidence': 'bracketed in IMG sequence'}]},
            'medium': {'count': 80, 'examples': []},
            'low': {'count': 40, 'examples': []},
            'none': {'count': 20, 'examples': []},
        },
        'batch_stats': {'groups': 3, 'validated': 2},
    }
    s['by_form'][bt.FORM_FULL_CAPTURE] = {
        'count': 900, 'examples': ['IMG_5001.jpg'],
        'lanes': {'safe': 900, 'needs-review': 0, 'problem': 0}}
    s['by_form'][bt.FORM_STRIPPED] = {
        'count': 200, 'examples': ['IMG_0001.jpg'],
        'lanes': {'safe': 0, 'needs-review': 200, 'problem': 0}}
    s.update(overrides)
    return s


def _page_html(summary):
    sections = BacklogTriage(directory='new')._sections(summary)
    return '\n'.join(sec['html'] for sec in sections), sections


class TestDashboardRendering:
    def test_section_hierarchy_order(self):
        _, sections = _page_html(_summary())
        assert [sec['heading'] for sec in sections] == [
            'Current state', 'Needs your attention', 'Proposed dates',
            'Metadata forms',
            'Context', 'Details']

    def test_verdict_band_and_lane_cards(self):
        page, _ = _page_html(_summary())
        assert '1,240 files' in page
        assert '78% safe to ingest' in page
        assert '260 need review' in page
        assert 'lane-stack' in page
        assert page.count('lane-seg') == 3
        assert 'Safe lane' in page and 'ready for ingest' in page
        assert 'Date not trusted' in page
        assert 'Corrupt, empty, or unsupported' in page

    def test_attention_groups_severity_and_actions(self):
        page, _ = _page_html(_summary())
        # Problem group renders before suspect, minor gaps last,
        # regardless of raw counts (no_gps=300 is biggest).
        assert page.index('Problems — cannot ingest') < \
            page.index('Date not trusted — review') < \
            page.index('Minor gaps')
        assert 'Unreadable / corrupt files' in page
        assert 'unreadable' in page  # machine-readable code kept
        assert 'assign a date' in page  # plain-English next action
        assert 'Counts overlap' in page

    def test_attention_empty_states_are_calm_not_omitted(self):
        page, _ = _page_html(_summary(reasons={}))
        assert 'No problem files' in page
        assert 'No suspect dates' in page
        assert 'No minor metadata gaps' in page

    def test_forms_show_all_six_with_lane_split(self):
        page, _ = _page_html(_summary())
        for form in bt.FORMS:
            assert form in page
        assert 'Full capture metadata' in page
        assert '900 safe' in page
        assert '200 review' in page
        assert 'not where it came from' in page

    def test_context_and_collapsible_details(self):
        page, _ = _page_html(_summary())
        assert 'By month' in page and '2026-11' in page
        assert 'By extension' in page
        assert 'GPS embedded' in page
        assert '<details' in page
        assert 'notes.txt' in page

    def test_empty_backlog_verdict(self):
        empty = _summary(
            files=0, pictures=0, videos=0, bytes=0,
            tiers={'trusted': 0, 'probably-fine': 0,
                   'suspect': 0, 'problem': 0},
            lanes={'safe': 0, 'needs-review': 0, 'problem': 0},
            reasons={}, by_month={}, by_ext={}, with_gps=0,
            media_files=0, live_photo_movies=0, dot_underscore=0,
            ds_store=0,
            duplicate_groups=0, duplicate_files=0, unsupported=[])
        for entry in empty['by_form'].values():
            entry['count'] = 0
            entry['examples'] = []
            entry['lanes'] = {'safe': 0, 'needs-review': 0, 'problem': 0}
        page, _ = _page_html(empty)
        assert 'Backlog is empty' in page
        assert 'lane-stack' not in page

    def test_all_safe_verdict(self):
        page, _ = _page_html(_summary(
            lanes={'safe': 1240, 'needs-review': 0, 'problem': 0},
            reasons={}))
        assert 'all safe to ingest' in page

    def test_example_filenames_are_escaped(self):
        s = _summary()
        s['reasons']['unreadable']['examples'] = ['<script>x</script>.mov']
        page, _ = _page_html(s)
        assert '<script>x</script>' not in page
        assert '&lt;script&gt;' in page


class TestDateProposals:
    def test_sequence_bracket_high_confidence(self, tmp_path):
        _jpeg(tmp_path / 'IMG_4500.jpg', original='2026:07:14 10:00:00',
              make='Apple', model='iPhone 15', gps=True)
        _jpeg(tmp_path / 'IMG_4501.jpg')  # stripped
        _jpeg(tmp_path / 'IMG_4502.jpg', original='2026:07:14 10:04:00',
              make='Apple', model='iPhone 15', gps=True)
        by_name, _ = _classify(tmp_path)
        a = by_name['IMG_4501.jpg']
        assert a.proposal_confidence == 'high'
        # Nearest-anchor estimator (LOO-chosen): fraction 0.5 -> prev.
        assert a.proposed_date == datetime(2026, 7, 14, 10, 0)
        assert 'IMG sequence' in a.proposal_evidence

    def test_batch_bracket_validated_monotonic(self, tmp_path):
        for n, day in [(1, 1), (2, 2), (4, 4), (5, 5)]:
            _jpeg(tmp_path / f'Imports - {n} of 5.jpg',
                  original=f'2026:07:{day:02d} 10:00:00',
                  make='Apple', model='iPhone 15', gps=True)
        _jpeg(tmp_path / 'Imports - 3 of 5.jpg')  # stripped
        by_name, _ = _classify(tmp_path)
        a = by_name['Imports - 3 of 5.jpg']
        assert a.proposal_confidence == 'medium'  # 2-day bracket
        assert a.proposed_date == datetime(2026, 7, 2, 10, 0)
        assert 'batch' in a.proposal_evidence

    def test_save_time_bracket_proposal_downgraded(self):
        # Save-time-stamped suspect in a tight bracket: high -> medium,
        # because batch position may reflect save order (spot-check
        # 2026-12-28 found WeChat clusters a day off).
        def anchor(n, day):
            return FileAssessment(
                filepath=f'/x/Imports - {n} of 5.jpg',
                filename=f'Imports - {n} of 5.jpg', ext='jpg',
                media_type='picture', size_bytes=1, tier='trusted',
                embedded_date=datetime(2026, 7, day, 10),
                date_source='exif_original',
                best_date=datetime(2026, 7, day, 10))
        suspect = FileAssessment(
            filepath='/x/Imports - 3 of 5.jpg',
            filename='Imports - 3 of 5.jpg', ext='jpg',
            media_type='picture', size_bytes=1, tier='suspect',
            reasons=['save_time_stamped'])
        assessments = [anchor(1, 1), anchor(2, 2), suspect,
                       anchor(4, 2), anchor(5, 3)]
        bt._apply_date_proposals(assessments)
        assert suspect.proposal_confidence == 'medium'
        assert 'downgraded' in suspect.proposal_evidence

    def test_batch_not_monotonic_not_trusted(self, tmp_path):
        # Anchors run backwards: ordering is not chronological, so no
        # batch proposal may be made from it.
        for n, day in [(1, 20), (2, 15), (4, 5), (5, 1)]:
            _jpeg(tmp_path / f'Imports - {n} of 5.jpg',
                  original=f'2026:07:{day:02d} 10:00:00',
                  make='Apple', model='iPhone 15', gps=True)
        _jpeg(tmp_path / 'Imports - 3 of 5.jpg')
        by_name, _ = _classify(tmp_path)
        assert by_name['Imports - 3 of 5.jpg'].proposed_date is None

    def test_filename_date_proposal(self, tmp_path):
        Image.new('RGB', (16, 16)).save(
            tmp_path / 'Screenshot_20261101_090000.png')
        by_name, _ = _classify(tmp_path)
        a = by_name['Screenshot_20261101_090000.png']
        assert a.proposal_confidence == 'high'
        assert a.proposed_date == datetime(2026, 11, 1, 9, 0)

    def test_save_date_is_upper_bound_only(self, tmp_path):
        _jpeg(tmp_path / 'mmexport1766000000000.jpg')
        by_name, _ = _classify(tmp_path)
        a = by_name['mmexport1766000000000.jpg']
        assert a.proposal_confidence == 'low'
        assert a.proposed_date is None
        assert a.proposal_range_end is not None
        assert 'upper bound' in a.proposal_evidence

    def test_safe_files_get_no_proposal(self, tmp_path):
        _jpeg(tmp_path / 'IMG_4500.jpg', original='2026:07:14 10:00:00',
              make='Apple', model='iPhone 15', gps=True)
        by_name, _ = _classify(tmp_path)
        assert by_name['IMG_4500.jpg'].proposed_date is None
        assert by_name['IMG_4500.jpg'].proposal_confidence is None
