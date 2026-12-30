from abc import ABC
from PIL import Image
from pillow_heif import register_heif_opener
import imagehash

from src import constants
from src.classes.entities.MediaEntry import MediaEntry


class PictureEntry(MediaEntry, ABC):

    def __init__(self, filepath):
        super().__init__(filepath)
        self.media_type = constants.MediaType.PICTURE

    def _ensure_dimensions(self):
        register_heif_opener()
        with Image.open(self.filepath) as img:
            self.width, self.height = img.width, img.height

    def _calculate_phash(self):
        img = Image.open(self.filepath)
        phash = str(imagehash.phash(img))
        return phash

    def _calculate_dhash(self):
        img = Image.open(self.filepath)
        dhash = str(imagehash.dhash(img))
        return dhash
