import glob
import os
import re
import warnings
from contextlib import contextmanager
from datetime import datetime

import pandas as pd
from geopy.geocoders import Nominatim

from src import constants


#####################################
# FUNCTIONAL
#####################################


def try_except(success, failure, *exceptions):
    """
    Try to execute success(), return failure() or failure value on exception.
    
    Args:
        success: Callable to execute
        failure: Callable to execute on exception, or value to return
        *exceptions: Exception types to catch (defaults to Exception if none provided)
    """
    try:
        return success()
    except exceptions if exceptions else Exception:
        return failure() if callable(failure) else failure


@contextmanager
def suppress_benign_exif_warnings():
    """Suppress the exif library's benign bad-IFD warning only.

    Some otherwise-readable JPEGs contain an IFD the library cannot parse.
    It skips that directory and still returns the tags it can read, so the
    warning is noise during scans. Other RuntimeWarnings still surface.
    """
    with warnings.catch_warnings():
        warnings.filterwarnings(
            'ignore', message=r'.*skipping bad IFD.*',
            category=RuntimeWarning)
        yield


#####################################
# LOGICAL
#####################################


def keyword_is_name(keyword):
    """
    Check if a keyword matches the pattern of a person's name (e.g., "JohnSmith").

    Args:
        keyword: String to check

    Returns:
        bool: True if keyword matches name pattern
    """
    return bool(re.match("[A-Z][a-z]+[A-Z][a-z]+", keyword))


def identify_live_photo_movies(filepaths):
    """
    Given a list of media filepaths, returns the '.mov' files that share a base
    filename with a picture also in the list -- Apple's Live Photo convention, where
    the video is redundant motion data alongside the still image.

    Args:
        filepaths: List of media filepaths to check for Live Photo pairs

    Returns:
        list[str]: Sorted '.mov' filepaths identified as Live Photo sidecars
    """
    grouped = {}
    for filepath in filepaths:
        base_filepath, ext = filepath.rsplit('.', 1)
        ext = ext.lower()
        entry = grouped.setdefault(base_filepath, {'pictures': [], 'movs': []})
        if ext in constants.PICTURE_EXTENSIONS:
            entry['pictures'].append(filepath)
        elif ext == constants.VideoExtension.MOV.value:
            entry['movs'].append(filepath)

    live_photo_movies = []
    for entry in grouped.values():
        if entry['pictures'] and entry['movs']:
            live_photo_movies.extend(entry['movs'])

    return sorted(live_photo_movies)


#####################################
# FILE SYSTEM
#####################################


def _absolute_path(filepath):
    """Return a normalized absolute path, resolving relatives from cwd."""
    return os.path.normcase(os.path.abspath(os.path.expanduser(str(filepath))))


def _is_within_directory(filepath, directory):
    path = _absolute_path(filepath)
    directory = _absolute_path(directory)
    try:
        return os.path.commonpath([path, directory]) == directory
    except ValueError:
        # Different Windows drives have no common path.
        return False


def get_filepaths_by_directory(directory=constants.ROOT_DIR, ignore_new_media=True) -> list[str]:
    """
    Get all media file paths from a directory recursively.
    This will NOT find hidden files starting with '._*'.
    
    Args:
        directory: Directory to search (defaults to ROOT_DIR)
        ignore_new_media: If True, exclude files from NEW_MEDIA_DIR
        
    Returns:
        list[str]: Sorted list of unique file paths
    """
    filepaths = []

    for ext in constants.MEDIA_EXTENSIONS:
        filepaths.extend(glob.glob(os.path.join(directory, '**', f'*.{ext}'), recursive=True))

    if ignore_new_media:
        filepaths = [filepath for filepath in filepaths if not is_new_media(filepath)]

    return sorted(list(set(filepaths)))


def decompose_filepath(filepath):
    """
    Decompose a filepath into its components.
    
    Args:
        filepath: Full file path
        
    Returns:
        dict: Dictionary with 'dirname', 'filename', 'filename_without_ext', 'ext'
    """
    dirname = os.path.dirname(filepath)
    filename = os.path.basename(filepath)
    filename_without_ext, ext = filename.rsplit('.', 1)

    return {
        'dirname': dirname,
        'filename': filename,
        'filename_without_ext': filename_without_ext,
        'ext': ext,
    }


def decompose_filename(filename):
    """
    Decompose a media filename following the naming convention [yymmdd][img_num]_[title].[ext].
    
    Args:
        filename: Filename to decompose (e.g., "240207001_Christmas_Party.jpeg")
        
    Returns:
        dict: Dictionary with 'date', 'date_obj', 'media_index', 'title', 'title_clean', 'ext'
    """
    filename_without_ext, ext = filename.rsplit('.', 1)
    date = filename_without_ext[:6]
    dt = datetime.strptime('20' + date, '%Y%m%d').date()
    media_index = int(filename_without_ext[6:9])

    title = None
    title_clean = None
    if '_' in filename_without_ext:
        # has title
        _, title = filename_without_ext.split('_', 1)
        title_clean = title.replace('_', ' ')

    return {
        'date': date,
        'date_obj': dt,
        'media_index': media_index,
        'title': title,
        'title_clean': title_clean,
        'ext': ext,
    }


def is_new_media(filepath):
    """Whether filepath is inside the staging ``new/`` directory.

    Relative paths are resolved against the current working directory, and
    containment is path-component based so siblings such as ``new-old`` do
    not match.
    """
    return _is_within_directory(filepath, constants.NEW_MEDIA_DIR)


def get_year_from_filepath(filepath):
    if is_new_media(filepath):
        raise RuntimeError(f"Tried to call get_year_from_filepath() on filepath [{filepath}]")

    try:
        relative_path = os.path.relpath(
            _absolute_path(filepath), _absolute_path(constants.ROOT_DIR))
        parts = relative_path.split(os.sep)
        if parts and parts[0].isdigit() and len(parts[0]) == 4:
            return int(parts[0])

        # Also accept paths expressed relative to the library root even if
        # the process was launched from another directory (for example,
        # ``2025/10/photo.jpg``).
        original_parts = [
            part for part in re.split(r'[\\/]+', str(filepath))
            if part not in ('', '.')]
        if (not os.path.isabs(str(filepath)) and original_parts
                and original_parts[0].isdigit()
                and len(original_parts[0]) == 4):
            return int(original_parts[0])
        raise ValueError(f'path is not under library root: {relative_path}')
    except Exception as e:
        raise RuntimeError(f"Could not extract year from filepath [{filepath}]: {e}")


def get_directory_for_year(year):
    return str(os.path.join(constants.ROOT_DIR, str(year)))


def get_directory_for_year_month(year, month):
    return str(os.path.join(constants.ROOT_DIR, str(year), str(month).zfill(2)))


def get_years():
    """Years that have a directory under ROOT_DIR, sorted ascending."""
    if not os.path.isdir(constants.ROOT_DIR):
        return []
    return sorted(
        int(entry) for entry in os.listdir(constants.ROOT_DIR)
        if entry.isdigit()
        and os.path.isdir(os.path.join(constants.ROOT_DIR, entry)))


def get_years_with_metadata():
    """Years that have a metadata.csv under ROOT_DIR, sorted ascending."""
    years = []
    pattern = os.path.join(constants.ROOT_DIR, '*', constants.METADATA_FILENAME)
    for path in glob.glob(pattern):
        year = os.path.basename(os.path.dirname(path))
        if year.isdigit():
            years.append(int(year))
    return sorted(years)


#####################################
# BACKUP
#####################################


def create_backup_directory(action_type: str) -> str:
    """
    Creates a unique, timestamped backup directory for a specific action.

    Args:
        action_type (str): A string representing the type of action (e.g., 'create_event').

    Returns:
        str: The full path to the newly created backup directory.
    """
    timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
    backup_dir_name = f"{timestamp}_{action_type}"
    backup_dir_path = os.path.join(constants.BACKUP_DIR, backup_dir_name)
    
    print(f"[-] Creating backup directory: {backup_dir_path}")
    os.makedirs(backup_dir_path, exist_ok=True)
    
    return backup_dir_path


#####################################
# SERIALIZATION
#####################################

def serialize_filepath(filepath, delimiter='|/'):
    """
    Serialize a filepath for storage in CSV (replaces path separators with delimiter).
    
    Args:
        filepath: Full file path
        delimiter: Delimiter to use (default: '|/')
        
    Returns:
        str: Serialized filepath
    """
    relative_path = os.path.relpath(
        _absolute_path(filepath), _absolute_path(constants.ROOT_DIR))
    return delimiter.join(relative_path.split(os.sep))


def deserialize_filepath(filepath, delimiter='|/'):
    """
    Deserialize a filepath from CSV format back to full path.
    
    Args:
        filepath: Serialized filepath
        delimiter: Delimiter used in serialization (default: '|/')
        
    Returns:
        str: Full file path
    """
    return os.path.join(constants.ROOT_DIR, *filepath.split(delimiter))


#####################################
# GEOLOGICAL
#####################################


def _gps_coordinates_helper(ref, coordinate):
    multiplier = 1.0 if ref in ['N', 'E'] else -1.0
    return multiplier * sum(x / 60**n for n, x in enumerate(coordinate))


def gps_coordinates_to_lat_long(gps_latitude_ref, gps_latitude, gps_longitude_ref, gps_longitude):
    return (
        _gps_coordinates_helper(gps_latitude_ref, gps_latitude),
        _gps_coordinates_helper(gps_longitude_ref, gps_longitude)
    )


def lat_long_parser(location):
    match = re.findall(r'([+-][\d.]+)', location)
    return (
        float(match[0]) if len(match) >= 2 else pd.NA,
        float(match[1]) if len(match) >= 2 else pd.NA,
        float(match[2]) if len(match) > 2 else pd.NA,
    )


def lat_long_to_address(lat, long):
    # limit of 1 request per second to Nominatim API
    geolocator = Nominatim(user_agent="PictureIndexingServices")
    location = geolocator.reverse(f"{lat},{long}")
    address = location.raw['address']
    # of interest: suburb, city, county, state, postcode, country
    return address


_XMP_DATE_RE = re.compile(
    r'(?:DateTimeOriginal|CreateDate|DateCreated)["\'>=\s]+'
    r'(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})')


def parse_xmp_datetime(xmp):
    """Extract a capture datetime from an XMP packet (bytes or str).

    Some exporters (notably for WebP) write XMP instead of EXIF.
    Returns a naive datetime or None.
    """
    if not xmp:
        return None
    if isinstance(xmp, bytes):
        xmp = xmp.decode('utf-8', errors='ignore')
    match = _XMP_DATE_RE.search(xmp)
    if not match:
        return None
    try:
        return datetime.fromisoformat(match.group(1))
    except ValueError:
        return None
