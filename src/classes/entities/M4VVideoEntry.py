from src import constants
from src.classes.entities.MP4VideoEntry import MP4VideoEntry


class M4VVideoEntry(MP4VideoEntry):
    """Apple's MP4-family container variant.

    Same ISO-BMFF structure and ffprobe tags as MP4 (generic
    creation_time and/or QuickTime tags, both handled by the parent);
    only the extension differs, and it is preserved on ingest.
    """

    def __init__(self, filepath):
        super().__init__(filepath)
        self.ext = constants.VideoExtension.M4V
