"""Location derivation at extraction time: newly ingested files with GPS
get location_city/location_country immediately; metadata-load is untouched
(the enrich command remains the missing-only backfill for existing rows).
"""

from datetime import datetime

import pandas as pd

from src.classes.entities import MediaEntry as ME
from src.classes.entities.MediaEntry import MediaEntry
from src.tests.conftest import seed_media


class _FakeEntry(MediaEntry):
    """Extraction stub: sets dimensions and the given GPS coordinates."""

    def __init__(self, filepath, latitude=None, longitude=None):
        self._gps = (latitude, longitude)
        super().__init__(filepath)

    def _extract_metadata(self):
        self.dt = datetime(2026, 1, 1, 12, 0)
        self.width, self.height = 100, 80
        self.latitude, self.longitude = self._gps


def _new_path(tmp_root, name='photo.jpg'):
    path = tmp_root / 'new' / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'x')
    return str(path)


def test_extraction_with_gps_fills_location(tmp_root, monkeypatch):
    monkeypatch.setattr(
        ME, 'reverse_geocode_one',
        lambda lat, lon: ('Testville', 'Testland'))

    entry = _FakeEntry(_new_path(tmp_root), 40.7128, -74.0060)

    assert entry.location_city == 'Testville'
    assert entry.location_country == 'Testland'


def test_extraction_without_gps_leaves_location_empty(tmp_root, monkeypatch):
    def boom(lat, lon):
        raise AssertionError('geocoder must not run without GPS')

    monkeypatch.setattr(ME, 'reverse_geocode_one', boom)

    entry = _FakeEntry(_new_path(tmp_root))

    assert pd.isna(entry.location_city)
    assert pd.isna(entry.location_country)


def test_geocoder_failure_is_fail_soft(tmp_root, monkeypatch):
    def boom(lat, lon):
        raise RuntimeError('geocoder unavailable')

    monkeypatch.setattr(ME, 'reverse_geocode_one', boom)

    entry = _FakeEntry(_new_path(tmp_root), 40.7128, -74.0060)

    assert entry.location_city is None
    assert entry.location_country is None
    # Extraction otherwise completed normally.
    assert (entry.width, entry.height) == (100, 80)


def test_metadata_load_branch_does_not_derive(tmp_root, monkeypatch):
    """Existing library rows load as-is; backfilling them is the enrich
    command's job, not a side effect of constructing an entry."""
    def boom(lat, lon):
        raise AssertionError('geocoder must not run on metadata load')

    monkeypatch.setattr(ME, 'reverse_geocode_one', boom)
    files = seed_media(tmp_root, 2024, 5, [
        ('240501001.jpg', datetime(2024, 5, 1, 10, 0)),
    ])

    entry = _FakeEntry(files['240501001.jpg'], 40.7128, -74.0060)

    assert pd.isna(entry.location_city)
    assert pd.isna(entry.location_country)
