import os

from PIL import Image

from src.classes import media_class_factory


def test_stripped_jpeg_dimensions_filled(tmp_root):
    # A JPEG with no EXIF at all: pixel_x_dimension is absent, so
    # extraction leaves width/height None; the PictureEntry
    # guardrail must fill them from the image itself.
    path = tmp_root / 'new' / 'stripped.jpg'
    path.parent.mkdir()
    Image.new('RGB', (64, 48)).save(path)
    entry = media_class_factory.create_media_entry(str(path))
    assert entry.width == 64
    assert entry.height == 48


def test_png_dimensions_present(tmp_root):
    path = tmp_root / 'new' / 'shot.png'
    path.parent.mkdir()
    Image.new('RGB', (30, 20)).save(path)
    entry = media_class_factory.create_media_entry(str(path))
    assert (entry.width, entry.height) == (30, 20)
