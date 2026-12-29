import os
import glob
import shutil
from collections import Counter

from prettytable import PrettyTable

from src import constants, helper
from src.classes import media_class_factory
from src.classes.entities.MetadataFile import MetadataFile


class ProcessNewMedia:
    def __init__(self, dry_run=True, directory=None, only_safe=True):
        self.dry_run = dry_run
        self.directory = directory or constants.NEW_MEDIA_DIR
        # Safe-lane ingest is the default: classify first (BacklogTriage)
        # and ingest only files whose embedded date is trusted, leaving
        # suspect/problem files in place for review. only_safe=False
        # (CLI --all) restores the old ingest-everything behaviour.
        self.only_safe = only_safe
        self.run_log = []
        self.media = []
        self._classification = None

    def _classify(self):
        if self._classification is None:
            from src.classes.workflows.BacklogTriage import (
                classify_directory)
            assessments, ignored, live_movies, _batch = (
                classify_directory(self.directory))
            self._classification = (assessments, ignored, live_movies)
            safe = [a for a in assessments if a.lane == 'safe']
            held = [a for a in assessments if a.lane != 'safe']
            self._print_and_log(
                f'Triage: {len(safe)} safe to ingest, '
                f'{len(held)} held for review '
                f'({sum(1 for a in held if a.lane == "needs-review")} '
                f'needs-review, '
                f'{sum(1 for a in held if a.lane == "problem")} '
                f'problem), {len(live_movies)} Live Photo movie(s).')
        return self._classification

    def _safe_filepaths(self):
        assessments, _ignored, _live = self._classify()
        return {a.filepath for a in assessments if a.lane == 'safe'}

    def _print_and_log(self, message):
        print(message)
        self.run_log.append(message)

    def _delete_dot_underscore_files(self):
        """
        Deletes (moves to backup) all files starting with '._' in self.directory.
        These are typically AppleDouble files.
        """
        dot_underscore_files = []
        for root, _, files in os.walk(self.directory):
            for file in files:
                if file.startswith('._'):
                    dot_underscore_files.append(os.path.join(root, file))

        if not dot_underscore_files:
            self._print_and_log("No '._' files found to process.")
            return

        if self.dry_run:
            self._print_and_log(f"DRY RUN: Would move {len(dot_underscore_files)} '._' files to backup")
            return

        print(f"[-] Found {len(dot_underscore_files)} '._' files to move to backup.")

        backup_dir = helper.create_backup_directory('delete_dot_underscore_files')
        moved_count = 0
        for filepath in dot_underscore_files:
            try:
                shutil.move(str(filepath), backup_dir)
                moved_count += 1
            except Exception as e:
                print(f"!!! ERROR: Failed to move '._' file {filepath} to backup: {e}")

        self._print_and_log(f"Finished moving {moved_count} '._' files to backup.")

    def _identify_live_photo_movies(self):
        media_filepaths = helper.get_filepaths_by_directory(self.directory, ignore_new_media=False)

        if len(media_filepaths) == 0:
            self._print_and_log("No new files to work with.")
            return

        print(f"[-] Found {len(media_filepaths)} new files")

        exts = Counter([filename.rsplit('.', 1)[1].lower() for filename in media_filepaths])

        pt = PrettyTable(['Extension', '# of Files'])
        for ext, count in sorted(exts.items(), key=lambda item: item[1], reverse=True):
            pt.add_row([ext, count])
        print(pt)

        live_photo_movies = helper.identify_live_photo_movies(media_filepaths)
        if self.only_safe:
            # Scope removal to safe stills: a suspect still's Live
            # Photo movie stays with it in new/ for session triage.
            safe_stems = {os.path.splitext(fp)[0].lower()
                          for fp in self._safe_filepaths()}
            held = [m for m in live_photo_movies
                    if os.path.splitext(m)[0].lower() not in safe_stems]
            live_photo_movies = [
                m for m in live_photo_movies
                if os.path.splitext(m)[0].lower() in safe_stems]
            if held:
                self._print_and_log(
                    f'Holding {len(held)} Live Photo movie(s) paired '
                    f'with held stills.')

        if self.dry_run:
            self._print_and_log(f"DRY RUN: Would move {len(live_photo_movies)} live photo movies to backup")
            return

        print(f"[-] Moving {len(live_photo_movies)} live photo movies to backup...")

        backup_dir = helper.create_backup_directory('live_photo_removal')
        moved_count = 0
        for mov_filepath in live_photo_movies:
            if os.path.exists(mov_filepath):
                shutil.move(mov_filepath, backup_dir)
                moved_count += 1

        self._print_and_log(f"Finished moving {moved_count} live photo movies to backup.")

    def _sort_and_rename_new_pictures(self):
        media_filepaths = helper.get_filepaths_by_directory(self.directory, ignore_new_media=False)

        if len(media_filepaths) == 0:
            self._print_and_log("No new files found to sort.")
            return

        if self.only_safe:
            safe = self._safe_filepaths()
            held = [fp for fp in media_filepaths if fp not in safe]
            media_filepaths = [fp for fp in media_filepaths
                               if fp in safe]
            if held:
                assessments, _i, _l = self._classify()
                held_review = sum(1 for a in assessments
                                  if a.lane != 'safe')
                self._print_and_log(
                    f'Holding {held_review} file(s) for review '
                    f'(not safe lane); see triage report.')
        print('[-] Found {} files to sort'.format(len(media_filepaths)))
        self.media = [media_class_factory.create_media_entry(fp) for fp in media_filepaths]

        backup_dir = None
        if not self.dry_run:
            backup_dir = helper.create_backup_directory('sort_and_rename_new_media')

        files_by_date = {}
        for media_obj in self.media:
            dt = media_obj.dt.date()
            if dt not in files_by_date:
                files_by_date[dt] = []
            files_by_date[dt].append(media_obj)

        planned = []  # (media_obj, new_filepath)
        new_dirs = []
        for date in sorted(files_by_date.keys()):
            date_media = sorted(files_by_date[date])
            idx = 1
            path_dir = helper.get_directory_for_year_month(
                str(date.year), str(date.month))
            if not os.path.exists(path_dir):
                new_dirs.append(path_dir)
            existing_files = glob.glob(
                os.path.join(path_dir, date.strftime('%y%m%d') + '*'))
            idx += max(
                [0] + [helper.decompose_filename(
                    helper.decompose_filepath(filepath)['filename']
                )['media_index'] for filepath in existing_files])
            for media_obj in date_media:
                new_filepath = os.path.join(
                    path_dir,
                    date.strftime('%y%m%d') + str(idx).zfill(3)
                    + '.' + media_obj.ext.value)
                planned.append((media_obj, new_filepath))
                idx += 1

        # Summary instead of one line per file: counts by destination
        # month, a few examples, and any directories to create.
        by_month = Counter(
            f'{m.dt.year}-{m.dt.month:02d}' for m, _ in planned)
        verb = 'Would move' if self.dry_run else 'Moving'
        self._print_and_log(
            f'{verb} {len(planned)} file(s) into the library:')
        for month in sorted(by_month):
            self._print_and_log(f'  {month}: {by_month[month]}')
        for media_obj, new_filepath in planned[:5]:
            self._print_and_log(
                f'  e.g. {os.path.basename(media_obj.filepath)} -> '
                f'{new_filepath}')
        if len(planned) > 5:
            self._print_and_log(f'  ... and {len(planned) - 5} more')
        if new_dirs:
            action = 'Would create' if self.dry_run else 'Creating'
            self._print_and_log(
                f'{action} {len(new_dirs)} directorie(s): '
                + ', '.join(sorted(set(new_dirs))))

        if not self.dry_run:
            for path_dir in set(new_dirs):
                os.makedirs(path_dir, exist_ok=True)
            for media_obj, _ in planned:
                shutil.copy2(media_obj.filepath, backup_dir)
            self._print_and_log(
                f'Backed up {len(planned)} files to {backup_dir}')
            for i, (media_obj, new_filepath) in enumerate(planned, 1):
                media_obj.move(new_filepath)
                if i % 250 == 0:
                    print(f'[-] Moved {i}/{len(planned)}...')

        self._print_and_log(f"Finished sorting {len(self.media)} files.")

    def _index_metadata(self):
        if not self.media:
            self._print_and_log("No new files to index metadata for.")
            return

        media_by_year = {}
        for media_obj in self.media:
            year = media_obj.dt.year
            if year not in media_by_year:
                media_by_year[year] = []
            media_by_year[year].append(media_obj)

        if self.dry_run:
            self._print_and_log(f"DRY RUN: Would update metadata for years: {', '.join(sorted([str(y) for y in media_by_year.keys()]))}")
            return

        for year in media_by_year:
            print(f'[-] Updating metadata file for year {year}')
            metadata = [m.to_dict() for m in media_by_year[year]]
            metadata_file = MetadataFile.get_instance(year)

            if os.path.exists(metadata_file.filepath):
                backup_dir = helper.create_backup_directory('index_metadata')
                shutil.copy2(metadata_file.filepath, backup_dir)

            metadata_file.add_media_metadata(metadata)

        self._print_and_log(f"Finished updating metadata for {len(self.media)} files.")

    def index_metadata_for_year(self, year):
        year_dir = helper.get_directory_for_year(year)

        if os.path.exists(os.path.join(year_dir, constants.METADATA_FILENAME)):
            print(
                f"[!!!] WARNING: Metadata file already exists for year {year}." +
                " If completely re-indexing, please manually delete file first.")
            return

        filepaths = helper.get_filepaths_by_directory(year_dir)
        self.media = [media_class_factory.create_media_entry(fp) for fp in filepaths]
        self._index_metadata()

    def run(self):
        if self.only_safe:
            self._print_and_log(
                'Safe-lane ingest (default): only trusted-date files '
                'will be ingested. Use --all to ingest everything.')
            self._classify()
        self._delete_dot_underscore_files()
        self._identify_live_photo_movies()
        self._sort_and_rename_new_pictures()
        self._index_metadata()
        self._print_and_log("Finished processing new media!")


if __name__ == '__main__':
    ProcessNewMedia(dry_run=False).run()
