import argparse
import os

from src import constants, helper
from src.adhoc.cleanup_backups import main as cleanup_backups_main
from src.classes.entities.EventsMetadataFile import EventsMetadataFile
from src.classes.workflows.AnnotateMedia import AnnotateMedia
from src.classes.workflows.AssignDate import AssignDate
from src.classes.workflows.AssignEvent import AssignEvent
from src.classes.workflows.BacklogTriage import BacklogTriage
from src.classes.workflows.DuplicateImageCheck import DuplicateImageCheck
from src.classes.workflows.FaceClustering import FaceClustering
from src.classes.workflows.GallerySite import GallerySite
from src.classes.workflows.HighlightReel import HighlightReel
from src.classes.workflows.LibraryStats import LibraryStats
from src.classes.workflows.LocationEnrichment import LocationEnrichment
from src.classes.workflows.MemoryLane import MemoryLane
from src.classes.workflows.MetadataCleanupChecks import MetadataCleanupChecks
from src.classes.workflows.PeoplePages import PeoplePages
from src.classes.workflows.ProcessNewMedia import ProcessNewMedia
from src.classes.workflows.SearchMedia import SearchMedia
from src.classes.workflows.YearInReview import YearInReview


def _process_new(args):
    ProcessNewMedia(dry_run=not args.execute, directory=args.directory,
                    only_safe=not args.all).run()


def _cleanup(args):
    for year in args.year:
        MetadataCleanupChecks(year=year).run(dry_run=not args.execute)


def _find_duplicates(args):
    directory = helper.get_directory_for_year_month(args.year, args.month) if args.month \
        else helper.get_directory_for_year(args.year)
    DuplicateImageCheck(directory).run(dry_run=not args.execute)


def _cleanup_backups(args):
    cleanup_backups_main(dry_run=not args.execute, retention_days=args.retention_days)


def _assign_date(args):
    AssignDate(dry_run=not args.execute).run(args.files, args.date)


def _mark_reviewed(args):
    page_path = os.path.join(constants.REVIEW_DIR, args.category, f'{args.page}.html')
    GallerySite(constants.REVIEW_DIR).mark_reviewed(page_path)
    print(f'Marked as reviewed: {page_path}')


def _annotate(args):
    AnnotateMedia(dry_run=not args.execute).run(
        args.files, title=args.title, tags=args.tags, people=args.people,
        comments=args.comments, is_highlight=args.is_highlight)


def _create_event(args):
    events_file = EventsMetadataFile.get_instance()
    if not args.execute:
        event, media_df = events_file.preview_event(
            title=args.title, start_date=args.start_date, end_date=args.end_date,
            nominal_month=args.nominal_month)
        print(f'[dry run] would create event {event.event_id} [{event.title}]')
        print(f'[dry run] event directory: {event.get_directory()}')
        print(f'[dry run] {len(media_df)} media file(s) in range would move '
              f'into the event directory')
        return
    event = events_file.create_event(
        title=args.title, start_date=args.start_date, end_date=args.end_date,
        description=args.description, nominal_month=args.nominal_month,
        backup=not args.no_backup)
    print(event)


def _assign_event(args):
    AssignEvent(dry_run=not args.execute).run(args.files, args.event_id)


def _search(args):
    SearchMedia().run(
        years=args.year, tags=args.tags, people=args.people, title=args.title,
        comments=args.comments, event_id=args.event_id, is_highlight=args.highlight,
        start_date=args.start_date, end_date=args.end_date, limit=args.limit)


def _stats(args):
    LibraryStats().run(years=args.year)


def _stats_page(args):
    LibraryStats().build_health_page(regenerate=args.regenerate)


def _memory_lane(args):
    MemoryLane().run(month=args.month, day=args.day, limit_per_year=args.limit)


def _highlight_reel(args):
    HighlightReel().run(year=args.year, limit=args.limit)


def _year_in_review(args):
    YearInReview().run(year=args.year, regenerate=args.regenerate)


def _faces_scan(args):
    FaceClustering().scan(years=args.years, eps=args.eps,
                          min_samples=args.min_samples,
                          build_review=not args.no_review)


def _faces_name(args):
    FaceClustering().name_cluster(args.cluster, args.name)


def _faces_apply(args):
    FaceClustering().apply_names(dry_run=not args.execute)


def _faces_status(args):
    FaceClustering().status()


def _people_pages(args):
    PeoplePages().run(regenerate=args.regenerate, min_photos=args.min_photos)
    
def _faces_coverage(args):
    FaceClustering().coverage(top=args.top)


def _faces_merge(args):
    FaceClustering().merge_clusters(args.clusters)


def _faces_split(args):
    FaceClustering().split_cluster(args.cluster, eps=args.eps)


def _triage_report(args):
    BacklogTriage(directory=args.directory).report()


def _location_enrich(args):
    LocationEnrichment().enrich(years=args.years, dry_run=not args.execute)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Pictures file system workflows.")
    subparsers = parser.add_subparsers(dest='command', required=True)

    process_new_parser = subparsers.add_parser(
        'process-new', help="Ingest and sort files from the 'new/' directory.")
    process_new_parser.add_argument(
        '--directory', help="Directory to process (defaults to the whole 'new/' directory).")
    process_new_parser.add_argument('--execute', action='store_true', help='Apply changes (default is dry run).')
    process_new_parser.add_argument(
        '--all', action='store_true',
        help='Ingest everything, including suspect/problem files. '
             'Default is safe-lane only: classify first and hold '
             'untrusted-date files in new/ for review.')
    process_new_parser.set_defaults(func=_process_new)

    cleanup_parser = subparsers.add_parser(
        'cleanup', help='Run metadata cleanup checks for one or more years.')
    cleanup_parser.add_argument('--year', type=int, nargs='+', required=True, help='Year(s) to check.')
    cleanup_parser.add_argument('--execute', action='store_true', help='Apply changes (default is dry run).')
    cleanup_parser.set_defaults(func=_cleanup)

    dup_parser = subparsers.add_parser(
        'find-duplicates', help='Find and optionally remove duplicate images.')
    dup_parser.add_argument('--year', type=int, required=True, help='Year to search.')
    dup_parser.add_argument('--month', type=int, help='Month to search (defaults to the whole year).')
    dup_parser.add_argument('--execute', action='store_true', help='Apply changes (default is dry run).')
    dup_parser.set_defaults(func=_find_duplicates)

    cleanup_backups_parser = subparsers.add_parser(
        'cleanup-backups', help='Delete backup directories older than the retention period.')
    cleanup_backups_parser.add_argument(
        '--retention-days', type=int, default=30, help='Age threshold in days (default: 30).')
    cleanup_backups_parser.add_argument('--execute', action='store_true', help='Apply changes (default is dry run).')
    cleanup_backups_parser.set_defaults(func=_cleanup_backups)

    assign_date_parser = subparsers.add_parser(
        'assign-date', help='Assign an explicit date to a batch of files with untrustworthy dates.')
    assign_date_parser.add_argument('--files', nargs='+', required=True, help='Filepaths to assign.')
    assign_date_parser.add_argument('--date', required=True, help='Target date (YYYY-MM-DD).')
    assign_date_parser.add_argument('--execute', action='store_true', help='Apply changes (default is dry run).')
    assign_date_parser.set_defaults(func=_assign_date)

    mark_reviewed_parser = subparsers.add_parser(
        'mark-reviewed', help='Mark a review page as reviewed.')
    mark_reviewed_parser.add_argument(
        '--category', required=True, help="Review category (e.g. 'duplicate-check').")
    mark_reviewed_parser.add_argument('--page', required=True, help="Page id (e.g. '2022-05').")
    mark_reviewed_parser.set_defaults(func=_mark_reviewed)

    annotate_parser = subparsers.add_parser(
        'annotate', help='Edit metadata annotations (title, tags, people, comments, highlight).')
    annotate_parser.add_argument(
        '--files', nargs='+', required=True, help='Filepaths to annotate (as listed in metadata.csv).')
    annotate_parser.add_argument('--title', help='Set the title.')
    annotate_parser.add_argument('--tags', help='Set tags (comma- or semicolon-separated).')
    annotate_parser.add_argument('--people', help='Set people (comma- or semicolon-separated).')
    annotate_parser.add_argument('--comments', help='Set comments.')
    highlight_group = annotate_parser.add_mutually_exclusive_group()
    highlight_group.add_argument(
        '--highlight', dest='is_highlight', action='store_true', default=None,
        help='Mark as highlight.')
    highlight_group.add_argument(
        '--no-highlight', dest='is_highlight', action='store_false',
        help='Unmark highlight.')
    annotate_parser.add_argument('--execute', action='store_true', help='Apply changes (default is dry run).')
    annotate_parser.set_defaults(func=_annotate)

    create_event_parser = subparsers.add_parser(
        'create-event', help='Create an event and move in-range media into its folder.')
    create_event_parser.add_argument('--title', required=True, help='Event title.')
    create_event_parser.add_argument('--start-date', required=True, help='Start date (YYYY-MM-DD).')
    create_event_parser.add_argument('--end-date', required=True, help='End date (YYYY-MM-DD).')
    create_event_parser.add_argument('--description', help='Event description.')
    create_event_parser.add_argument('--nominal-month', help='Month name for the folder (defaults to the start month).')
    create_event_parser.add_argument(
        '--no-backup', action='store_true',
        help='Skip the backup step (originals are deleted instead of moved to backup).')
    create_event_parser.add_argument('--execute', action='store_true', help='Apply changes (default is dry run).')
    create_event_parser.set_defaults(func=_create_event)

    assign_event_parser = subparsers.add_parser(
        'assign-event', help="Move files into an existing event's folder and set their event_id.")
    assign_event_parser.add_argument(
        '--files', nargs='+', required=True, help='Filepaths to assign (as listed in metadata.csv).')
    assign_event_parser.add_argument('--event-id', type=int, required=True, help='Target event id.')
    assign_event_parser.add_argument('--execute', action='store_true', help='Apply changes (default is dry run).')
    assign_event_parser.set_defaults(func=_assign_event)

    search_parser = subparsers.add_parser(
        'search', help='Search metadata across years (read-only).')
    search_parser.add_argument(
        '--year', type=int, nargs='*', help='Year(s) to search (defaults to all years).')
    search_parser.add_argument('--tags', help='Tags to match (comma- or semicolon-separated, any match).')
    search_parser.add_argument('--people', help='People to match (comma- or semicolon-separated, any match).')
    search_parser.add_argument('--title', help='Case-insensitive substring match on title.')
    search_parser.add_argument('--comments', help='Case-insensitive substring match on comments.')
    search_parser.add_argument('--event-id', type=int, help='Only media in this event.')
    search_parser.add_argument('--highlight', action='store_true', help='Only highlights.')
    search_parser.add_argument('--start-date', help='Only media on/after this date (YYYY-MM-DD).')
    search_parser.add_argument('--end-date', help='Only media on/before this date (YYYY-MM-DD).')
    search_parser.add_argument('--limit', type=int, help='Max results to show.')
    search_parser.set_defaults(func=_search)

    stats_parser = subparsers.add_parser(
        'stats', help='Print library statistics (read-only).')
    stats_parser.add_argument(
        '--year', type=int, nargs='*', help='Year(s) to include (defaults to all years).')
    stats_parser.set_defaults(func=_stats)
    stats_sub = stats_parser.add_subparsers(dest='stats_command')

    stats_page_parser = stats_sub.add_parser(
        'page', help='Build (or serve) the persistent library health page.')
    stats_page_parser.add_argument(
        '--regenerate', action='store_true',
        help='Rebuild the page even if it already exists (default: serve the existing page).')
    stats_page_parser.set_defaults(func=_stats_page)

    memory_lane_parser = subparsers.add_parser(
        'memory-lane', help="Build an 'on this day' gallery page from previous years.")
    memory_lane_parser.add_argument('--month', type=int, help='Month (defaults to today).')
    memory_lane_parser.add_argument('--day', type=int, help='Day of month (defaults to today).')
    memory_lane_parser.add_argument(
        '--limit', type=int, default=12, help='Max photos per year (default: 12).')
    memory_lane_parser.set_defaults(func=_memory_lane)

    highlight_reel_parser = subparsers.add_parser(
        'highlight-reel', help='Build a best-of-year gallery page from highlights.')
    highlight_reel_parser.add_argument(
        '--year', type=int, help='Year (defaults to the latest year with highlights).')
    highlight_reel_parser.add_argument(
        '--limit', type=int, default=100, help='Max photos in the reel (default: 100).')
    highlight_reel_parser.set_defaults(func=_highlight_reel)

    year_in_review_parser = subparsers.add_parser(
        'year-in-review',
        help='Build a year-in-review gallery page (serves the saved page if one exists).')
    year_in_review_parser.add_argument(
        '--year', type=int, help='Year (defaults to the latest year in the library).')
    year_in_review_parser.add_argument(
        '--regenerate', action='store_true',
        help='Rebuild the page even if it already exists (default: serve the existing page).')
    year_in_review_parser.set_defaults(func=_year_in_review)

    faces_parser = subparsers.add_parser(
        'faces', help='Face detection, clustering and naming.')
    faces_sub = faces_parser.add_subparsers(dest='faces_command', required=True)

    scan_parser = faces_sub.add_parser(
        'scan', help='Detect faces (incrementally) and cluster them.')
    scan_parser.add_argument(
        '--years', type=int, nargs='*', help='Year(s) to scan for new faces (defaults to all).')
    scan_parser.add_argument(
        '--eps', type=float, default=0.5,
        help='Cosine-distance threshold for joining a cluster (default: 0.5).')
    scan_parser.add_argument(
        '--min-samples', type=int, default=2,
        help='Minimum faces per cluster; smaller groups are unassigned (default: 2).')
    scan_parser.add_argument(
        '--no-review', action='store_true', help='Skip rebuilding the review page.')
    scan_parser.set_defaults(func=_faces_scan)

    name_parser = faces_sub.add_parser(
        'name', help='Assign a person name to a cluster.')
    name_parser.add_argument('--cluster', type=int, required=True, help='Cluster id.')
    name_parser.add_argument('--name', required=True, help='Person name.')
    name_parser.set_defaults(func=_faces_name)

    apply_parser = faces_sub.add_parser(
        'apply', help="Append named clusters' names to the people metadata column.")
    apply_parser.add_argument(
        '--execute', action='store_true',
        help='Write changes (default is a dry run).')
    apply_parser.set_defaults(func=_faces_apply)

    faces_sub.add_parser('status', help='Show face index and cluster status.') \
        .set_defaults(func=_faces_status)

    people_parser = subparsers.add_parser(
        'people', help='Per-person gallery pages from the people metadata column.')
    people_sub = people_parser.add_subparsers(dest='people_command', required=True)

    pages_parser = people_sub.add_parser(
        'pages', help='Build (or serve) one gallery page per person.')
    pages_parser.add_argument(
        '--regenerate', action='store_true',
        help='Rebuild the pages even if they already exist (default: serve existing).')
    pages_parser.add_argument(
        '--min-photos', type=int, default=3,
        help='Minimum photos for a person to get a page (default: 3).')
    pages_parser.set_defaults(func=_people_pages)
    
    coverage_parser = faces_sub.add_parser(
        'coverage',
        help='Show how much of the face universe is named, with a naming worklist.')
    coverage_parser.add_argument(
        '--top', type=int, default=15,
        help='Max unnamed clusters to list (default: 15).')
    coverage_parser.set_defaults(func=_faces_coverage)

    merge_parser = faces_sub.add_parser(
        'merge', help='Merge clusters into the first id listed (same person, split clusters).')
    merge_parser.add_argument(
        'clusters', type=int, nargs='+',
        help='Cluster ids to merge; the first one survives.')
    merge_parser.set_defaults(func=_faces_merge)

    split_parser = faces_sub.add_parser(
        'split', help='Split a cluster into two or more at a tighter threshold (two people, one cluster).')
    split_parser.add_argument('--cluster', type=int, required=True, help='Cluster id to split.')
    split_parser.add_argument(
        '--eps', type=float, default=0.35,
        help='Cosine-distance threshold for the split (default: 0.35, tighter than scan).')
    split_parser.set_defaults(func=_faces_split)

    triage_parser = subparsers.add_parser(
        'triage', help="Backlog triage for the 'new/' directory.")
    triage_sub = triage_parser.add_subparsers(dest='triage_command', required=True)

    triage_report_parser = triage_sub.add_parser(
        'report',
        help='Read-only backlog preflight: date-confidence lanes, '
             'metadata-form distribution + dashboard page.')
    triage_report_parser.add_argument(
        '--directory',
        help="Directory to scan (defaults to the whole 'new/' directory).")
    triage_report_parser.set_defaults(func=_triage_report)

    location_parser = subparsers.add_parser(
        'location', help='Offline location enrichment from GPS coordinates.')
    location_sub = location_parser.add_subparsers(dest='location_command', required=True)

    enrich_parser = location_sub.add_parser(
        'enrich', help='Backfill location_city/location_country from GPS (dry run by default).')
    enrich_parser.add_argument(
        '--years', type=int, nargs='*', help='Year(s) to enrich (defaults to all).')
    enrich_parser.add_argument(
        '--execute', action='store_true',
        help='Write changes (default is a dry run).')
    enrich_parser.set_defaults(func=_location_enrich)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == '__main__':
    main()
