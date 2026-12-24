import argparse
import filecmp
import logging
import os
import re
import shutil
from datetime import date
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert

from coral_analytics.downloadreport import download_file, download_json_report
from coral_analytics.postgres_store import (
    DailyStat,
    UPSERT_COLUMNS,
    create_local_engine,
    create_schema,
    dataframe_to_records,
    process_report_bytes,
    reset_schema,
)
from coral_analytics.report2table import report_to_table


logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
logger = logging.getLogger(__name__)


def parse_report_date(file_name: str, override: str | None) -> date:
    if override:
        return date.fromisoformat(override)
    stem = Path(file_name).stem
    try:
        return date.fromisoformat(stem)
    except ValueError as error:
        match = re.search(r"(?<!\d)(\d{4}-\d{2}-\d{2})(?!\d)", stem)
        if match:
            return date.fromisoformat(match.group(1))
        raise ValueError(
            f"Report filename must contain a YYYY-MM-DD date or use --date: {file_name}"
        ) from error


def archive_report(source: Path, processed_dir: Path) -> Path:
    processed_dir.mkdir(parents=True, exist_ok=True)
    source = source.resolve()
    if source.parent == processed_dir.resolve():
        return source

    destination = processed_dir / source.name
    if destination.exists():
        if filecmp.cmp(source, destination, shallow=False):
            if source.parent.name == "incoming":
                source.unlink()
            return destination
        stamp = f"{date.today():%Y%m%d}_{source.stat().st_mtime_ns}"
        destination = processed_dir / f"{source.stem}_{stamp}{source.suffix}"
        duplicate = 1
        while destination.exists():
            destination = processed_dir / f"{source.stem}_{stamp}_{duplicate}{source.suffix}"
            duplicate += 1

    if source.parent.name == "incoming":
        source.replace(destination)
    else:
        shutil.copy2(source, destination)
    return destination


def get_report_format(parser: argparse.ArgumentParser) -> str:
    report_format = os.environ.get("REPORT_FORMAT", "json").strip().lower()
    if report_format not in {"json", "xlsx"}:
        parser.error(
            f"Unsupported REPORT_FORMAT={report_format!r} (expected 'json' or 'xlsx')"
        )
    return report_format


def fetch_report_bytes(report_date: date, report_format: str) -> tuple[bytes, str]:
    login = os.environ["CORAL_LOGIN"]
    password = os.environ["CORAL_PASSWORD"]

    if report_format == "json":
        lang = os.environ.get("CORAL_LANG", "pl")
        report_period = os.environ.get("REPORT_PERIOD") or report_date.strftime("%Y-%m")
        report_type = os.environ.get("REPORT_TYPE", "DXPRep")
        logger.info(
            "Downloading Coral JSON report: type=%s period=%s", report_type, report_period
        )
        contents = download_json_report(
            login,
            password,
            lang,
            report_type,
            report_period,
            origin=os.environ.get("CORAL_ORIGIN") or None,
            country=os.environ.get("CORAL_COUNTRY") or None,
            application_token=os.environ.get("CORAL_APPLICATION_TOKEN") or None,
        )
        return contents, ".json"

    lang = os.environ.get("CORAL_LANG", "gb")
    report_period = os.environ.get("REPORT_PERIOD") or report_date.strftime("%Y%m")
    report_type = os.environ.get("REPORT_TYPE", "CDXPRep")
    logger.info(
        "Downloading Coral Excel report: type=%s period=%s", report_type, report_period
    )
    contents = download_file(login, password, lang, report_type, report_period)
    return contents, ".xlsx"


def import_report(engine, report_path: Path, report_date: date) -> int:
    report_contents = report_path.read_bytes()
    logger.info("Initializing PostgreSQL schema and title lookup")
    create_schema(engine)
    logger.info("Writing report rows from %s", report_path.name)
    row_count = process_report_bytes(engine, report_contents, report_path.name, report_date)
    return row_count


def dry_run_report_bytes(
    engine, report_contents: bytes, file_name: str, report_date: date
) -> int:
    """Parse, test upsert and view checks inside a transaction, then always roll back."""
    dataframe = report_to_table(report_contents, file_name=file_name)
    records = dataframe_to_records(dataframe, file_name, report_date)
    if not records:
        logger.warning("Dry-run: parsed 0 records from %s", file_name)
        return 0

    seen_ids: set[int] = set()
    duplicate_ids: set[int] = set()
    for row in records:
        row_id = row["id"]
        if row_id in seen_ids:
            duplicate_ids.add(row_id)
        seen_ids.add(row_id)
    if duplicate_ids:
        sample = sorted(duplicate_ids)[:10]
        logger.warning(
            "Dry-run: duplicate member ids found (%d): %s", len(duplicate_ids), sample
        )

    roots = sum(1 for row in records if row["parent_id"] == -1)
    gens = [row["gen"] for row in records]
    personal_sum = sum(row["personal"] or 0.0 for row in records)
    pending_sum = sum(row["pending"] or 0.0 for row in records)
    max_overall = max((row["overall"] or 0.0) for row in records)
    max_structure_pending = max((row["structure_pending"] or 0.0) for row in records)
    pending_samples = [
        (row["id"], row["name"], row["pending"])
        for row in records
        if (row["pending"] or 0.0) > 0
    ][:5]

    logger.info(
        "Dry-run parsed %s for %s: rows=%d unique_ids=%d roots=%d gen=%d..%d "
        "sum_personal=%.2f sum_pending=%.2f max_overall=%.2f max_structure_pending=%.2f",
        file_name,
        report_date,
        len(records),
        len(seen_ids),
        roots,
        min(gens),
        max(gens),
        personal_sum,
        pending_sum,
        max_overall,
        max_structure_pending,
    )
    if pending_samples:
        logger.info("Dry-run pending>0 samples: %s", pending_samples)

    with engine.connect() as connection:
        transaction = connection.begin()
        try:
            existing_same_date = connection.execute(
                text(
                    "SELECT COUNT(*), COUNT(*) FILTER (WHERE parent_id = -1), "
                    "COALESCE(SUM(personal), 0), COALESCE(SUM(pending), 0), "
                    "COALESCE(MAX(overall), 0), COALESCE(MAX(structure_pending), 0) "
                    "FROM public.dailystats WHERE date_added = :d"
                ),
                {"d": report_date},
            ).one()

            if existing_same_date[0] > 0:
                logger.info(
                    "Dry-run existing rows for %s BEFORE upsert: rows=%d roots=%d "
                    "sum_personal=%.2f sum_pending=%.2f max_overall=%.2f max_structure_pending=%.2f",
                    report_date,
                    *existing_same_date,
                )
            else:
                latest_row = connection.execute(
                    text(
                        "SELECT date_added, COUNT(*), COALESCE(SUM(personal), 0), "
                        "COALESCE(SUM(pending), 0), COALESCE(MAX(overall), 0) "
                        "FROM public.dailystats "
                        "WHERE date_added = (SELECT MAX(date_added) FROM public.dailystats) "
                        "GROUP BY date_added"
                    )
                ).first()
                if latest_row:
                    logger.info(
                        "Dry-run reference latest date %s: rows=%d sum_personal=%.2f "
                        "sum_pending=%.2f max_overall=%.2f",
                        *latest_row,
                    )

            statement = insert(DailyStat).values(records)
            statement = statement.on_conflict_do_update(
                index_elements=[DailyStat.date_added, DailyStat.id],
                set_={column: getattr(statement.excluded, column) for column in UPSERT_COLUMNS},
            )
            connection.execute(statement)

            after_upsert = connection.execute(
                text(
                    "SELECT COUNT(*), COUNT(*) FILTER (WHERE parent_id = -1), "
                    "COALESCE(SUM(personal), 0), COALESCE(SUM(pending), 0), "
                    "COALESCE(MAX(overall), 0), COALESCE(MAX(structure_pending), 0) "
                    "FROM public.dailystats WHERE date_added = :d"
                ),
                {"d": report_date},
            ).one()
            logger.info(
                "Dry-run DB state for %s AFTER upsert (before rollback): rows=%d roots=%d "
                "sum_personal=%.2f sum_pending=%.2f max_overall=%.2f max_structure_pending=%.2f",
                report_date,
                *after_upsert,
            )

            if existing_same_date[0] > 0 and after_upsert[0] > len(seen_ids):
                logger.warning(
                    "Dry-run: %d stale row(s) already in DB for %s are absent from the new report",
                    after_upsert[0] - len(seen_ids),
                    report_date,
                )

            unknown_ranks = connection.execute(
                text(
                    "SELECT btrim(s.rank, '1on') AS code, COUNT(*) AS cnt "
                    "FROM public.dailystats AS s "
                    "LEFT JOIN public.titles AS t "
                    "  ON t.code = btrim(s.rank, '1on') "
                    "WHERE s.date_added = :d "
                    "  AND s.rank IS NOT NULL "
                    "  AND btrim(s.rank, '1on') <> '' "
                    "  AND t.code IS NULL "
                    "GROUP BY btrim(s.rank, '1on') "
                    "ORDER BY cnt DESC"
                ),
                {"d": report_date},
            ).all()
            if unknown_ranks:
                logger.warning(
                    "Dry-run: unmapped rank codes in public.titles: %s",
                    [(row[0], row[1]) for row in unknown_ranks],
                )
            else:
                logger.info("Dry-run: all non-empty rank codes matched public.titles")

            has_view = connection.execute(
                text("SELECT to_regclass('public.coralview') IS NOT NULL")
            ).scalar_one()
            if has_view:
                orphan_count = connection.execute(
                    text(
                        'SELECT COUNT(*) FROM public.coralview '
                        'WHERE "DateAdded" = :d AND "Path" IS NULL'
                    ),
                    {"d": report_date},
                ).scalar_one()
                if orphan_count:
                    logger.warning(
                        "Dry-run: %d row(s) have NULL Path in public.coralview",
                        orphan_count,
                    )
                else:
                    logger.info("Dry-run: public.coralview path resolution OK (0 orphans)")
        finally:
            if transaction.is_active:
                transaction.rollback()
                logger.info("Dry-run: transaction rolled back; database unchanged")

    return len(records)


def refresh_stats_materialized_view(engine) -> bool:
    with engine.begin() as connection:
        exists = connection.exec_driver_sql(
            "SELECT EXISTS ("
            "SELECT 1 FROM pg_matviews "
            "WHERE schemaname = 'public' AND matviewname = 'coral_stats_mv'"
            ")"
        ).scalar_one()
        if not exists:
            logger.warning("public.coral_stats_mv does not exist; skipping refresh")
            return False
        logger.info("Refreshing materialized view public.coral_stats_mv")
        connection.exec_driver_sql("REFRESH MATERIALIZED VIEW public.coral_stats_mv")
    logger.info("Refreshed public.coral_stats_mv")
    return True


def archive_imported_reports(
    reports: list[tuple[Path, date, int]], processed_dir: Path
) -> None:
    for report_path, report_date, row_count in reports:
        archive_path = archive_report(report_path, processed_dir)
        logger.info(
            "Imported %d rows from %s for %s; archived as %s",
            row_count,
            report_path.name,
            report_date,
            archive_path,
        )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Import Coral Club reports (JSON or Excel) into PostgreSQL"
    )
    parser.add_argument("--file", help="Import an existing JSON or Excel file instead of downloading")
    parser.add_argument("--date", help="Report date in YYYY-MM-DD format")
    parser.add_argument(
        "--pending-only",
        action="store_true",
        help="Import incoming reports without downloading a new report",
    )
    parser.add_argument(
        "--download-only",
        action="store_true",
        help="Download a report into the incoming directory without importing it",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Parse and test PostgreSQL upsert inside a transaction, then roll back without archiving",
    )
    parser.add_argument(
        "--refresh-view",
        action="store_true",
        help="Refresh public.coral_stats_mv without importing reports",
    )
    parser.add_argument("--init-schema", action="store_true", help="Create the local database schema only")
    parser.add_argument("--reset-schema", action="store_true", help="Drop and recreate Coral tables and view")
    args = parser.parse_args()

    if args.download_only and (
        args.file
        or args.pending_only
        or args.init_schema
        or args.reset_schema
        or args.refresh_view
        or args.dry_run
    ):
        parser.error("--download-only cannot be combined with other actions")
    if args.refresh_view and (
        args.file or args.pending_only or args.init_schema or args.reset_schema or args.dry_run
    ):
        parser.error("--refresh-view cannot be combined with other actions")
    if args.dry_run and (args.init_schema or args.reset_schema):
        parser.error("--dry-run cannot be combined with --init-schema or --reset-schema")

    if args.init_schema or args.reset_schema:
        engine = create_local_engine()
        try:
            if args.reset_schema:
                reset_schema(engine)
                logger.info("Coral database schema reset")
            else:
                create_schema(engine)
                logger.info("Database schema initialized")
        finally:
            engine.dispose()
        return

    report_dir = Path(os.environ.get("REPORT_DIR", "/data/reports"))
    incoming_dir = Path(os.environ.get("REPORT_INCOMING_DIR", report_dir / "incoming"))
    processed_dir = Path(os.environ.get("REPORT_PROCESSED_DIR", report_dir / "processed"))
    report_date_override = args.date or os.environ.get("REPORT_DATE") or None

    if args.pending_only and args.file:
        parser.error("--pending-only cannot be combined with --file")

    if args.download_only:
        if not os.environ.get("CORAL_LOGIN") or not os.environ.get("CORAL_PASSWORD"):
            parser.error("CORAL_LOGIN and CORAL_PASSWORD are required for --download-only")
        report_format = get_report_format(parser)
        ext = ".json" if report_format == "json" else ".xlsx"
        incoming_dir.mkdir(parents=True, exist_ok=True)
        report_date = parse_report_date(report_date_override or date.today().isoformat(), None)
        report_path = incoming_dir / f"{report_date.isoformat()}{ext}"
        if report_path.exists():
            raise FileExistsError(f"Report already exists in incoming queue: {report_path}")
        report_contents, _ = fetch_report_bytes(report_date, report_format)
        temp_path = report_path.with_name(f".{report_path.name}.part")
        temp_path.write_bytes(report_contents)
        temp_path.replace(report_path)
        logger.info("Downloaded %d bytes to %s", len(report_contents), report_path)
        return

    if args.refresh_view:
        engine = create_local_engine()
        try:
            refresh_stats_materialized_view(engine)
        finally:
            engine.dispose()
        return

    incoming_dir.mkdir(parents=True, exist_ok=True)
    processed_dir.mkdir(parents=True, exist_ok=True)
    engine = create_local_engine()
    try:
        pending_reports = []
        if not args.file:
            pending_reports = sorted(
                path
                for path in incoming_dir.iterdir()
                if path.is_file() and path.suffix.lower() in {".json", ".xlsx"}
            )
            imported_reports = []
            if pending_reports:
                action = "Dry-running" if args.dry_run else "Processing"
                logger.info("%s %d pending report(s) from %s", action, len(pending_reports), incoming_dir)
            for report_path in pending_reports:
                report_date = parse_report_date(report_path.name, report_date_override)
                if args.dry_run:
                    dry_run_report_bytes(engine, report_path.read_bytes(), report_path.name, report_date)
                else:
                    row_count = import_report(engine, report_path, report_date)
                    imported_reports.append((report_path, report_date, row_count))
            if imported_reports:
                refresh_stats_materialized_view(engine)
                archive_imported_reports(imported_reports, processed_dir)

        if args.pending_only:
            if not pending_reports:
                logger.info("No pending reports found in %s", incoming_dir)
            return

        if args.file:
            report_path = Path(args.file).expanduser().resolve(strict=True)
            report_date = parse_report_date(report_path.name, report_date_override)
            if args.dry_run:
                dry_run_report_bytes(engine, report_path.read_bytes(), report_path.name, report_date)
            else:
                row_count = import_report(engine, report_path, report_date)
                refresh_stats_materialized_view(engine)
                archive_imported_reports([(report_path, report_date, row_count)], processed_dir)
            return

        report_format = get_report_format(parser)
        report_date = parse_report_date(report_date_override or date.today().isoformat(), None)
        if not os.environ.get("CORAL_LOGIN") or not os.environ.get("CORAL_PASSWORD"):
            parser.error("CORAL_LOGIN and CORAL_PASSWORD are required to download a report")
        report_contents, ext = fetch_report_bytes(report_date, report_format)
        report_path = incoming_dir / f"{report_date.isoformat()}{ext}"
        logger.info("Downloaded %d bytes for %s", len(report_contents), report_date)
        if args.dry_run:
            dry_run_report_bytes(engine, report_contents, report_path.name, report_date)
            return
        temp_path = report_path.with_name(f".{report_path.name}.part")
        temp_path.write_bytes(report_contents)
        temp_path.replace(report_path)
        row_count = import_report(engine, report_path, report_date)
        refresh_stats_materialized_view(engine)
        archive_imported_reports([(report_path, report_date, row_count)], processed_dir)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
