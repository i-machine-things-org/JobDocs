"""
SQLite-backed search index for job folders and blueprint files.

Stored in the user's app data dir (per-machine). WAL mode allows concurrent
reads during background writes. Incremental updates only re-index directories
whose mtime has changed since the last run.
"""

import json
import logging
import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from shared.utils import is_reparse_point

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY,
    prefix      TEXT    NOT NULL DEFAULT '',
    customer    TEXT    NOT NULL,
    job_number  TEXT    NOT NULL DEFAULT '',
    description TEXT    NOT NULL DEFAULT '',
    drawings    TEXT    NOT NULL DEFAULT '',
    po_number   TEXT    NOT NULL DEFAULT '',
    path        TEXT    NOT NULL,
    mtime       REAL    NOT NULL,
    UNIQUE(prefix, path)
);

CREATE TABLE IF NOT EXISTS bp_files (
    id          INTEGER PRIMARY KEY,
    prefix      TEXT    NOT NULL,
    customer    TEXT    NOT NULL,
    filename    TEXT    NOT NULL,
    name_no_ext TEXT    NOT NULL,
    dir_path    TEXT    NOT NULL,
    rel_path    TEXT    NOT NULL,
    mtime       REAL    NOT NULL,
    UNIQUE(prefix, dir_path, filename)
);

CREATE TABLE IF NOT EXISTS quotes (
    id          INTEGER PRIMARY KEY,
    prefix      TEXT    NOT NULL DEFAULT '',
    customer    TEXT    NOT NULL,
    quote_name  TEXT    NOT NULL DEFAULT '',
    path        TEXT    NOT NULL,
    mtime       REAL    NOT NULL,
    UNIQUE(prefix, path)
);

CREATE TABLE IF NOT EXISTS indexed_dirs (
    dir_path    TEXT    NOT NULL,
    prefix      TEXT    NOT NULL DEFAULT '',
    kind        TEXT    NOT NULL DEFAULT '',
    mtime       REAL    NOT NULL,
    indexed_at  REAL    NOT NULL,
    PRIMARY KEY (dir_path, prefix, kind)
);

CREATE TABLE IF NOT EXISTS secondary_files (
    id          INTEGER PRIMARY KEY,
    root        TEXT    NOT NULL,
    filename    TEXT    NOT NULL,
    dir_path    TEXT    NOT NULL,
    mtime       REAL    NOT NULL,
    UNIQUE(root, dir_path, filename)
);

CREATE INDEX IF NOT EXISTS idx_jobs_number      ON jobs(job_number  COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_jobs_cust        ON jobs(customer    COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_jobs_desc        ON jobs(description COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_jobs_draw        ON jobs(drawings    COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_jobs_cust_prefix ON jobs(customer, prefix);
CREATE INDEX IF NOT EXISTS idx_bp_filename      ON bp_files(filename COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_bp_cust          ON bp_files(customer COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_quotes_name      ON quotes(quote_name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_quotes_cust      ON quotes(customer   COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_secondary_name   ON secondary_files(filename COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_secondary_root   ON secondary_files(root);
"""

_MIGRATION_V1 = """
BEGIN;
CREATE TABLE jobs_v1 (
    id          INTEGER PRIMARY KEY,
    prefix      TEXT    NOT NULL DEFAULT '',
    customer    TEXT    NOT NULL,
    job_number  TEXT    NOT NULL DEFAULT '',
    description TEXT    NOT NULL DEFAULT '',
    drawings    TEXT    NOT NULL DEFAULT '',
    path        TEXT    NOT NULL,
    mtime       REAL    NOT NULL,
    UNIQUE(prefix, path)
);
INSERT OR IGNORE INTO jobs_v1
    SELECT id, prefix, customer, job_number, description, drawings, path, mtime
    FROM jobs;
DROP TABLE jobs;
ALTER TABLE jobs_v1 RENAME TO jobs;

CREATE TABLE bp_files_v1 (
    id          INTEGER PRIMARY KEY,
    prefix      TEXT    NOT NULL,
    customer    TEXT    NOT NULL,
    filename    TEXT    NOT NULL,
    name_no_ext TEXT    NOT NULL,
    dir_path    TEXT    NOT NULL,
    rel_path    TEXT    NOT NULL,
    mtime       REAL    NOT NULL,
    UNIQUE(prefix, dir_path, filename)
);
INSERT OR IGNORE INTO bp_files_v1
    SELECT id, prefix, customer, filename, name_no_ext, dir_path, rel_path, mtime
    FROM bp_files;
DROP TABLE bp_files;
ALTER TABLE bp_files_v1 RENAME TO bp_files;

CREATE INDEX IF NOT EXISTS idx_jobs_number      ON jobs(job_number  COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_jobs_cust        ON jobs(customer    COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_jobs_desc        ON jobs(description COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_jobs_draw        ON jobs(drawings    COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_jobs_cust_prefix ON jobs(customer, prefix);
CREATE INDEX IF NOT EXISTS idx_bp_filename      ON bp_files(filename COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_bp_cust          ON bp_files(customer COLLATE NOCASE);

PRAGMA user_version = 1;
COMMIT;
"""

_MIGRATION_V2 = """
BEGIN;
DROP TABLE IF EXISTS indexed_dirs;
CREATE TABLE indexed_dirs (
    dir_path    TEXT    NOT NULL,
    prefix      TEXT    NOT NULL DEFAULT '',
    kind        TEXT    NOT NULL DEFAULT '',
    mtime       REAL    NOT NULL,
    indexed_at  REAL    NOT NULL,
    PRIMARY KEY (dir_path, prefix, kind)
);
PRAGMA user_version = 2;
COMMIT;
"""

_MIGRATION_V3 = """
BEGIN;
DELETE FROM indexed_dirs WHERE kind='cf';
PRAGMA user_version = 3;
COMMIT;
"""

_MIGRATION_V4 = """
BEGIN;
ALTER TABLE jobs ADD COLUMN po_number TEXT NOT NULL DEFAULT '';
DELETE FROM indexed_dirs WHERE kind='cf';
PRAGMA user_version = 4;
COMMIT;
"""

_MIGRATION_V5 = """
BEGIN;
DELETE FROM indexed_dirs WHERE kind IN ('cf', 'bp');
PRAGMA user_version = 5;
COMMIT;
"""

# _parse_job_folder() now keeps a sub-job suffix ('27173H_Bracket' -> '27173H',
# was '27173'). Job rows indexed before that still hold the truncated number,
# so force a cf re-index to re-parse them. bp rows don't use the parser.
_MIGRATION_V6 = """
BEGIN;
DELETE FROM indexed_dirs WHERE kind = 'cf';
PRAGMA user_version = 6;
COMMIT;
"""

_MAX_RESULTS = 500


def _norm_path(path: str) -> str:
    """Canonicalize a path string to the OS-native separator.

    os.path.join(base_dir, customer) preserves whatever separator style the
    source setting used -- e.g. Qt's QFileDialog.getExistingDirectory() always
    returns forward slashes, even on Windows, so a customer_files_dir picked
    via Settings' "Browse..." button ends up like "Z:/Customer Files". Sibling
    container paths built via pathlib.Path(...).parents always normalize to
    the OS-native separator ("Z:\\Customer Files\\..." on Windows). Without
    normalizing, these two representations of the same directory don't
    string-match, silently breaking the indexed_dirs staleness lookups below.
    """
    return os.path.normpath(path)


def _escape_like(term: str) -> str:
    """Escape SQL LIKE special characters so literal underscores and percent signs match.

    Uses backslash as the escape character — pair with ESCAPE '\\' in SQL.
    (_like_prefix uses '!' instead so Windows backslashes in paths are treated as literals.)
    """
    return term.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')


def _like_prefix(path: str) -> str:
    """Return a LIKE pattern (ESCAPE '!') matching path and all paths beneath it.

    Uses '!' as the escape character rather than '\\' because Windows paths
    contain backslashes that SQLite would otherwise consume as LIKE escape
    sequences, silently corrupting the match.
    """
    return path.replace('!', '!!').replace('%', '!%').replace('_', '!_') + os.sep + '%'


# A job folder's leading job number: the digit run, plus a one- or two-letter
# sub-job suffix (JobBOSS's "27173H") only when a separator or the end of the
# name follows it -- so "27173H_Bracket" keeps its suffix, while a free-form
# "12345Bracket" (no separator) still parses as 12345 + "Bracket".
_JOB_FOLDER_NUMBER_RE = re.compile(r'^\d+(?:[A-Za-z]{1,2}(?=$|[_\- ]))?')


def _parse_job_folder(dir_name: str) -> Tuple[str, str, List[str]]:
    """Extract (job_number, description, drawings) from a folder name.

    Handles underscore-separated names (12345_Desc_DWG-A) and free-form names
    that start with a job number but use spaces, dashes, or no separator
    (e.g. '12345 Bracket Assembly', '12345-Shaft'). A sub-job's letter
    suffix stays part of the job number ('27173H_Bracket' -> '27173H'), so
    it can match JobBOSS's own Job value (CodeRabbit, PR #360).
    """
    m = _JOB_FOLDER_NUMBER_RE.match(dir_name)
    if not m:
        return '', dir_name, []
    job_number = m.group(0)
    remainder = dir_name[m.end():].lstrip('_- ')

    if not remainder:
        return job_number, '', []

    if '_' in remainder:
        parts = remainder.split('_')
        if '-' in parts[-1]:
            drawings = [d.strip() for d in parts[-1].split('-') if d.strip()]
            desc = ' '.join(parts[:-1])
        else:
            drawings = []
            desc = ' '.join(parts)
    else:
        drawings = []
        desc = remainder

    return job_number, desc, drawings


class SearchIndex:
    """Persistent search index over job folders and blueprint files."""

    def __init__(self, db_path: Path):
        self._db_path = db_path
        self._init_db()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _connect(self, timeout: float = 10.0) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=timeout)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_db(self) -> None:
        try:
            with closing(self._connect()) as conn:
                with conn:
                    conn.executescript(_SCHEMA)
                    self._migrate(conn)
        except sqlite3.Error as exc:
            logger.error("search_index: failed to initialise DB: %s", exc)
            raise

    def _migrate(self, conn: sqlite3.Connection) -> None:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version >= 6:
            return
        if version < 1:
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='jobs'"
            ).fetchone()
            if row and 'UNIQUE(path)' in (row[0] or ''):
                logger.info("search_index: migrating schema to v1 (prefix-aware UNIQUE constraints)")
                conn.executescript(_MIGRATION_V1)
            else:
                conn.execute("PRAGMA user_version = 1")
        if version < 2:
            logger.info("search_index: migrating schema to v2 (kind-aware indexed_dirs)")
            conn.executescript(_MIGRATION_V2)
        if version < 3:
            logger.info("search_index: migrating schema to v3 (quotes table, force re-index)")
            conn.executescript(_MIGRATION_V3)
        if version < 4:
            cols = [row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()]
            if 'po_number' not in cols:
                logger.info("search_index: migrating schema to v4 (po_number column, force re-index)")
                conn.executescript(_MIGRATION_V4)
            else:
                # Column already present (e.g. a database that reached this
                # state outside the normal migration path) — still force a
                # re-index so any customers indexed before po_number existed
                # get backfilled, not left with an empty value forever.
                conn.execute("DELETE FROM indexed_dirs WHERE kind='cf'")
                conn.execute("PRAGMA user_version = 4")
        if version < 5:
            # Force a clean re-index (both cf and bp) so any indexed_dirs rows
            # written before path normalization was fixed (see _norm_path) get
            # rebuilt under consistent separators -- including bp rows, which
            # the customer-purge cleanup in the bp loop also matched via a
            # LIKE prefix built from the same unnormalized base_dir. Also
            # covers any cf customer indexed between the po_number/V4
            # migration and the later PO-vs-legacy detection refinements
            # (same file, no version bump at the time), which now get the
            # fully-corrected discovery logic too.
            logger.info("search_index: migrating schema to v5 (normalized paths, force re-index)")
            conn.executescript(_MIGRATION_V5)
        if version < 6:
            logger.info("search_index: migrating schema to v6 (sub-job suffixes, force cf re-index)")
            conn.executescript(_MIGRATION_V6)

    def _dir_mtime(self, path: str) -> float:
        try:
            return os.path.getmtime(path)
        except OSError:
            return 0.0

    def _is_stale(
        self, conn: sqlite3.Connection, dir_path: str, prefix: str, kind: str, *, recursive: bool = False
    ) -> bool:
        if recursive:
            return self._is_stale_recursive(conn, dir_path, prefix, kind)
        current = self._dir_mtime(dir_path)
        row = conn.execute(
            "SELECT mtime FROM indexed_dirs WHERE dir_path=? AND prefix=? AND kind=?",
            (dir_path, prefix, kind),
        ).fetchone()
        return row is None or current != row['mtime']

    def _is_stale_recursive(self, conn: sqlite3.Connection, dir_path: str, prefix: str, kind: str) -> bool:
        """Walk the subtree and short-circuit on the first directory modified after
        indexed_at.  Avoids computing a global max-mtime on every launch.
        """
        row = conn.execute(
            "SELECT indexed_at FROM indexed_dirs WHERE dir_path=? AND prefix=? AND kind=?",
            (dir_path, prefix, kind),
        ).fetchone()
        if row is None:
            return True
        indexed_at: float = row['indexed_at']
        try:
            if os.path.getmtime(dir_path) > indexed_at:
                return True
            for root, dirs, _ in os.walk(dir_path):
                for d in dirs:
                    try:
                        if os.path.getmtime(os.path.join(root, d)) > indexed_at:
                            return True
                    except OSError:
                        pass
            return False
        except OSError:
            return True

    def _mark_indexed(
        self, conn: sqlite3.Connection, dir_path: str, prefix: str, kind: str, *, recursive: bool = False
    ) -> None:
        # For recursive dirs, store wall-clock time as mtime so the _is_stale
        # non-recursive path still has a sensible value if the same row is ever
        # reused.  _is_stale_recursive uses indexed_at directly, not mtime.
        mtime = time.time() if recursive else self._dir_mtime(dir_path)
        conn.execute(
            """INSERT INTO indexed_dirs(dir_path, prefix, kind, mtime, indexed_at)
               VALUES(?,?,?,?,?)
               ON CONFLICT(dir_path, prefix, kind)
               DO UPDATE SET mtime=excluded.mtime, indexed_at=excluded.indexed_at""",
            (dir_path, prefix, kind, mtime, time.time()),
        )

    # ------------------------------------------------------------------
    # Indexing
    # ------------------------------------------------------------------

    def update(
        self,
        cf_dirs: List[Tuple[str, str]],
        bp_dirs: List[Tuple[str, str]],
        app_context,
        progress: Optional[Callable[[str], None]] = None,
        cancelled: Optional[Callable[[], bool]] = None,
    ) -> None:
        """Incrementally update the index. Only stale directories are re-indexed."""

        def _emit(msg: str) -> None:
            if progress:
                progress(msg)

        def _cancelled() -> bool:
            return bool(cancelled and cancelled())

        # Duplicate prefixes within cf_dirs or bp_dirs would cause DELETE
        # statements scoped by prefix to silently wipe rows from the other root.
        cf_prefixes_seen: set = set()
        for prefix, _ in cf_dirs:
            if prefix in cf_prefixes_seen:
                logger.error(
                    "search_index: duplicate cf prefix %r in cf_dirs — aborting update to prevent data loss",
                    prefix,
                )
                return
            cf_prefixes_seen.add(prefix)
        bp_prefixes_seen: set = set()
        for prefix, _ in bp_dirs:
            if prefix in bp_prefixes_seen:
                logger.error(
                    "search_index: duplicate bp prefix %r in bp_dirs — aborting update to prevent data loss",
                    prefix,
                )
                return
            bp_prefixes_seen.add(prefix)

        readonly = app_context.is_readonly()

        try:
            with closing(self._connect()) as conn, conn:
                # Purge rows for prefixes that are no longer in config so stale
                # data from removed directories does not persist indefinitely.
                all_cf_prefixes = cf_prefixes_seen
                all_bp_prefixes = bp_prefixes_seen

                if all_cf_prefixes:
                    _ph = ','.join('?' * len(all_cf_prefixes))
                    conn.execute(
                        f"DELETE FROM jobs WHERE prefix NOT IN ({_ph})",  # nosec B608  # noqa: S608
                        tuple(all_cf_prefixes),
                    )
                    conn.execute(
                        f"DELETE FROM indexed_dirs WHERE kind='cf' AND prefix NOT IN ({_ph})",  # nosec B608  # noqa: S608, E501
                        tuple(all_cf_prefixes),
                    )
                    conn.execute(
                        f"DELETE FROM quotes WHERE prefix NOT IN ({_ph})",  # nosec B608  # noqa: S608
                        tuple(all_cf_prefixes),
                    )
                else:
                    conn.execute("DELETE FROM jobs")
                    conn.execute("DELETE FROM indexed_dirs WHERE kind='cf'")
                    conn.execute("DELETE FROM quotes")

                if all_bp_prefixes:
                    _ph = ','.join('?' * len(all_bp_prefixes))
                    conn.execute(
                        f"DELETE FROM bp_files WHERE prefix NOT IN ({_ph})",  # nosec B608  # noqa: S608
                        tuple(all_bp_prefixes),
                    )
                    conn.execute(
                        f"DELETE FROM indexed_dirs WHERE kind='bp' AND prefix NOT IN ({_ph})",  # nosec B608  # noqa: S608, E501
                        tuple(all_bp_prefixes),
                    )
                else:
                    conn.execute("DELETE FROM bp_files")
                    conn.execute("DELETE FROM indexed_dirs WHERE kind='bp'")

                # --- Customer files dirs ---
                for prefix, base_dir in cf_dirs:
                    if _cancelled():
                        return
                    try:
                        customers = [
                            d for d in os.listdir(base_dir)
                            if os.path.isdir(os.path.join(base_dir, d))
                            and not (readonly and is_reparse_point(os.path.join(base_dir, d)))
                        ]
                    except OSError:
                        continue

                    # Purge rows for customers that no longer exist on disk.
                    if not _cancelled():
                        customer_set = set(customers)
                        if customer_set:
                            placeholders = ','.join('?' * len(customer_set))
                            conn.execute(
                                f"DELETE FROM jobs WHERE prefix=? AND customer NOT IN ({placeholders})",  # nosec B608  # noqa: S608, E501
                                (prefix, *customer_set),
                            )
                            conn.execute(
                                f"DELETE FROM quotes WHERE prefix=? AND customer NOT IN ({placeholders})",  # nosec B608  # noqa: S608, E501
                                (prefix, *customer_set),
                            )
                        else:
                            conn.execute("DELETE FROM jobs WHERE prefix=?", (prefix,))
                            conn.execute("DELETE FROM quotes WHERE prefix=?", (prefix,))

                    for customer in customers:
                        if _cancelled():
                            return
                        customer_path = _norm_path(os.path.join(base_dir, customer))

                        # Cheap precheck using previously indexed container dirs
                        # before calling the expensive find_job_folders.
                        prev_containers = {
                            row[0] for row in conn.execute(
                                "SELECT dir_path FROM indexed_dirs"
                                " WHERE prefix=? AND kind=? AND dir_path LIKE ? ESCAPE '!'",
                                (prefix, 'cf', _like_prefix(customer_path)),
                            )
                        }
                        if not any(self._is_stale(conn, d, prefix, 'cf') for d in prev_containers | {customer_path}):
                            continue

                        # Discover jobs to get the actual container dirs (the subdirs
                        # that hold job folders). Checking these — not just the customer
                        # root — detects new/deleted jobs inside existing subdirs.
                        scan_errors: List[Exception] = []
                        po_containers: List[str] = []
                        try:
                            jobs = app_context.find_job_folders(
                                customer_path, errors=scan_errors, include_po_number=True,
                                containers=po_containers,
                            )
                        except OSError as exc:
                            logger.warning("search_index: find_job_folders(%s): %s", customer_path, exc)
                            continue  # preserve existing rows on scan failure
                        if scan_errors:
                            logger.warning(
                                "search_index: find_job_folders(%s) partial scan"
                                " (%d error(s)); preserving existing rows",
                                customer_path, len(scan_errors),
                            )
                            continue

                        # Track customer_path itself plus all ancestor dirs between
                        # it and each job_docs_path so PO-level dirs are recorded
                        # in indexed_dirs. customer_path must be included so the
                        # precheck can confirm it was indexed and avoid calling
                        # find_job_folders every run.
                        # po_containers additionally covers PO folders that matched
                        # the naming convention but currently hold zero jobs --
                        # without them, an empty PO container is never recorded, so
                        # a job created in it later goes undetected by is_fully_covered().
                        # Also track the quotes dir so a new quote folder triggers
                        # re-indexing even when no job folders changed.
                        customer_p = Path(customer_path)
                        container_dirs: set = {customer_path, *po_containers}
                        for _, job_docs_path, _ in jobs:
                            for p in Path(job_docs_path).parents:
                                if p == customer_p:
                                    break
                                container_dirs.add(str(p))
                        quote_folder_path = app_context.get_setting('quote_folder_path', 'Quotes')
                        quotes_dir = os.path.join(customer_path, quote_folder_path)
                        if os.path.isdir(quotes_dir):
                            container_dirs.add(quotes_dir)
                        all_containers = container_dirs | prev_containers

                        if not any(self._is_stale(conn, d, prefix, 'cf') for d in all_containers):
                            continue

                        _emit(f"Indexing {customer}…")

                        # Accumulate new rows before touching the DB so a cancelled
                        # fallback scan never leaves the customer with zero rows.
                        new_job_rows = []
                        scan_cancelled = False
                        scan_failed = False

                        for dir_name, job_docs_path, po_number in jobs:
                            if not dir_name or not dir_name[0].isdigit():
                                continue
                            job_number, desc, drawings = _parse_job_folder(dir_name)
                            try:
                                mtime = os.path.getmtime(job_docs_path)
                            except OSError:
                                continue
                            new_job_rows.append((
                                prefix, customer, job_number, desc,
                                ','.join(drawings), po_number, job_docs_path, mtime,
                            ))

                        if not jobs:
                            # find_job_folders requires a specific subfolder structure.
                            # When none is found, scan the customer directory directly so
                            # customers with non-standard layouts are still indexed.
                            try:
                                for item in os.listdir(customer_path):
                                    if _cancelled():
                                        scan_cancelled = True
                                        break
                                    if not item or not item[0].isdigit():
                                        continue
                                    item_path = os.path.join(customer_path, item)
                                    if not os.path.isdir(item_path):
                                        continue
                                    job_number, desc, drawings = _parse_job_folder(item)
                                    try:
                                        mtime = os.path.getmtime(item_path)
                                    except OSError:
                                        continue
                                    new_job_rows.append((
                                        prefix, customer, job_number, desc,
                                        ','.join(drawings), '', item_path, mtime,
                                    ))
                            except OSError as exc:
                                scan_failed = True
                                logger.warning("search_index: fallback scan(%s): %s", customer_path, exc)

                        if not scan_cancelled and not scan_failed:
                            conn.execute(
                                "DELETE FROM jobs WHERE customer=? AND prefix=?",
                                (customer, prefix),
                            )
                            conn.executemany(
                                """INSERT OR REPLACE INTO jobs
                                   (prefix, customer, job_number, description, drawings, po_number, path, mtime)
                                   VALUES(?,?,?,?,?,?,?,?)""",
                                new_job_rows,
                            )

                            # Index quotes for this customer.
                            new_quote_rows = []
                            quote_scan_cancelled = False
                            quote_scan_failed = False
                            if os.path.isdir(quotes_dir):
                                try:
                                    for item in os.listdir(quotes_dir):
                                        if _cancelled():
                                            quote_scan_cancelled = True
                                            break
                                        item_path = os.path.join(quotes_dir, item)
                                        if not os.path.isdir(item_path):
                                            continue
                                        try:
                                            mtime = os.path.getmtime(item_path)
                                        except OSError:
                                            continue
                                        new_quote_rows.append(
                                            (prefix, customer, item, item_path, mtime)
                                        )
                                except OSError as exc:
                                    quote_scan_failed = True
                                    logger.warning(
                                        "search_index: quote scan(%s): %s", quotes_dir, exc
                                    )
                            if not quote_scan_cancelled and not quote_scan_failed:
                                conn.execute(
                                    "DELETE FROM quotes WHERE customer=? AND prefix=?",
                                    (customer, prefix),
                                )
                                conn.executemany(
                                    """INSERT OR REPLACE INTO quotes
                                       (prefix, customer, quote_name, path, mtime)
                                       VALUES(?,?,?,?,?)""",
                                    new_quote_rows,
                                )

                            # Skip marking quotes_dir indexed if its scan failed
                            # or was cancelled so the next launch will retry it.
                            dirs_to_mark = container_dirs.copy()
                            if quote_scan_cancelled or quote_scan_failed:
                                dirs_to_mark.discard(quotes_dir)
                            for d in dirs_to_mark:
                                self._mark_indexed(conn, d, prefix, 'cf')

                            # Prune indexed_dirs rows for containers that no longer
                            # exist (deleted job folders). Without this, _is_stale()
                            # returns True for the missing path forever and the
                            # customer is re-indexed on every launch.
                            stale_containers = prev_containers - container_dirs
                            for d in stale_containers:
                                conn.execute(
                                    "DELETE FROM indexed_dirs WHERE dir_path=? AND prefix=? AND kind=?",
                                    (d, prefix, 'cf'),
                                )

                # --- Blueprint / IR dirs ---
                for prefix, base_dir in bp_dirs:
                    if _cancelled():
                        return
                    base_dir = _norm_path(base_dir)
                    try:
                        customers = [
                            d for d in os.listdir(base_dir)
                            if os.path.isdir(os.path.join(base_dir, d))
                            and not (readonly and is_reparse_point(os.path.join(base_dir, d)))
                        ]
                    except OSError:
                        continue

                    # Purge rows for customers that no longer exist on disk.
                    if not _cancelled():
                        customer_set = set(customers)
                        if customer_set:
                            placeholders = ','.join('?' * len(customer_set))
                            conn.execute(
                                f"DELETE FROM bp_files WHERE prefix=? AND customer NOT IN ({placeholders})",  # nosec B608  # noqa: S608, E501
                                (prefix, *customer_set),
                            )
                        else:
                            conn.execute("DELETE FROM bp_files WHERE prefix=?", (prefix,))

                        # Prune indexed_dirs rows for customer paths that disappeared.
                        prev_indexed = {
                            row[0] for row in conn.execute(
                                "SELECT dir_path FROM indexed_dirs"
                                " WHERE prefix=? AND kind=? AND dir_path LIKE ? ESCAPE '!'",
                                (prefix, 'bp', _like_prefix(base_dir)),
                            )
                        }
                        valid_paths = {_norm_path(os.path.join(base_dir, c)) for c in customer_set}
                        for stale_path in prev_indexed - valid_paths:
                            conn.execute(
                                "DELETE FROM indexed_dirs WHERE dir_path=? AND prefix=? AND kind=?",
                                (stale_path, prefix, 'bp'),
                            )

                    for customer in customers:
                        if _cancelled():
                            return
                        customer_path = _norm_path(os.path.join(base_dir, customer))

                        if not self._is_stale(conn, customer_path, prefix, 'bp', recursive=True):
                            continue

                        _emit(f"Indexing {prefix} files…")

                        # Collect rows before touching the DB so a cancelled walk
                        # never leaves the customer with zero indexed rows.
                        new_rows: List[Tuple] = []
                        completed = False
                        walk_failed = False

                        def _on_walk_error(err: OSError, _path: str = customer_path) -> None:
                            nonlocal walk_failed
                            walk_failed = True
                            logger.warning("search_index: os.walk(%s): %s", _path, err)

                        try:
                            for root, _dirs, files in os.walk(customer_path, onerror=_on_walk_error):
                                if _cancelled():
                                    break
                                rel_path = os.path.relpath(root, base_dir)
                                for filename in files:
                                    file_path = os.path.join(root, filename)
                                    try:
                                        mtime = os.path.getmtime(file_path)
                                    except OSError:
                                        continue
                                    new_rows.append((
                                        prefix, customer, filename,
                                        os.path.splitext(filename)[0],
                                        root, rel_path, mtime,
                                    ))
                            else:
                                completed = True
                        except OSError as exc:
                            walk_failed = True
                            logger.warning("search_index: os.walk(%s): %s", customer_path, exc)

                        completed = completed and not walk_failed

                        if completed:
                            conn.execute(
                                "DELETE FROM bp_files WHERE prefix=? AND customer=?",
                                (prefix, customer),
                            )
                            conn.executemany(
                                """INSERT OR REPLACE INTO bp_files
                                   (prefix, customer, filename, name_no_ext,
                                    dir_path, rel_path, mtime)
                                   VALUES(?,?,?,?,?,?,?)""",
                                new_rows,
                            )
                            self._mark_indexed(conn, customer_path, prefix, 'bp', recursive=True)

        except sqlite3.OperationalError as exc:
            if "database is locked" in str(exc).lower():
                # Another writer holds the lock — skip this update cycle.
                logger.warning("search_index: could not acquire write lock: %s", exc)
            else:
                logger.error("search_index: operational error during update: %s", exc)
                raise

    def update_secondary(
        self,
        locations: List[Tuple[str, str]],
        progress: Optional[Callable[[str], None]] = None,
        cancelled: Optional[Callable[[], bool]] = None,
    ) -> None:
        """Incrementally index configured Secondary Search Locations
        (locations: (label, root_path) pairs, same shape
        SearchModule._get_secondary_locations() returns).

        Mirrors bp_files' indexing shape (recurse the whole tree, one
        staleness unit per root) rather than jobs' (one unit per customer
        subfolder) -- there's no customer concept here, just an arbitrary
        admin-configured folder to walk in full. indexed_dirs rows use an
        empty prefix (dir_path alone -- the root's own path -- already
        uniquely identifies the row; there's no second axis like bp's
        per-customer prefix to disambiguate). The display label isn't
        stored here at all: it's resolved from the live
        'secondary_search_locations' setting at query time, so renaming a
        location in Settings doesn't require a re-index.
        """

        def _emit(msg: str) -> None:
            if progress:
                progress(msg)

        def _cancelled() -> bool:
            return bool(cancelled and cancelled())

        roots = {_norm_path(root) for _, root in locations}

        try:
            with closing(self._connect()) as conn, conn:
                if roots:
                    placeholders = ','.join('?' * len(roots))
                    conn.execute(
                        f"DELETE FROM secondary_files WHERE root NOT IN ({placeholders})",  # nosec B608  # noqa: S608, E501
                        tuple(roots),
                    )
                    conn.execute(
                        f"DELETE FROM indexed_dirs WHERE kind='sec' AND dir_path NOT IN ({placeholders})",  # nosec B608  # noqa: S608, E501
                        tuple(roots),
                    )
                else:
                    conn.execute("DELETE FROM secondary_files")
                    conn.execute("DELETE FROM indexed_dirs WHERE kind='sec'")

                for root in roots:
                    if _cancelled():
                        return
                    if not os.path.isdir(root):
                        continue
                    if not self._is_stale(conn, root, '', 'sec', recursive=True):
                        continue

                    _emit(f"Indexing {root}…")

                    # Accumulate rows before touching the DB so a cancelled
                    # walk never leaves this root with zero indexed rows.
                    new_rows: List[Tuple] = []
                    completed = False
                    walk_failed = False

                    def _on_walk_error(err: OSError, _path: str = root) -> None:
                        nonlocal walk_failed
                        walk_failed = True
                        logger.warning("search_index: os.walk(%s): %s", _path, err)

                    try:
                        for current_dir, _dirs, files in os.walk(root, onerror=_on_walk_error):
                            if _cancelled():
                                break
                            for filename in files:
                                file_path = os.path.join(current_dir, filename)
                                try:
                                    mtime = os.path.getmtime(file_path)
                                except OSError:
                                    continue
                                new_rows.append((root, filename, current_dir, mtime))
                        else:
                            completed = True
                    except OSError as exc:
                        walk_failed = True
                        logger.warning("search_index: os.walk(%s): %s", root, exc)

                    completed = completed and not walk_failed

                    if completed:
                        conn.execute("DELETE FROM secondary_files WHERE root=?", (root,))
                        conn.executemany(
                            """INSERT OR REPLACE INTO secondary_files
                               (root, filename, dir_path, mtime)
                               VALUES(?,?,?,?)""",
                            new_rows,
                        )
                        self._mark_indexed(conn, root, '', 'sec', recursive=True)

        except sqlite3.OperationalError as exc:
            if "database is locked" in str(exc).lower():
                logger.warning("search_index: could not acquire write lock for update_secondary: %s", exc)
            else:
                logger.error("search_index: operational error during update_secondary: %s", exc)
                raise

    def is_secondary_root_indexed(self, root: str) -> bool:
        """True if `root` has been indexed by update_secondary() at least
        once -- a cheap existence check only, not a live staleness
        re-verification.

        Deliberately NOT the same "confirmed unchanged since" check
        is_fully_covered() uses for cf/bp (an earlier version of this
        method did exactly that, via the same recursive-walk
        _is_stale(recursive=True) update_secondary() itself uses to
        decide whether to re-walk) -- that check costs the same
        directory-tree walk as the indexing it's supposedly avoiding
        (os.walk()'s underlying scandir() lists each directory's files
        too, even though only `dirs` gets examined), and this method is
        called on every single row selection, not once per search like
        is_fully_covered() is. On a real multi-year CNC share that made
        every click just as slow as the original live scan this feature
        replaced (user report). A result only a background re-index can
        resolve is acceptably stale between launches -- update_secondary()
        itself still does the real recursive staleness check, just off
        the GUI thread and once per launch (or manual rebuild) rather than
        once per click.
        """
        try:
            with closing(self._connect(timeout=2.0)) as conn:
                row = conn.execute(
                    "SELECT 1 FROM indexed_dirs WHERE dir_path=? AND kind='sec' LIMIT 1",
                    (_norm_path(root),),
                ).fetchone()
                return row is not None
        except sqlite3.Error:
            return False

    def find_secondary_file(self, terms: List[str], root: str) -> Optional[str]:
        """Return the path of the newest indexed secondary-location file
        under `root` whose filename contains any of `terms` as a
        case-insensitive substring, or None if there's no match.

        Only ever called after is_secondary_root_fresh(root) is True (see
        that method's docstring) -- an empty result here is trusted as a
        confirmed no-match, not "not indexed yet".
        """
        needles = [t for t in terms if t]
        if not needles:
            return None
        root = _norm_path(root)
        conditions = []
        params: list = [root]
        for term in needles:
            conditions.append("filename LIKE ? ESCAPE '\\' COLLATE NOCASE")
            params.append(f'%{_escape_like(term)}%')
        sql = (
            "SELECT dir_path, filename FROM secondary_files "  # nosec B608  # noqa: S608
            f"WHERE root=? AND ({' OR '.join(conditions)}) ORDER BY mtime DESC LIMIT 1"
        )
        with closing(self._connect(timeout=5.0)) as conn:
            row = conn.execute(sql, params).fetchone()
        if row is None:
            return None
        return os.path.join(row['dir_path'], row['filename'])

    def clear_all(self) -> bool:
        """Wipe every indexed row, including indexed_dirs's per-directory
        mtime bookkeeping, so the next update() treats every directory as
        never-indexed and does a full re-scan instead of skipping whatever
        it still believes is unchanged. For a manual "Rebuild Search Index"
        action, not routine use — update()'s normal incremental skip is what
        makes startup indexing cheap.

        Returns True if the tables were actually cleared, False if a
        concurrent writer held the lock and nothing was touched. The caller
        must check this before running update() — proceeding regardless
        would silently downgrade a requested full rebuild into an ordinary
        incremental scan, with no visible sign to the user that "rebuild"
        didn't actually happen.
        """
        try:
            with closing(self._connect()) as conn, conn:
                conn.execute("DELETE FROM jobs")
                conn.execute("DELETE FROM bp_files")
                conn.execute("DELETE FROM quotes")
                conn.execute("DELETE FROM secondary_files")
                conn.execute("DELETE FROM indexed_dirs")
            return True
        except sqlite3.OperationalError as exc:
            if "database is locked" in str(exc).lower():
                logger.warning("search_index: could not acquire write lock for clear_all: %s", exc)
                return False
            logger.error("search_index: operational error during clear_all: %s", exc)
            raise

    # ------------------------------------------------------------------
    # Querying
    # ------------------------------------------------------------------

    def is_populated(self) -> bool:
        """Return True if the index contains at least one job or blueprint file."""
        try:
            with closing(self._connect(timeout=2.0)) as conn:
                row = conn.execute(
                    "SELECT EXISTS(SELECT 1 FROM jobs LIMIT 1)"
                    " OR EXISTS(SELECT 1 FROM bp_files LIMIT 1)"
                ).fetchone()
                return bool(row[0])
        except sqlite3.Error:
            return False

    def is_fully_covered(
        self, cf_dirs: List[Tuple[str, str]], bp_dirs: List[Tuple[str, str]],
    ) -> bool:
        """Return True if every customer directory currently on disk under
        cf_dirs/bp_dirs has been indexed at least once.

        Lets a zero-result search trust the index instead of always falling
        back to a live filesystem walk: a customer folder is only marked in
        indexed_dirs once its scan completes successfully (update() skips
        marking it on cancellation/scan failure), so an unmarked customer
        means the index hasn't caught up to it at all yet — e.g. a folder
        created after the last background index run.

        A cheap existence check only, not a live staleness re-verification
        (no mtime comparison, no recursive walk at all): an earlier version
        used _is_stale()'s mtime check (recursively for bp, plus every
        previously-recorded PO-container row for cf), the same way
        update_secondary()'s own staleness check decides whether to re-walk
        a root -- same root cause already fixed there (see
        is_secondary_root_indexed()'s docstring). That ran on every
        *zero-result* search, which is common and expected when searching
        by a part/drawing number rather than a job number. Trades a real
        but narrow gap (a job/blueprint file added since the last
        successful background index pass is invisible to search until the
        next launch or a manual "Rebuild Search Index") for eliminating a
        multi-second stall on a very common search pattern — confirmed
        trade-off, not an oversight.

        Two more measured fixes layered on top of that same trade-off,
        against this app's real production index (~230 cf customers, ~150
        bp customers on a real mapped network drive): one indexed_dirs
        query per (prefix, kind) instead of one per customer (set
        membership in Python, not a query per row), and os.scandir() with
        DirEntry.is_dir() instead of os.listdir() + os.path.isdir() per
        entry -- the latter re-stats each entry individually (a separate
        network round trip per entry), while scandir() reuses the stat
        info the directory read already returned. 4.17s -> 1.0s -> 0.618s
        -> 0.006s across the three fixes, measured end to end on a
        zero-result search.

        Doesn't exclude reparse-point "customer" entries the way update()
        and find_job_folders()/find_quote_folders() now do (CodeRabbit, PR
        #315) — this method only decides whether to trust the index or fall
        back to a live scan; it never reads or exposes file content/names
        itself, and doesn't take app_context (so it has no is_readonly() to
        gate on without a signature change touching ~20 call sites). Left
        out of that fix's scope on that basis.
        """
        try:
            with closing(self._connect(timeout=2.0)) as conn:
                for kind, dirs in (('cf', cf_dirs), ('bp', bp_dirs)):
                    for prefix, base_dir in dirs:
                        try:
                            # scandir(), not listdir()+isdir(): isdir() on
                            # each entry re-stats it individually (a separate
                            # network round trip per entry on a mapped
                            # drive); scandir()'s DirEntry.is_dir() reuses
                            # the stat info the directory read already
                            # returned. Measured ~370ms -> ~1ms for this
                            # app's real customer/blueprint directory counts.
                            with os.scandir(base_dir) as it:
                                customers = [e.name for e in it if e.is_dir()]
                        except OSError:
                            continue
                        if not customers:
                            continue
                        # One query per (prefix, kind) rather than one per
                        # customer -- indexed_dirs also holds deeper
                        # container rows (PO subfolders, etc.) under the
                        # same (prefix, kind), but membership is all this
                        # needs, not an exact row count.
                        indexed_paths = {
                            row['dir_path'] for row in conn.execute(
                                "SELECT dir_path FROM indexed_dirs WHERE prefix=? AND kind=?",
                                (prefix, kind),
                            )
                        }
                        for customer in customers:
                            customer_path = _norm_path(os.path.join(base_dir, customer))
                            if customer_path not in indexed_paths:
                                return False
        except sqlite3.Error:
            return False
        return True

    # ------------------------------------------------------------------
    # Incremental updates
    # ------------------------------------------------------------------
    #
    # is_fully_covered() and the once-per-launch background indexer
    # (start_indexer() in modules/search/module.py, wired via
    # QTimer.singleShot(0, ...) in main.py) only prove a customer directory
    # was indexed *at some point* — not that the index reflects a job/quote
    # created after that pass. Job/quote creation call these right after a
    # successful create so the new entry is searchable immediately this
    # session, instead of being invisible to search until the app restarts.

    def add_job(
        self, prefix: str, customer: str, job_number: str, description: str,
        drawings: List[str], path: str, mtime: Optional[float] = None,
        *, po_number: str = '',
    ) -> None:
        """Incrementally add/update a single row in the jobs table.

        Safe to call even if the index has never been fully built — this
        just adds one row and does not touch indexed_dirs, so it never
        makes is_fully_covered() claim more coverage than actually exists.

        po_number is keyword-only so a positional 6th argument still binds
        to path, not po_number -- this method previously omitted po_number
        from the INSERT entirely, and since the insert is INSERT OR REPLACE
        keyed on UNIQUE(prefix, path), calling it for an already-indexed
        path silently wiped a real PO number back to '' (CodeRabbit, PR #317
        promotion review). update()'s full-index INSERT already writes
        po_number correctly; this mirrors that column order.
        """
        if mtime is None:
            mtime = self._dir_mtime(path)
        try:
            with closing(self._connect(timeout=2.0)) as conn, conn:
                conn.execute(
                    """INSERT OR REPLACE INTO jobs
                       (prefix, customer, job_number, description, drawings, po_number, path, mtime)
                       VALUES(?,?,?,?,?,?,?,?)""",
                    (prefix, customer, job_number, description, ','.join(drawings), po_number, path, mtime),
                )
        except sqlite3.Error as exc:
            logger.warning("search_index: add_job failed for %s/%s: %s", customer, job_number, exc)

    def add_quote(
        self, prefix: str, customer: str, quote_name: str, path: str,
        mtime: Optional[float] = None,
    ) -> None:
        """Incrementally add/update a single row in the quotes table. See add_job()."""
        if mtime is None:
            mtime = self._dir_mtime(path)
        try:
            with closing(self._connect(timeout=2.0)) as conn, conn:
                conn.execute(
                    """INSERT OR REPLACE INTO quotes
                       (prefix, customer, quote_name, path, mtime)
                       VALUES(?,?,?,?,?)""",
                    (prefix, customer, quote_name, path, mtime),
                )
        except sqlite3.Error as exc:
            logger.warning("search_index: add_quote failed for %s/%s: %s", customer, quote_name, exc)

    def find_job_by_number(self, job_number: str) -> Optional[Dict]:
        """Return the most recently indexed job with an exact (case-insensitive)
        job_number match, or None if there is confirmed no match. Used for
        duplicate-job checks, where a substring match (as in search_jobs)
        would be wrong.

        Raises sqlite3.Error on query failure so callers can distinguish a
        failed lookup (fall back to a filesystem scan) from a confirmed
        no-match (safe to treat as "not a duplicate").
        """
        with closing(self._connect(timeout=5.0)) as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE job_number = ? COLLATE NOCASE"
                " ORDER BY mtime DESC LIMIT 1",
                (job_number,),
            ).fetchone()

        if row is None:
            return None
        prefix = row['prefix']
        display_customer = f"[ITAR] {row['customer']}" if prefix == 'ITAR' else row['customer']
        return {'customer': display_customer, 'path': row['path']}

    def find_jobs_by_numbers(self, terms: List[Tuple[str, str]]) -> Dict[Tuple[str, str], Dict]:
        """Resolve many (customer, job_number) pairs to job folders at once
        (e.g. one Reports-tab export) without opening a separate connection
        per row. Returns a dict keyed by the exact pair given (case
        preserved) to {'customer', 'path'} for every pair a folder was found
        for; a pair with no match is simply absent, same "confirmed no
        match" semantics as find_job_by_number()'s None return.

        Each pair is scoped to its own customer folder name (CodeRabbit, PR
        #360), the same way find_blueprint_pdfs() scopes drawings: an
        unscoped "newest folder with this number" could pick a different
        customer's folder that happens to start with the same digits. Pass
        '' for customer to look up unscoped; that refuses a number whose
        matches span more than one customer instead of letting mtime pick
        one (same rule as _pick_unambiguous_blueprint_row()). Matches under
        the same customer name in both roots (standard and ITAR) are refused
        the same way (CodeRabbit, PR #360).

        'paths' lists every matching folder, newest first, all under that one
        customer and root: the index can lag a folder deleted since, so a
        caller that checks the disk tries the next one before giving up
        (CodeRabbit, PR #360). 'path' is paths[0].
        """
        unique = sorted({(c or '', jn) for c, jn in terms if jn})
        if not unique:
            return {}
        results: Dict[Tuple[str, str], Dict] = {}
        with closing(self._connect(timeout=5.0)) as conn:
            for customer, job_number in unique:
                query = "SELECT * FROM jobs WHERE job_number = ? COLLATE NOCASE"
                params: list = [job_number]
                if customer:
                    query += " AND customer = ? COLLATE NOCASE"
                    params.append(customer)
                query += " ORDER BY mtime DESC"
                rows = conn.execute(query, params).fetchall()
                if not rows or len({(row['customer'].casefold(), row['prefix']) for row in rows}) > 1:
                    continue
                row = rows[0]
                display_customer = f"[ITAR] {row['customer']}" if row['prefix'] == 'ITAR' else row['customer']
                results[(customer, job_number)] = {
                    'customer': display_customer,
                    'path': row['path'],
                    'paths': [r['path'] for r in rows],
                }
        return results

    @staticmethod
    def _pick_unambiguous_blueprint_row(rows: list):
        """Given every bp_files row matching one drawing's LIKE query
        (already ORDER BY mtime DESC), return the most recent one -- unless
        two or more of them belong to DIFFERENT customers, in which case
        return None rather than guess.

        A drawing-number substring is free-form (see find_blueprint_pdf()'s
        own docstring) and matched with no customer scoping at all, so two
        unrelated customers' blueprint folders can coincidentally both
        contain a file matching the same substring (confirmed finding,
        CodeRabbit review on PR #357: "Acme and Beta both have DWG-A.pdf"
        picked whichever had the later mtime, regardless of which
        customer's Job Report row was actually asking). Multiple matches
        under the SAME customer (e.g. "DWG-A rev1.pdf"/"DWG-A rev2.pdf")
        still resolve fine via most-recent-mtime; only a genuine
        between-customer coincidence now refuses to link rather than risk
        opening a different customer's file. The same customer name under
        both blueprint roots (standard and ITAR) is refused too (CodeRabbit,
        PR #360): mtime must not choose between roots either.
        """
        if not rows:
            return None
        if len({(row['customer'], row['prefix']) for row in rows}) > 1:
            return None
        return rows[0]

    def find_blueprint_pdf(self, drawing: str, customer: str = '') -> Optional[Dict]:
        """Return the most recently indexed blueprint PDF whose filename
        contains `drawing` as a case-insensitive substring, or None if
        there's confirmed no match (including an ambiguous between-customer
        match -- see _pick_unambiguous_blueprint_row()).

        Same "drawing number somewhere in the filename" convention
        modules/job/module.py's own pre-existing-drawing matcher already
        uses when linking a dropped/pre-existing blueprint into a new job
        (`if drawing_lower in bp_name and bp_name.endswith('.pdf')`) --
        there's no drawing-number-based naming/folder convention enforced
        anywhere, so a substring match against the free-form filename is
        the only thing to go on. Unlike search_bp() (generic substring
        search across every blueprint file, returning only a containing
        directory), this is scoped to PDFs specifically and returns the
        actual file path -- filename isn't part of search_bp()'s own return
        shape, only dir_path.

        customer, when given, scopes the query itself to that customer's own
        indexed blueprints (CodeRabbit follow-up, PR #357, discussion_r4894150639):
        _pick_unambiguous_blueprint_row() only refuses a match when the
        candidate rows span MORE than one distinct customer -- it has no way
        to know the match belongs to the WRONG single customer when only one
        customer's blueprints happen to match the substring at all (e.g.
        Acme's own PDF isn't indexed yet/exists only in its job folder, but
        Beta's happens to match the same drawing substring -- there's only
        one customer among the rows, so the ambiguity check never triggers,
        and Beta's PDF gets silently attributed to Acme's row). Scoping the
        WHERE clause to the caller's own customer closes that gap directly,
        rather than trying to detect it after the fact. Root (standard vs.
        ITAR) is deliberately NOT scoped here -- the caller (Job Report) has
        no ITAR flag on its own rows to pass down; see the caller's own
        docstring.
        """
        if not drawing:
            return None
        escaped = _escape_like(drawing)
        like = f'%{escaped}%'
        query = ("SELECT * FROM bp_files WHERE filename LIKE ? ESCAPE '\\' COLLATE NOCASE"
                 " AND filename LIKE '%.pdf' ESCAPE '\\' COLLATE NOCASE")
        params: list = [like]
        if customer:
            query += " AND customer = ? COLLATE NOCASE"
            params.append(customer)
        query += " ORDER BY mtime DESC"
        with closing(self._connect(timeout=5.0)) as conn:
            rows = conn.execute(query, params).fetchall()
        row = self._pick_unambiguous_blueprint_row(rows)
        if row is None:
            return None
        return {'path': os.path.join(row['dir_path'], row['filename'])}

    def find_blueprint_pdfs(self, terms: List[Tuple[str, str]]) -> Dict[Tuple[str, str], Dict]:
        """Batched form of find_blueprint_pdf() for resolving many
        (customer, drawing) pairs at once without opening a separate
        connection per row, same reasoning as find_jobs_by_numbers(). Each
        pair is scoped to its own customer independently -- same reasoning
        as find_blueprint_pdf()'s own customer parameter. Pass '' for
        customer to look up unscoped (matches the old behavior for that
        pair only). Returns a dict keyed by the exact (customer, drawing)
        pair given (case preserved) to {'path', 'paths'} for every pair a
        PDF was found for; a pair with no match (including an ambiguous
        between-customer or between-root match) is simply absent. 'paths'
        lists every match, newest first, so a caller that finds the newest
        deleted since indexing can try the next (CodeRabbit, PR #360).
        """
        unique = sorted({(c or '', d) for c, d in terms if d})
        if not unique:
            return {}
        results: Dict[Tuple[str, str], Dict] = {}
        with closing(self._connect(timeout=5.0)) as conn:
            for customer, drawing in unique:
                escaped = _escape_like(drawing)
                like = f'%{escaped}%'
                query = ("SELECT * FROM bp_files WHERE filename LIKE ? ESCAPE '\\' COLLATE NOCASE"
                         " AND filename LIKE '%.pdf' ESCAPE '\\' COLLATE NOCASE")
                params: list = [like]
                if customer:
                    query += " AND customer = ? COLLATE NOCASE"
                    params.append(customer)
                query += " ORDER BY mtime DESC"
                rows = conn.execute(query, params).fetchall()
                row = self._pick_unambiguous_blueprint_row(rows)
                if row is not None:
                    paths = [os.path.join(r['dir_path'], r['filename']) for r in rows]
                    results[(customer, drawing)] = {'path': paths[0], 'paths': paths}
        return results

    def search_jobs(
        self,
        term: str,
        search_customer: bool = True,
        search_job: bool = True,
        search_desc: bool = True,
        search_drawing: bool = True,
        job_numbers: Optional[Iterable[str]] = None,
    ) -> List[Dict]:
        """Search jobs table; returns up to _MAX_RESULTS results ordered by mtime.

        job_numbers, when given (the Search tab's Active Jobs Only set,
        uppercased), restricts matches to those job numbers inside the
        query itself, before LIMIT -- so the newest _MAX_RESULTS *eligible*
        jobs come back. Filtering afterwards could leave nothing when the
        limit was filled by newer jobs that aren't eligible (CodeRabbit,
        PR #360). json_each() keeps the whole set as one bound parameter,
        however many job numbers it holds.
        """
        escaped = _escape_like(term)
        like = f'%{escaped}%'
        conditions, params = [], []
        if search_customer:
            conditions.append("customer LIKE ? ESCAPE '\\' COLLATE NOCASE")
            params.append(like)
        if search_job:
            conditions.append("job_number LIKE ? ESCAPE '\\' COLLATE NOCASE")
            params.append(like)
        if search_desc:
            conditions.append("description LIKE ? ESCAPE '\\' COLLATE NOCASE")
            params.append(like)
        if search_drawing:
            conditions.append("drawings LIKE ? ESCAPE '\\' COLLATE NOCASE")
            params.append(like)
        if not conditions:
            return []
        job_number_filter = ''
        if job_numbers is not None:
            job_number_filter = "AND UPPER(TRIM(job_number)) IN (SELECT value FROM json_each(?)) "
            params.append(json.dumps(sorted(job_numbers)))

        sql = (
            f"SELECT * FROM jobs WHERE ({' OR '.join(conditions)}) {job_number_filter}"  # nosec B608  # noqa: S608
            f"ORDER BY mtime DESC LIMIT {_MAX_RESULTS}"
        )
        with closing(self._connect(timeout=5.0)) as conn:
            rows = conn.execute(sql, params).fetchall()

        results = []
        for row in rows:
            drawings = [d for d in row['drawings'].split(',') if d]
            prefix = row['prefix']
            display_customer = f"[ITAR] {row['customer']}" if prefix == 'ITAR' else row['customer']
            results.append({
                'date': datetime.fromtimestamp(row['mtime']),
                'customer': display_customer,
                'job_number': row['job_number'],
                'description': row['description'],
                'drawings': drawings,
                'po_number': row['po_number'],
                'path': row['path'],
            })
        return results

    def search_bp(self, term: str) -> List[Dict]:
        """Search blueprint files by filename; returns up to _MAX_RESULTS results."""
        escaped = _escape_like(term)
        like = f'%{escaped}%'
        sql = (
            f"SELECT * FROM bp_files WHERE filename LIKE ? ESCAPE '\\' COLLATE NOCASE "  # nosec B608  # noqa: S608
            f"ORDER BY mtime DESC LIMIT {_MAX_RESULTS}"
        )
        with closing(self._connect(timeout=5.0)) as conn:
            rows = conn.execute(sql, (like,)).fetchall()

        results = []
        for row in rows:
            prefix = row['prefix']
            customer = row['customer']
            if prefix and customer:
                display_customer = f"[{prefix}] {customer}"
            elif prefix:
                display_customer = f"[{prefix}]"
            else:
                display_customer = customer or ''
            results.append({
                'date': datetime.fromtimestamp(row['mtime']),
                'customer': display_customer,
                'job_number': row['name_no_ext'],
                'description': row['rel_path'] if row['rel_path'] != '.' else '',
                'drawings': [],
                'po_number': '',
                'path': row['dir_path'],
            })
        return results

    def search_quotes(self, term: str, search_customer: bool = True) -> List[Dict]:
        """Search quotes table; returns up to _MAX_RESULTS results ordered by mtime."""
        escaped = _escape_like(term)
        like = f'%{escaped}%'
        conditions, params = [], []
        if search_customer:
            conditions.append("customer LIKE ? ESCAPE '\\' COLLATE NOCASE")
            params.append(like)
        conditions.append("quote_name LIKE ? ESCAPE '\\' COLLATE NOCASE")
        params.append(like)

        sql = (
            f"SELECT * FROM quotes WHERE ({' OR '.join(conditions)}) "  # nosec B608  # noqa: S608
            f"ORDER BY mtime DESC LIMIT {_MAX_RESULTS}"
        )
        with closing(self._connect(timeout=5.0)) as conn:
            rows = conn.execute(sql, params).fetchall()

        results = []
        for row in rows:
            prefix = row['prefix']
            customer = row['customer']
            display_customer = (
                f"[ITAR Quote] {customer}" if prefix == 'ITAR' else f"[Quote] {customer}"
            )
            results.append({
                'date': datetime.fromtimestamp(row['mtime']),
                'customer': display_customer,
                'job_number': row['quote_name'],
                'description': '',
                'drawings': [],
                'po_number': '',
                'path': row['path'],
            })
        return results

    def job_count(self) -> int:
        """Return total number of indexed job rows."""
        try:
            with closing(self._connect(timeout=2.0)) as conn:
                return conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        except sqlite3.Error:
            return 0
