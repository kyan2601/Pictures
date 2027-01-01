"""Shared offline reverse-geocoding helpers.

Uses the `reverse_geocoder` package (kd-tree over GeoNames populated
places, no network) plus `pycountry` for ISO country codes -> names.

Always query with mode=1 (single-threaded): the default mode=2 spawns a
multiprocessing pool per call, which costs ~0.2s even for one coordinate.
Mode=1 loads the dataset once (~0.8s on first call in a process) and then
answers single-coordinate lookups in well under a millisecond, which is
what makes per-file derivation at extraction time practical.
"""

from functools import lru_cache

import pycountry
import reverse_geocoder as rg


def country_name(country_code):
    try:
        return pycountry.countries.get(alpha_2=country_code).name
    except (AttributeError, LookupError):
        return country_code


def reverse_geocode(coords):
    """coords: list of (lat, lon). Returns list of (city, country) tuples."""
    return [(hit['name'], country_name(hit['cc']))
            for hit in rg.search(coords, mode=1, verbose=False)]


@lru_cache(maxsize=4096)
def reverse_geocode_one(latitude, longitude):
    """Single-coordinate lookup, cached by exact coordinate pair.

    Returns (city, country). Raises on geocoder failure; callers that
    must not block (extraction) catch and leave location empty.
    """
    return reverse_geocode([(latitude, longitude)])[0]
