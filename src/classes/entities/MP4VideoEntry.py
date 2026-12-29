import os
from datetime import datetime

import ffmpeg

from src import constants, helper
from src.classes.entities.VideoEntry import VideoEntry


class MP4VideoEntry(VideoEntry):

    def __init__(self, filepath):
        super().__init__(filepath)
        self.ext = constants.VideoExtension.MP4

    def _extract_metadata(self):
        data = ffmpeg.probe(self.filepath)

        # extract video and audio streams
        video_metadata = None
        audio_metadata = None
        for stream_metadata in data['streams']:
            codec_type = stream_metadata['codec_type']
            if codec_type == 'video':
                video_metadata = stream_metadata
            elif codec_type == 'audio':
                audio_metadata = stream_metadata

        if video_metadata is None:
            raise RuntimeError(f"No video stream found in {self.filepath}")

        tags = data['format'].get('tags') or {}
        # MP4-family containers (mp4/m4v) carry either the generic
        # creation_time tag or Apple's QuickTime tags, depending on
        # what wrote the file; accept both, QuickTime first as it
        # carries the capture timezone offset.
        dt_obj = helper.try_except(
            lambda: datetime.fromisoformat(
                tags['com.apple.quicktime.creationdate']),
            helper.try_except(
                lambda: datetime.fromisoformat(tags['creation_time']),
                datetime.fromtimestamp(os.path.getctime(self.filepath))))
        self.dt = dt_obj.replace(tzinfo=None) if dt_obj and dt_obj.tzinfo else dt_obj
        self.width = helper.try_except(lambda: int(video_metadata['width']), None)
        self.height = helper.try_except(lambda: int(video_metadata['height']), None)
        self.latitude, self.longitude, self.altitude = helper.try_except(
            lambda: helper.lat_long_parser(
                tags['com.apple.quicktime.location.ISO6709']),
            helper.try_except(
                lambda: helper.lat_long_parser(tags['location']),
                (None, None, None)))
        # Note: duration is extracted but not stored in metadata.csv as it's not in METADATA_COLS
        # If needed in the future, add it to constants.METADATA_COLS
        _duration = helper.try_except(lambda: float(data['format']['duration']), None)
