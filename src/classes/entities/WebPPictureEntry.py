import os
from datetime import datetime

import PIL.Image

from src import constants, helper
from src.classes.entities.PictureEntry import PictureEntry


class WebPPictureEntry(PictureEntry):
    """WebP still image (animated WebP: first frame is the picture).

    Metadata, when present, lives in an EXIF chunk (DateTimeOriginal,
    make/model, GPS IFD) and/or an XMP packet; web-downloaded files
    usually carry neither, in which case ingest falls back to ctime
    and triage flags the file suspect for date backfill.
    """

    def __init__(self, filepath):
        super().__init__(filepath)
        self.ext = constants.PictureExtension.WEBP

    def _extract_metadata(self):
        with PIL.Image.open(self.filepath) as image:
            image.load()
            self.width = image.width
            self.height = image.height
            exif_data = image.getexif()
            xmp = image.info.get('xmp')

        exif_ifd = helper.try_except(
            lambda: exif_data.get_ifd(0x8769), {}) or {}
        gps_ifd = helper.try_except(
            lambda: exif_data.get_ifd(0x8825), {}) or {}

        def _exif_dt(value):
            return helper.try_except(
                lambda: datetime.strptime(value, '%Y:%m:%d %H:%M:%S'), None)

        dt_obj = (_exif_dt(exif_ifd.get(36867))
                  or _exif_dt(exif_ifd.get(36868))
                  or _exif_dt(exif_data.get(36867))
                  or _exif_dt(exif_data.get(36868))
                  or _exif_dt(exif_data.get(306))
                  or helper.parse_xmp_datetime(xmp)
                  or datetime.fromtimestamp(os.path.getctime(self.filepath)))
        self.dt = dt_obj.replace(tzinfo=None) if dt_obj.tzinfo else dt_obj
        self.latitude, self.longitude = helper.try_except(
            lambda: helper.gps_coordinates_to_lat_long(
                gps_ifd[1], gps_ifd[2], gps_ifd[3], gps_ifd[4]),
            (None, None))
        self.altitude = helper.try_except(lambda: gps_ifd[6], None)
        self.phash = self._calculate_phash()
        self.dhash = self._calculate_dhash()
