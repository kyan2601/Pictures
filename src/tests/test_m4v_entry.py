"""M4V support: factory routing + MP4-family tag fallbacks."""
from datetime import datetime

from src import constants
from src.classes.entities import MP4VideoEntry as mp4_module
from src.classes.entities.M4VVideoEntry import M4VVideoEntry


def _entry(monkeypatch, tmp_path, tags):
    filepath = tmp_path / 'clip.m4v'
    filepath.write_bytes(b'\x00' * 100)
    monkeypatch.setattr(mp4_module.ffmpeg, 'probe', lambda fp: {
        'streams': [{'codec_type': 'video', 'width': 1920,
                     'height': 1080}],
        'format': {'duration': '12.5', 'tags': tags}})
    entry = M4VVideoEntry.__new__(M4VVideoEntry)
    entry.filepath = str(filepath)
    entry._extract_metadata()
    return entry


def test_m4v_is_known_video_extension():
    assert constants.VideoExtension.M4V.value == 'm4v'
    assert 'm4v' in constants.MEDIA_EXTENSIONS


def test_m4v_generic_creation_time(monkeypatch, tmp_path):
    entry = _entry(monkeypatch, tmp_path, {
        'creation_time': '2026-10-05T14:30:00.000000Z',
        'location': '+40.7128-074.0060/'})
    assert entry.dt == datetime(2026, 10, 5, 14, 30)
    assert (entry.width, entry.height) == (1920, 1080)
    assert entry.latitude == 40.7128 and entry.longitude == -74.006


def test_m4v_quicktime_tags_win(monkeypatch, tmp_path):
    entry = _entry(monkeypatch, tmp_path, {
        'creation_time': '2026-10-06T00:00:00.000000Z',
        'com.apple.quicktime.creationdate': '2026-10-05T14:30:00-0400',
        'com.apple.quicktime.location.ISO6709':
            '+40.7128-074.0060+010.000/'})
    assert entry.dt == datetime(2026, 10, 5, 14, 30)
    assert entry.latitude == 40.7128


def test_m4v_no_tags_falls_back_to_ctime(monkeypatch, tmp_path):
    entry = _entry(monkeypatch, tmp_path, {'major_brand': 'M4V '})
    assert entry.dt is not None  # ctime fallback, same as mp4/mov
    assert entry.latitude is None
