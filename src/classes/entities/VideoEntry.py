from abc import ABC

import ffmpeg

from src import constants
from src.classes.entities.MediaEntry import MediaEntry


class VideoEntry(MediaEntry, ABC):

    def __init__(self, filepath):
        super().__init__(filepath)
        self.media_type = constants.MediaType.VIDEO

    def _ensure_dimensions(self):
        data = ffmpeg.probe(self.filepath)
        for stream in data['streams']:
            if stream.get('codec_type') == 'video':
                self.width = int(stream['width'])
                self.height = int(stream['height'])
                return
        raise RuntimeError(f'No video stream found in {self.filepath}')
