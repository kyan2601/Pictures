import shutil
from abc import ABC, abstractmethod

from src import constants, helper
from src.classes.entities.MetadataFile import MetadataFile
from src.location_geocoding import reverse_geocode_one


class MediaEntry(ABC):

    def __init__(self, filepath):
        self.filepath = filepath
        self.dt = None
        self.metadata_file: MetadataFile | None = None
        # Initialize all metadata fields to None
        self.width = None
        self.height = None
        self.latitude = None
        self.longitude = None
        self.location_city = None
        self.location_country = None
        self.altitude = None
        self.orientation = None
        self.title = None
        self.tags = None
        self.people = None
        self.comments = None
        self.event_id = None
        self.is_highlight = 0
        self.phash = None
        self.dhash = None

        self.media_type = None
        self.ext = None

        self.load()

    def _get_metadata_file(self):
        folder_year = helper.get_year_from_filepath(self.filepath)
        self.metadata_file = MetadataFile.get_instance(folder_year)

    def _metadata_exists(self):
        return self.metadata_file.has_media_metadata(self.filepath)

    def _load_metadata(self):
        metadata = self.metadata_file.get_media_metadata(self.filepath)
        for k, v in metadata.items():
            if k not in ['filepath']:
                setattr(self, k, v)

    @abstractmethod
    def _extract_metadata(self):
        pass

    def _ensure_dimensions(self):
        # Invariant: width/height are never None after load. The file
        # itself always knows its dimensions, so a gap here is an
        # extraction bug, not missing data. PictureEntry/VideoEntry
        # implement the fill; other entry types leave it a no-op.
        pass

    def _derive_location(self):
        # Best-effort: newly extracted files with GPS get city/country
        # immediately, so ingest needs no separate enrich step. Unlike
        # dimensions this is not an invariant -- no GPS legitimately
        # means no location -- and a geocoder failure must never block
        # ingest. The location enrich command remains the missing-only
        # backfill/repair path for anything left empty here.
        if self.location_city or self.latitude is None \
                or self.longitude is None:
            return
        try:
            city, country = reverse_geocode_one(
                float(self.latitude), float(self.longitude))
        except Exception:
            return
        self.location_city = city
        self.location_country = country

    def load(self):
        if not helper.is_new_media(self.filepath):
            self._get_metadata_file()

        if self.metadata_file and self._metadata_exists():
            self._load_metadata()
        else:
            self._extract_metadata()
            if self.width is None or self.height is None:
                self._ensure_dimensions()
            self._derive_location()

    def move(self, new_path):
        shutil.move(self.filepath, new_path)
        self.filepath = new_path

    def to_dict(self):
        return {k: v for k, v in vars(self).items() if k in constants.METADATA_COLS}

    def __str__(self):
        return f"MediaEntry({self.filepath})"

    def __lt__(self, other):
        return self.dt < other.dt

    def __gt__(self, other):
        return self.dt > other.dt

    def __eq__(self, other):
        return self.filepath == other.filepath and self.dt == other.dt
