"""
Application context for sharing resources between core app and modules

The AppContext provides modules with access to shared application state,
settings, and common operations without tight coupling to the main window.
"""

import logging
import os
from pathlib import Path
from typing import Dict, Any, Callable, List, Optional, Tuple

from shared.utils import is_reparse_point

logger = logging.getLogger(__name__)


def _looks_like_po_typo(name: str, po_name_prefix: str, po_name_suffix: str) -> bool:
    """Return True if `name` looks like it was meant to match the PO folder
    naming convention but doesn't quite (e.g. "PO 1001" against prefix "PO-").

    Compares case-insensitively against the prefix/suffix stripped of
    trailing/leading separator punctuation, so a stray space or missing dash
    still gets flagged as a likely typo rather than an unrelated folder name.
    """
    if po_name_prefix:
        stripped = po_name_prefix.rstrip('-_ ').lower()
        if stripped and name.lower().lstrip().startswith(stripped):
            return True
    if po_name_suffix:
        stripped = po_name_suffix.lstrip('-_ ').lower()
        if stripped and name.lower().rstrip().endswith(stripped):
            return True
    return False


class AppContext:
    """
    Context object passed to all modules providing access to shared resources.

    This enables modules to:
    - Access application settings and history
    - Save settings and history
    - Log messages and show dialogs
    - Access shared data like customer lists
    """

    def __init__(
        self,
        settings: Dict[str, Any],
        history: Dict[str, Any],
        config_dir: Path,
        save_settings_callback: Callable[[], None],
        save_history_callback: Callable[[], None],
        log_message_callback: Callable[[str], None],
        show_error_callback: Callable[[str, str], None],
        show_info_callback: Callable[[str, str], None],
        get_customer_list_callback: Callable[[], List[str]],
        add_to_history_callback: Callable[[str, Dict[str, Any]], None],
        main_window: Optional[Any] = None,
        readonly_mode: bool = False
    ):
        """
        Initialize the application context.

        Args:
            settings: Application settings dictionary
            history: Application history dictionary
            config_dir: Path to configuration directory
            save_settings_callback: Function to save settings
            save_history_callback: Function to save history
            log_message_callback: Function to log messages
            show_error_callback: Function to show error dialogs
            show_info_callback: Function to show info dialogs
            get_customer_list_callback: Function to get customer list
            add_to_history_callback: Function to add to history
            main_window: Optional reference to main window for advanced use
            readonly_mode: True for a read-only (search-only) install — see
                main.py's _is_readonly_install(). Modules must check this
                (via the readonly_mode property or is_readonly()) before
                performing any filesystem write or persisted settings change,
                since a read-only install still loads the Search module.
        """
        self._settings = settings
        self._history = history
        self._config_dir = config_dir
        self._save_settings = save_settings_callback
        self._save_history = save_history_callback
        self._log_message = log_message_callback
        self._show_error = show_error_callback
        self._show_info = show_info_callback
        self._get_customer_list = get_customer_list_callback
        self._add_to_history = add_to_history_callback
        self._main_window = main_window
        self._print_provider = None
        self._readonly_mode = readonly_mode
        self._search_index = None
        self._search_index_failed = False

    @property
    def readonly_mode(self) -> bool:
        """True if this is a read-only (search-only) install.

        Modules must not perform filesystem writes (e.g. creating/linking
        files into shop directories) or persist settings changes when this
        is True.
        """
        return self._readonly_mode

    def is_readonly(self) -> bool:
        """Same as the readonly_mode property; provided for call-site clarity."""
        return self._readonly_mode

    @property
    def settings(self) -> Dict[str, Any]:
        """Get application settings dictionary"""
        return self._settings

    @property
    def history(self) -> Dict[str, Any]:
        """Get application history dictionary"""
        return self._history

    @property
    def config_dir(self) -> Path:
        """Get configuration directory path"""
        return self._config_dir

    @property
    def main_window(self) -> Optional[Any]:
        """Get reference to main window (use sparingly)"""
        return self._main_window

    def register_print_provider(self, provider) -> None:
        """Register a plugin as the active print provider.

        The provider must implement add_files_to_list(paths: list).
        If a provider is registered, print_files_with_dialog() delegates to it
        instead of using the built-in QPrintDialog.
        """
        self._print_provider = provider

    def get_print_provider(self):
        """Return the registered print provider, or None."""
        return self._print_provider

    def get_search_index(self):
        """Return the shared SearchIndex instance (lazily opened), or None if it
        could not be opened. Points at the same DB file the Search tab's
        background indexer maintains, so callers should check is_populated()
        before relying on results being complete.

        The index DB is a local performance cache under config_dir, not a
        write into shop job/blueprint directories — read-only mode restricts
        the latter, not the app's own local cache, so this is available on
        read-only installs too. A read-only kiosk that searches a large
        shared drive benefits the most from not re-walking the filesystem
        on every query.
        """
        if self._search_index is None and not self._search_index_failed:
            try:
                from core.search_index import SearchIndex
                self._search_index = SearchIndex(self._config_dir / 'search_index.db')
            except Exception as exc:
                logger.warning(
                    "get_search_index: could not open index DB (%s): %s", type(exc).__name__, exc
                )
                self._search_index_failed = True
        return self._search_index

    def save_settings(self):
        """Save application settings to disk.

        No-ops on a read-only (search-only) install. This is the central,
        defense-in-depth enforcement of readonly_mode: any module — including
        ones that forget to check readonly_mode/is_readonly() themselves, or
        a future/plugin module that never learns about it — is blocked here
        before it can bypass the restriction through the shared context.
        """
        if self._readonly_mode:
            logger.debug("save_settings: skipped (read-only install)")
            return
        self._save_settings()

    def save_history(self):
        """Save application history to disk. No-ops in read-only mode; see save_settings()."""
        if self._readonly_mode:
            logger.debug("save_history: skipped (read-only install)")
            return
        self._save_history()

    def log_message(self, message: str):
        """
        Log a message to the application log.

        Args:
            message: The message to log
        """
        self._log_message(message)

    def show_error(self, title: str, message: str):
        """
        Show an error dialog to the user.

        Args:
            title: Dialog title
            message: Error message
        """
        self._show_error(title, message)

    def show_info(self, title: str, message: str):
        """
        Show an information dialog to the user.

        Args:
            title: Dialog title
            message: Information message
        """
        self._show_info(title, message)

    def get_customer_list(self) -> List[str]:
        """
        Get list of customers from customer files directory.

        Returns:
            List of customer names
        """
        return self._get_customer_list()

    def add_to_history(self, entry_type: str, data: Dict[str, Any]):
        """
        Add an entry to the application history.

        Args:
            entry_type: Type of history entry (e.g., 'job', 'quote')
            data: Dictionary containing entry data
        """
        self._add_to_history(entry_type, data)

    def get_setting(self, key: str, default: Any = None) -> Any:
        """
        Get a setting value with optional default.

        Args:
            key: Setting key
            default: Default value if key not found

        Returns:
            Setting value or default
        """
        return self._settings.get(key, default)

    def set_setting(self, key: str, value: Any):
        """
        Set a setting value.

        Note: This does not automatically save settings.
        Call save_settings() to persist changes.

        Args:
            key: Setting key
            value: Setting value
        """
        self._settings[key] = value

    def get_directories(self, is_itar: bool) -> Tuple[Optional[str], Optional[str]]:
        """
        Get blueprints and customer files directories based on ITAR flag.

        Args:
            is_itar: Whether to get ITAR directories

        Returns:
            Tuple of (blueprints_dir, customer_files_dir)
        """
        if is_itar:
            return (
                self._settings.get('itar_blueprints_dir'),
                self._settings.get('itar_customer_files_dir')
            )
        return (
            self._settings.get('blueprints_dir'),
            self._settings.get('customer_files_dir')
        )

    def build_job_path(self, base_dir: str, customer: str, job_folder_name: str, po_number: str = '') -> Path:
        """
        Build job path based on the configured structure template.

        Args:
            base_dir: Base customer files directory
            customer: Customer name
            job_folder_name: Job folder name (e.g., "12345_Description_Drawing")
            po_number: Optional PO number for path template

        Returns:
            Path to the job folder
        """
        structure = self._settings.get('job_folder_structure', '{customer}/{po_number}/{job_folder}')

        # Replace placeholders
        path_str = (
            structure
            .replace('{customer}', customer)
            .replace('{job_folder}', job_folder_name)
            .replace('{po_number}', po_number)
        )

        # Clean up any double slashes from empty placeholders
        path_str = path_str.replace('//', '/')
        # Remove leading/trailing slashes
        path_str = path_str.strip('/')

        # Replace PO number placeholder if present
        if '{po_number}' in path_str:
            path_str = path_str.replace('{po_number}', po_number if po_number else '')

        return Path(base_dir) / path_str

    def find_job_folders(
        self,
        customer_path: str,
        *,
        errors: Optional[List[OSError]] = None,
        is_cancelled: Optional[Callable[[], bool]] = None,
        include_po_number: bool = False,
        containers: Optional[List[str]] = None,
        unrecognized: Optional[List[Tuple[str, str]]] = None,
    ) -> List[Tuple[str, ...]]:
        """
        Find all job folders in a customer directory.

        Args:
            customer_path: Path to customer directory
            errors: Optional list to collect OSErrors encountered
            is_cancelled: Optional callable polled inside the per-item scan
                loops (PO folders, job folders) so a caller running this on a
                background thread can make cancellation take effect promptly
                even mid-way through a single, large customer directory —
                not just between separate calls to this method.
            include_po_number: If True, each returned tuple is extended with
                the job's PO number (or '' if the structure has no PO folder,
                or the job doesn't sit inside one), i.e.
                (job_name, job_docs_path, po_number).
            containers: Optional list to collect every PO-container directory
                examined (matched the PO naming convention and exists), even
                one holding zero jobs right now. Callers that only derive
                container paths from returned jobs' ancestors (e.g. to decide
                what to mark "indexed") would otherwise never learn an empty
                PO container exists, so a job created in it later goes
                undetected.
            unrecognized: Optional list to collect (path, reason) tuples for
                entries under a PO-number base directory that neither match
                the PO naming convention nor look like a job folder (i.e. the
                name doesn't start with a digit). These are still returned in
                `jobs` as-is (unchanged existing behavior — callers that only
                accept digit-first names already filter them out downstream),
                but without this param they're silently dropped with no trace
                anywhere, so folders like a mistyped "PO 1001" (missing the
                dash) or unrelated clutter ("New folder") are invisible to
                the user. reason is 'near-miss PO folder' or
                'unrecognized folder'. Only populated for structures where
                {po_number} shares a segment with the PO container name — the
                only branch with a naming convention to compare against.

        Returns:
            List of (job_name, job_docs_path) tuples, or (job_name,
            job_docs_path, po_number) tuples if include_po_number is True.
        """
        if self.is_readonly() and is_reparse_point(customer_path):
            # A junction/symlink standing in for "customer_path" could target
            # an excluded ITAR directory; a caller (live search, indexing)
            # should already filter these out of its own customer listing
            # before reaching here, but this makes it unconditional rather
            # than depending on every current and future caller doing so
            # (CodeRabbit, PR #315).
            return []
        structure = self._settings.get('job_folder_structure', '{customer}/{job_folder}/job documents')
        logger.debug("find_job_folders: customer=%s structure=%s", customer_path, structure)

        cancelled = is_cancelled or (lambda: False)

        def _job(name: str, path: str, po_number: str = '') -> Tuple:
            return (name, path, po_number) if include_po_number else (name, path)

        after_customer = structure.split('{customer}/', 1)[-1] if '{customer}/' in structure else structure
        jobs = []

        if after_customer.startswith('{job_folder}/'):
            suffix = after_customer.replace('{job_folder}/', '', 1)
            try:
                # scandir(), not listdir() + a path-based isdir() per
                # entry: DirEntry.is_dir() reuses the stat info the
                # directory read already returned instead of re-stat'ing
                # each entry individually (a separate network round trip
                # per entry on a mapped drive) -- measured across every
                # real customer directory in one shop's production data:
                # ~22ms/customer average, this being the dominant per-
                # entry cost (user report, PR #367).
                with os.scandir(customer_path) as it:
                    for entry in it:
                        if cancelled():
                            break
                        try:
                            is_dir = entry.is_dir()
                        except OSError:
                            continue
                        if is_dir:
                            expected_docs_path = os.path.join(entry.path, suffix)
                            if os.path.exists(expected_docs_path):
                                jobs.append(_job(entry.name, expected_docs_path))
            except OSError as e:
                logger.debug("find_job_folders: OSError %s", e)
                if errors is not None:
                    errors.append(e)
        else:
            parts = after_customer.split('{job_folder}')
            if len(parts) == 2:
                prefix = parts[0].strip('/')
                suffix = parts[1].strip('/')

                if '{po_number}' in prefix:
                    # {po_number} may share a path segment with literal text
                    # (e.g. "job documents/PO-{po_number}"), so the text before
                    # it can be part of a directory name, not a full directory
                    # of its own. Split on the last '/' before the placeholder
                    # to separate the real directory path from the per-folder
                    # name prefix/suffix that must be matched against each
                    # PO directory's name rather than joined onto base_path.
                    po_idx = prefix.index('{po_number}')
                    dir_part = prefix[:po_idx]
                    suffix_part = prefix[po_idx + len('{po_number}'):]

                    if '/' in dir_part:
                        base_dir_part, po_name_prefix = dir_part.rsplit('/', 1)
                    else:
                        base_dir_part, po_name_prefix = '', dir_part

                    if '/' in suffix_part:
                        po_name_suffix, post_po = suffix_part.split('/', 1)
                    else:
                        po_name_suffix, post_po = suffix_part, ''

                    base_path = os.path.join(customer_path, base_dir_part) if base_dir_part else customer_path
                    if os.path.exists(base_path):
                        try:
                            # scandir(), not listdir() + a path-based
                            # isdir() per entry -- see the simpler branch
                            # above's identical comment. sorted() still
                            # needed: scandir()'s own entry order isn't
                            # guaranteed alphabetical the way the original
                            # sorted(os.listdir(...)) was.
                            with os.scandir(base_path) as it:
                                po_dir_entries = sorted(it, key=lambda e: e.name)
                            for po_entry in po_dir_entries:
                                if cancelled():
                                    break
                                po_dir = po_entry.name
                                po_path = po_entry.path
                                try:
                                    po_is_dir = po_entry.is_dir()
                                except OSError:
                                    po_is_dir = False
                                if not po_is_dir:
                                    continue

                                matches_po_name = (
                                    (not po_name_prefix or po_dir.startswith(po_name_prefix))
                                    and (not po_name_suffix or po_dir.endswith(po_name_suffix))
                                )
                                if (
                                    not matches_po_name
                                    and unrecognized is not None
                                    and not (po_dir and po_dir[0].isdigit())
                                ):
                                    # Doesn't match the PO convention and doesn't look like a
                                    # job folder either -- a folder that matches the PO
                                    # convention but is just empty/new isn't a naming problem,
                                    # so this only fires in the genuinely-ambiguous case.
                                    reason = (
                                        'near-miss PO folder'
                                        if _looks_like_po_typo(po_dir, po_name_prefix, po_name_suffix)
                                        else 'unrecognized folder'
                                    )
                                    unrecognized.append((po_path, reason))
                                handled_as_po_container = False
                                if matches_po_name:
                                    # Record po_path as soon as it's recognized as a PO
                                    # container, before checking sub_path -- an empty
                                    # PO folder with no post_po subdirectory yet (e.g.
                                    # "PO-1001" with no "job documents" inside) would
                                    # otherwise never be recorded, so a job created in
                                    # it later evades the search-index freshness check.
                                    if containers is not None:
                                        containers.append(po_path)
                                    sub_path = os.path.join(po_path, post_po) if post_po else po_path
                                    if os.path.exists(sub_path):
                                        handled_as_po_container = True
                                        if containers is not None:
                                            if sub_path != po_path:
                                                containers.append(sub_path)
                                        if (
                                            not po_name_prefix
                                            and not po_name_suffix
                                            and not post_po
                                            and suffix
                                            and os.path.exists(os.path.join(po_path, suffix))
                                        ):
                                            # When po_name_prefix, po_name_suffix, and post_po
                                            # are all empty, matches_po_name is always True and
                                            # sub_path == po_path, so this would otherwise be
                                            # treated as a PO container even when it's really a
                                            # legacy job folder holding the job-documents suffix
                                            # directly (pre-dates PO folders being added). Gated
                                            # on all three being empty so a genuine PO layout
                                            # with a named prefix/suffix or an intermediate path
                                            # segment (post_po) never gets an extra, incorrect
                                            # job entry for the PO folder itself. Only decidable
                                            # when suffix is non-empty; an empty suffix leaves
                                            # the two layouts genuinely ambiguous.
                                            jobs.append(_job(po_dir, os.path.join(po_path, suffix)))
                                        po_number_end = (
                                            len(po_dir) - len(po_name_suffix) if po_name_suffix else len(po_dir)
                                        )
                                        po_number = po_dir[len(po_name_prefix):po_number_end]
                                        with os.scandir(sub_path) as sub_it:
                                            sub_entries = sorted(sub_it, key=lambda e: e.name)
                                        for item_entry in sub_entries:
                                            if cancelled():
                                                break
                                            try:
                                                item_is_dir = item_entry.is_dir()
                                            except OSError:
                                                item_is_dir = False
                                            if item_is_dir:
                                                if suffix:
                                                    expected_docs_path = os.path.join(item_entry.path, suffix)
                                                    if os.path.exists(expected_docs_path):
                                                        jobs.append(
                                                            _job(item_entry.name, expected_docs_path, po_number)
                                                        )
                                                else:
                                                    jobs.append(_job(item_entry.name, item_entry.path, po_number))

                                if not handled_as_po_container:
                                    # Doesn't match the PO folder's naming convention (or its
                                    # expected sub-path is missing) — datasets that predate PO
                                    # folders being added have job folders sitting directly here
                                    # instead of nested one level down. Treat this entry as a job
                                    # folder itself so it isn't silently skipped. Still just the
                                    # two shallow os.listdir() calls above, no recursive walk.
                                    if suffix:
                                        expected_docs_path = os.path.join(po_path, suffix)
                                        if os.path.exists(expected_docs_path):
                                            jobs.append(_job(po_dir, expected_docs_path))
                                    else:
                                        jobs.append(_job(po_dir, po_path))
                        except OSError as e:
                            logger.debug("find_job_folders: OSError enumerating PO dirs: %s", e)
                            if errors is not None:
                                errors.append(e)
                else:
                    prefix_path = os.path.join(customer_path, prefix) if prefix else customer_path
                    if os.path.exists(prefix_path):
                        try:
                            with os.scandir(prefix_path) as it:
                                for entry in it:
                                    if cancelled():
                                        break
                                    try:
                                        is_dir = entry.is_dir()
                                    except OSError:
                                        continue
                                    if is_dir:
                                        if suffix:
                                            expected_docs_path = os.path.join(entry.path, suffix)
                                            if os.path.exists(expected_docs_path):
                                                jobs.append(_job(entry.name, expected_docs_path))
                                        else:
                                            jobs.append(_job(entry.name, entry.path))
                        except OSError as e:
                            logger.debug("find_job_folders: OSError: %s", e)
                            if errors is not None:
                                errors.append(e)

        logger.debug("find_job_folders: returning %d jobs from %s", len(jobs), customer_path)
        return jobs

    def find_quote_folders(
        self,
        customer_path: str,
        *,
        is_cancelled: Optional[Callable[[], bool]] = None,
    ) -> List[Tuple[str, str]]:
        """
        Find all quote folders in a customer directory.
        Quotes are located in customer/{quote_folder_path}/quote_folders

        Args:
            customer_path: Path to customer directory
            is_cancelled: Optional callable polled inside the item-scan loop
                so a caller running this on a background thread can make
                cancellation take effect promptly rather than only between
                separate calls to this method.

        Returns:
            List of (quote_name, quote_path) tuples
        """
        if self.is_readonly() and is_reparse_point(customer_path):
            return []  # see find_job_folders()'s equivalent guard
        quote_folder_path = self._settings.get('quote_folder_path', 'Quotes')
        quotes_dir = os.path.join(customer_path, quote_folder_path)

        cancelled = is_cancelled or (lambda: False)
        quotes = []

        if os.path.exists(quotes_dir):
            try:
                # scandir(), not listdir() + a path-based isdir() per
                # entry -- see find_job_folders()'s identical comment.
                with os.scandir(quotes_dir) as it:
                    for entry in it:
                        if cancelled():
                            break
                        try:
                            is_dir = entry.is_dir()
                        except OSError:
                            continue
                        if is_dir:
                            quotes.append((entry.name, entry.path))
            except OSError as e:
                logger.warning("find_quote_folders: OSError %s", e)

        return quotes
