# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 Device Dock Contributors
"""Live, non-invasive file browser for connected iPhones.

The browser is organised the way a phone is: Photos, Videos, Documents, Music and
Applications. Each category lists every matching item on the device instead of making the
user walk the on-device folder layout, and offers single/multiple selection, preview,
export, import (where iOS allows it) and delete.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk  # noqa: E402

from ..asyncutil import run_in_thread
from ..config import APP_CACHE_DIR
from ..devices import media_files
from ..models import human_size
from ..previews import PreviewCache, prepare_preview, stage_phone_file
from . import dialogs, selection
from .file_preview import FilePreviewPane
from .widgets import Space, caption, icon_text_button, scrolled


@dataclass(frozen=True)
class Category:
    id: str
    title: str
    icon: str


BROWSER_CATEGORIES = (
    Category("photos", "Photos", "image-x-generic-symbolic"),
    Category("videos", "Videos", "video-x-generic-symbolic"),
    Category("documents", "Documents", "x-office-document-symbolic"),
    Category("music", "Music", "audio-x-generic-symbolic"),
    Category("applications", "Applications", "application-x-executable-symbolic"),
)


class PhoneFilesBrowser(Gtk.Box):
    """Category browser for the phone media area and shared app Documents."""

    CATEGORIES = BROWSER_CATEGORIES

    def __init__(self, device) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.udid = device.udid
        self.device_name = device.display_name
        # A successful ideviceinfo session during discovery already proves that Lockdown
        # accepted this host's pair record. Avoid opening a second service just to ask again.
        self._pairing_verified = not bool(device.error)
        self.shared_apps: list[tuple[str, str]] = []
        self._apps_known = False
        self.category = BROWSER_CATEGORIES[0].id
        self.app_bundle: str | None = None
        # ``None`` means "not scanned yet"; an empty list is a real, empty result.
        self.device_entries: list[media_files.PhoneFile] | None = None
        self.app_entries: dict[str, list[media_files.PhoneFile]] = {}
        self.source_warning = ""
        self.blocked_message = ""
        self.preview_cache = PreviewCache(APP_CACHE_DIR)
        self._preview_path: str | None = None
        self._preview_job = None
        self._source_job = None
        self._source_generation = 0
        self._source_check_running = False
        self._scan_job = None
        self._scan_generation = 0
        self._scanning = False
        self._app_job = None
        self._app_generation = 0
        self._error_dialog: Adw.MessageDialog | None = None
        self._error_signature: tuple[str, str] | None = None

        self.preview = FilePreviewPane()

        # ------------------------------------------------------------ category sidebar
        self.category_list = Gtk.ListBox()
        self.category_list.add_css_class("navigation-sidebar")
        self.category_list.connect("row-selected", self._category_selected)
        self._changing_category = False

        # ------------------------------------------------------------ list header
        self.title_label = Gtk.Label(xalign=0)
        self.title_label.add_css_class("title-4")
        self.summary_label = caption("")
        titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        titles.append(self.title_label)
        titles.append(self.summary_label)
        self.refresh_button = Gtk.Button(icon_name="view-refresh-symbolic",
                                         tooltip_text="Rescan the iPhone")
        self.refresh_button.connect("clicked", lambda *_: self.retry_connection())
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=Space.S)
        header.append(titles)
        header.append(self.refresh_button)

        self.back_button = Gtk.Button(label="Back")
        self.back_button.add_css_class("flat")
        self.back_button.set_visible(False)
        self.back_button.connect("clicked", lambda *_: self._go_back())
        self.source_label = caption("")
        location = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=Space.S)
        location.append(self.back_button)
        location.append(self.source_label)

        self.search_entry = Gtk.SearchEntry(placeholder_text="Filter these items…", hexpand=True)
        self.search_entry.connect("search-changed", lambda *_: self._filter_rows())

        # ------------------------------------------------------------ item list
        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.MULTIPLE)
        self.listbox.add_css_class("boxed-list")
        # A click selects; a double-click opens. Single-click activation would make it
        # impossible to select an app without opening it.
        self.listbox.set_activate_on_single_click(False)
        self.listbox.connect("row-activated", self._activate)
        self.listbox.connect("selected-rows-changed", self._selection_changed)
        # Selection is driven here rather than by GtkListBox: its MULTIPLE mode only ever
        # adds rows on a plain click, so a second click could not deselect anything.
        self._selection_anchor: str | None = None
        self._selection_keys: frozenset[str] = frozenset()
        self._applying_selection = False
        click = Gtk.GestureClick(button=1)
        click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        click.connect("pressed", self._row_pressed)
        self.listbox.add_controller(click)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._key_pressed)
        self.add_controller(keys)

        self.empty = Gtk.Label(label="Scanning the iPhone…", wrap=True,
                               vexpand=True, valign=Gtk.Align.CENTER)
        self.empty.add_css_class("dim-label")
        self.stack = Gtk.Stack()
        self.stack.add_named(scrolled(self.listbox), "files")
        self.stack.add_named(self.empty, "empty")
        self.stack.set_visible_child_name("empty")

        browser_pane = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL)
        browser_pane.set_position(320)
        browser_pane.set_wide_handle(True)
        browser_pane.set_shrink_end_child(False)
        browser_pane.set_start_child(self.stack)
        self.preview.set_size_request(-1, 220)
        browser_pane.set_end_child(self.preview)
        browser_pane.set_vexpand(True)

        self.status = caption("")
        self.status.set_selectable(True)

        self.export_button = icon_text_button("Export selected…", "document-save-symbolic")
        self.export_button.connect("clicked", self._choose_download_folder)
        self.import_button = icon_text_button("Import files…", "list-add-symbolic")
        self.import_button.connect("clicked", self._choose_upload_files)
        self.delete_button = icon_text_button("Delete selected…", "edit-delete-symbolic")
        self.delete_button.add_css_class("destructive-action")
        self.delete_button.connect("clicked", self._delete_selected)
        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=Space.S)
        actions.append(self.export_button)
        actions.append(self.import_button)
        actions.append(self.delete_button)

        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=Space.S)
        right.set_margin_top(Space.M)
        right.set_margin_bottom(Space.M)
        right.set_margin_end(Space.M)
        right.append(header)
        right.append(location)
        right.append(self.search_entry)
        right.append(browser_pane)
        right.append(self.status)
        right.append(actions)

        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        paned.set_position(220)
        paned.set_shrink_start_child(False)
        paned.set_wide_handle(True)
        paned.set_start_child(scrolled(self.category_list))
        paned.set_end_child(right)
        paned.set_vexpand(True)
        self.append(paned)

        self._render_categories()
        self._render_current()
        self._load_sources()

    def _host_window(self):
        host = self.get_root()
        return host if isinstance(host, Gtk.Window) else None

    # ------------------------------------------------------------------ discovery
    def _load_sources(self) -> None:
        if self._source_check_running:
            return
        self._source_check_running = True
        self.refresh_button.set_sensitive(False)
        self._source_generation += 1
        generation = self._source_generation

        def work(job):
            job.check_cancelled()
            problem = media_files.file_browser_preflight(
                self.udid, pairing_verified=self._pairing_verified)
            if problem:
                return [], problem, True
            job.check_cancelled()
            try:
                return media_files.shared_document_apps(self.udid), None, False
            except Exception as exc:  # media browsing remains useful if apps cannot be listed
                return [], str(exc), False

        def success(result) -> None:
            if generation != self._source_generation:
                return
            apps, error, preflight_failed = result
            if preflight_failed:
                self.blocked_message = error
                self.source_warning = ""
                self.shared_apps = []
                self._apps_known = False
                self.device_entries = None
                self.app_entries.clear()
                self._render_categories()
                self._render_current()
                return
            self._pairing_verified = True
            self.blocked_message = ""
            self.shared_apps = apps
            self._apps_known = True
            self.source_warning = (
                f"Some shared app folders could not be checked. {error}" if error else "")
            self._render_categories()
            self._scan_files()

        def done() -> None:
            if generation == self._source_generation:
                self._source_check_running = False
                self.refresh_button.set_sensitive(True)

        _thread, self._source_job = run_in_thread(
            work, name="phone-file-sources", on_success=success,
            on_error=lambda exc: self._show_error("Could not inspect phone files", str(exc))
            if generation == self._source_generation else None,
            on_done=done,
        )

    def _scan_files(self) -> None:
        """List every supported file once; the four media categories filter that result."""
        if self._scanning:
            return
        self._scanning = True
        self._scan_generation += 1
        generation = self._scan_generation
        self.summary_label.set_text("Scanning…")
        self.status.set_text("Scanning all photos, videos, documents and music on the iPhone…")
        if self.device_entries is None:
            self.empty.set_text("Scanning all photos, videos, documents and music…")
            self.stack.set_visible_child_name("empty")

        def success(entries) -> None:
            if generation != self._scan_generation:
                return
            self.device_entries = entries
            self._render_categories()
            self._render_current()

        def done() -> None:
            if generation == self._scan_generation:
                self._scanning = False

        _thread, self._scan_job = run_in_thread(
            lambda _job: media_files.scan_user_files(self.udid),
            name="phone-file-scan", on_success=success,
            on_error=lambda exc: self._show_error("Could not scan phone files", str(exc))
            if generation == self._scan_generation else None,
            on_done=done,
        )

    def retry_connection(self) -> None:
        self._dismiss_error_dialog()
        self.blocked_message = ""
        self.device_entries = None
        self.app_entries.clear()
        self.shared_apps = []
        self._apps_known = False
        self.app_bundle = None
        self._pairing_verified = False
        self._source_generation += 1
        if self._source_job is not None:
            self._source_job.cancel()
            self._source_job = None
        self._source_check_running = False
        self._scan_generation += 1
        if self._scan_job is not None:
            self._scan_job.cancel()
            self._scan_job = None
        self._scanning = False
        self._app_generation += 1
        if self._app_job is not None:
            self._app_job.cancel()
            self._app_job = None
        self._render_categories()
        self.status.set_text("Checking iPhone, usbmuxd and FUSE…")
        self._load_sources()

    def preflight(self) -> str | None:
        """Expose the current connection check for page-level retry/status UI."""
        return media_files.file_browser_preflight(self.udid)

    # ------------------------------------------------------------------ categories
    def _counts(self) -> dict[str, str]:
        tally = {"photos": 0, "videos": 0, "documents": 0, "music": 0}
        if self.device_entries is not None:
            for entry in self.device_entries:
                bucket = media_files.user_file_bucket(entry.kind)
                if bucket in tally:
                    tally[bucket] += 1
        counts = {category_id: (f"{total:,}" if self.device_entries is not None else "")
                  for category_id, total in tally.items()}
        counts["applications"] = f"{len(self.shared_apps):,}" if self._apps_known else ""
        return counts

    def _render_categories(self) -> None:
        counts = self._counts()
        selected_row = None
        self._changing_category = True
        try:
            while row := self.category_list.get_row_at_index(0):
                self.category_list.remove(row)
            for category in BROWSER_CATEGORIES:
                row = Gtk.ListBoxRow()
                row.category_id = category.id
                line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=Space.S)
                line.set_margin_top(Space.S)
                line.set_margin_bottom(Space.S)
                line.set_margin_start(Space.M)
                line.set_margin_end(Space.M)
                line.append(Gtk.Image.new_from_icon_name(category.icon))
                line.append(Gtk.Label(label=category.title, xalign=0, hexpand=True))
                count = Gtk.Label(label=counts.get(category.id, ""))
                count.add_css_class("dim-label")
                count.add_css_class("caption")
                line.append(count)
                row.set_child(line)
                self.category_list.append(row)
                if category.id == self.category:
                    selected_row = row
        finally:
            self._changing_category = False
        if selected_row is not None:
            self.category_list.select_row(selected_row)

    def _category_selected(self, _listbox, row) -> None:
        if self._changing_category or row is None:
            return
        if row.category_id == self.category:
            # Rebuilding the sidebar re-selects the current category; that must not close an
            # app the user has open or throw away the current list.
            return
        self.category = row.category_id
        self.app_bundle = None
        self._app_generation += 1
        if self._app_job is not None:
            self._app_job.cancel()
            self._app_job = None
        self._render_current()

    # ------------------------------------------------------------------ item rendering
    def _render_current(self) -> None:
        category = next(item for item in BROWSER_CATEGORIES if item.id == self.category)
        self._clear_selection()
        self.listbox.remove_all()
        self.search_entry.set_text("")
        self.title_label.set_text(category.title)
        self.back_button.set_label("All applications" if self.category == "applications"
                                   else "All documents")
        self.back_button.set_visible(self.app_bundle is not None)
        self.source_label.set_text(self._source_label())
        self._update_actions()

        if self.blocked_message:
            self._show_message(self.blocked_message)
            self.summary_label.set_text("")
            return
        if self.app_bundle is not None:
            entries = self.app_entries.get(self.app_bundle)
            if entries is None:
                self._show_message("Reading this app's shared storage…")
                self.summary_label.set_text("")
                return
            self._show_entries(
                entries,
                empty_message=("This app does not share any documents, photos, music or "
                               "videos."),
            )
            return
        if self.category == "applications":
            self._render_apps()
            return
        if self.device_entries is None:
            self._show_message("Scanning all photos, videos, documents and music…")
            self.summary_label.set_text("")
            return
        self._show_entries(
            self._entries_for_category(),
            empty_message={
                "photos": "No photos were found in the accessible storage on this iPhone.",
                "videos": "No videos were found in the accessible storage on this iPhone.",
                "documents": "No documents were found. Device Dock can show files from the "
                             "media area and from apps that support File Sharing.",
                "music": "No music was found in the accessible storage on this iPhone.",
            }.get(self.category, "No matching items."),
        )

    def _render_apps(self) -> None:
        if not self._apps_known:
            self._show_message("Listing apps that share files…")
            self.summary_label.set_text("")
            return
        if not self.shared_apps:
            message = ("No app on this iPhone shares its documents with a computer. Apps "
                       "appear here when they enable File Sharing in iOS.")
            self._show_message(self.source_warning or message)
            self.summary_label.set_text("0 apps")
            self.status.set_text(self.source_warning or message)
            return
        self._show_entries(
            media_files.shared_app_folders(self.shared_apps),
            empty_message="No app shares its storage.",
            status_text=("Select an app to browse its accessible storage. Each app lists only "
                         "documents, photos, music and videos it shares with this computer."),
        )

    def _entries_for_category(self) -> list[media_files.PhoneFile]:
        entries = [entry for entry in self.device_entries or []
                   if media_files.user_file_bucket(entry.kind) == self.category]
        if self.category == "documents":
            # Shared app folders stay reachable from Documents so their files can be browsed,
            # exported and imported into without hunting for the app in another category.
            existing = {Path(entry.path).parts[1] for entry in entries
                        if len(Path(entry.path).parts) > 2}
            entries = media_files.shared_app_folders(self.shared_apps, sorted(existing)) + entries
        return entries

    def _show_entries(self, entries, *, empty_message: str,
                      status_text: str | None = None) -> None:
        self._selection_anchor = None
        self._selection_keys = frozenset()
        self._applying_selection = True
        try:
            self.listbox.remove_all()
            for entry in entries:
                self.listbox.append(self._file_row(entry))
        finally:
            self._applying_selection = False
        self._update_actions()
        if entries:
            total = sum(entry.size for entry in entries if not entry.is_dir)
            summary = f"{len(entries):,} item(s)"
            if total:
                summary += f" · {human_size(total)}"
            self.summary_label.set_text(summary)
            self.stack.set_visible_child_name("files")
            self.status.set_text(status_text or self._status_hint())
        else:
            self.summary_label.set_text("0 items")
            self._show_message(empty_message)
            self.status.set_text(self.source_warning or empty_message)

    def _show_message(self, message: str) -> None:
        self.empty.set_text(message)
        self.stack.set_visible_child_name("empty")

    def _file_row(self, entry: media_files.PhoneFile) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow()
        row.phone_file = entry
        line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=Space.M)
        line.set_margin_top(Space.S)
        line.set_margin_bottom(Space.S)
        line.set_margin_start(Space.M)
        line.set_margin_end(Space.M)
        if entry.is_source:
            line.append(Gtk.Image.new_from_icon_name("application-x-executable-symbolic"))
        elif entry.is_dir:
            line.append(Gtk.Image.new_from_icon_name("folder-symbolic"))
        else:
            line.append(Gtk.Image.new_from_icon_name(self._icon(entry.kind)))
        labels = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        label = self._display_name(entry)
        title = Gtk.Label(label=label, xalign=0, ellipsize=3)
        if entry.is_source:
            detail_text = "App · shared Documents"
        elif entry.is_dir:
            detail_text = "Folder"
        else:
            detail_text = " · ".join(value for value in
                                     (entry.kind, human_size(entry.size), entry.modified) if value)
        detail = Gtk.Label(label=detail_text, xalign=0)
        detail.add_css_class("dim-label")
        detail.add_css_class("caption")
        labels.append(title)
        labels.append(detail)
        line.append(labels)
        if entry.is_source or entry.is_dir:
            line.append(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        row.set_child(line)
        query = self.search_entry.get_text().strip().casefold()
        row.set_visible(not query or query in label.casefold()
                        or query in entry.kind.casefold() or query in entry.path.casefold())
        return row

    @staticmethod
    def _display_name(entry: media_files.PhoneFile) -> str:
        if entry.is_dir and not entry.is_source:
            return media_files.display_folder_name(entry.name)
        return entry.name

    @staticmethod
    def _icon(kind: str) -> str:
        return {"Photo": "image-x-generic-symbolic", "Video": "video-x-generic-symbolic",
                "Music": "audio-x-generic-symbolic", "Podcast": "audio-x-generic-symbolic",
                "Book": "x-office-book-symbolic", "Document": "x-office-document-symbolic"}.get(
                    kind, "text-x-generic-symbolic")

    # ------------------------------------------------------------------ navigation
    def _activate(self, _listbox, row) -> None:
        entry = getattr(row, "phone_file", None)
        if entry is None:
            return
        if entry.is_source and entry.bundle_id:
            self._open_app(entry.bundle_id)
        elif not entry.is_dir:
            self._preview_file(entry)

    def _open_app(self, bundle_id: str) -> None:
        self.app_bundle = bundle_id
        if bundle_id in self.app_entries:
            self._render_current()
            return
        self._render_current()
        self._app_generation += 1
        generation = self._app_generation
        if self._app_job is not None:
            self._app_job.cancel()

        def success(entries) -> None:
            if generation != self._app_generation or self.app_bundle != bundle_id:
                return
            self.app_entries[bundle_id] = entries
            self._render_current()

        def failed(exc: Exception) -> None:
            if generation == self._app_generation and self.app_bundle == bundle_id:
                self._show_error("Could not read the app's storage", str(exc))

        _thread, self._app_job = run_in_thread(
            lambda _job: media_files.scan_user_files(self.udid, bundle_id),
            name="phone-app-scan", on_success=success, on_error=failed,
        )

    def _go_back(self) -> None:
        self.app_bundle = None
        self._app_generation += 1
        if self._app_job is not None:
            self._app_job.cancel()
            self._app_job = None
        self._render_current()

    def _source_label(self) -> str:
        if self.app_bundle:
            return f"{self._app_label()} · shared Documents"
        return f"{self.device_name} · accessible storage" if self.device_name else "iPhone"

    def _app_label(self) -> str:
        return next((name for app_id, name in self.shared_apps if app_id == self.app_bundle),
                    "the app")

    # ------------------------------------------------------------------ selection
    @staticmethod
    def _row_key(row) -> str | None:
        entry = getattr(row, "phone_file", None)
        if entry is None:
            return None
        return f"{entry.bundle_id or ''}\0{entry.path}\0{entry.name if entry.is_source else ''}"

    def _ordered_keys(self) -> list[str]:
        keys: list[str] = []
        row = self.listbox.get_row_at_index(0)
        while row is not None:
            key = self._row_key(row)
            if key is not None and row.get_visible():
                keys.append(key)
            row = self.listbox.get_row_at_index(row.get_index() + 1)
        return keys

    def _row_pressed(self, gesture, n_press: int, _x: float, y: float) -> bool:
        """Apply click / Ctrl+click / Shift+click rules; a plain double-click opens the row."""
        row = self.listbox.get_row_at_y(int(y))
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        state = gesture.get_current_event_state()
        modified = bool(state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK))
        # Two quick Ctrl+clicks on the same row mean "add, then remove", not "open": only an
        # unmodified double-click activates.
        if n_press >= 2 and not modified:
            if row is not None:
                self._activate(self.listbox, row)
            return True
        mode = selection.mode_for(
            control=bool(state & Gdk.ModifierType.CONTROL_MASK),
            shift=bool(state & Gdk.ModifierType.SHIFT_MASK),
        )
        clicked = self._row_key(row) if row is not None else None
        selected, self._selection_anchor = selection.next_selection(
            self._ordered_keys(), self._selection_keys, self._selection_anchor, clicked, mode,
        )
        self._apply_selection(selected)
        return True

    def _key_pressed(self, _controller, keyval: int, _keycode: int, state) -> bool:
        if keyval == Gdk.KEY_Escape:
            self._selection_anchor = None
            self._apply_selection(frozenset())
            return True
        if keyval in (Gdk.KEY_a, Gdk.KEY_A) and state & Gdk.ModifierType.CONTROL_MASK:
            self._apply_selection(frozenset(self._ordered_keys()))
            return True
        return False

    def _apply_selection(self, selected: frozenset[str]) -> None:
        keep = set(selected)
        self._applying_selection = True
        try:
            row = self.listbox.get_row_at_index(0)
            while row is not None:
                key = self._row_key(row)
                if key is not None:
                    if key in keep:
                        self.listbox.select_row(row)
                        keep.discard(key)
                    else:
                        self.listbox.unselect_row(row)
                row = self.listbox.get_row_at_index(row.get_index() + 1)
        finally:
            self._applying_selection = False
        self._selection_keys = frozenset(selected)
        self._selection_changed(self.listbox)

    def _selection_changed(self, _listbox) -> None:
        if self._applying_selection:
            return
        rows = self.listbox.get_selected_rows()
        self._selection_keys = frozenset(
            key for key in (self._row_key(row) for row in rows) if key
        )
        self._update_actions()
        selected = self._selected_entries()
        if not selected:
            self.preview.clear("Select an item to preview it. Ctrl-click adds or removes one "
                               "item; Shift-click selects a range.")
            self.status.set_text(self._status_hint())
            return
        if len(selected) > 1:
            self.status.set_text(
                f"{len(selected)} items selected. Use the buttons below to export or delete them.")
            self.preview.clear("Multiple items selected. Select one file to preview it.")
            return
        entry = selected[0]
        if entry.is_source:
            self.status.set_text(f"{entry.name} · app with shared Documents")
            self.preview.clear(f"Open “{entry.name}” to browse its documents, photos, music "
                               "and videos.")
            return
        if entry.is_dir:
            self.status.set_text(f"{entry.name} · folder")
            self.preview.clear(f"“{entry.name}” is a folder.")
            return
        self.status.set_text(f"{entry.name} · {entry.kind} · {human_size(entry.size)}")
        self._preview_file(entry)

    def _selected_entries(self) -> list[media_files.PhoneFile]:
        return [row.phone_file for row in self.listbox.get_selected_rows()
                if getattr(row, "phone_file", None) is not None]

    def _clear_selection(self) -> None:
        self._selection_anchor = None
        self._apply_selection(frozenset())

    def _status_hint(self) -> str:
        hint = ("Click to select, Ctrl-click to add or remove, Shift-click for a range, "
                "double-click a file to preview it.")
        if self.app_bundle is not None:
            hint += (" Import adds files to this app's Documents folder; export and delete "
                     "work on the selected files.")
        elif self.category == "applications":
            hint = "Select an app and open it to reach its files."
        return f"{hint} {self.source_warning}".strip()

    def _update_actions(self) -> None:
        selected = self._selected_entries()
        self.export_button.set_sensitive(bool(selected))
        self.delete_button.set_sensitive(any(not entry.is_dir for entry in selected))
        can_import = self.app_bundle is not None
        self.import_button.set_sensitive(can_import)
        self.import_button.set_tooltip_text(
            f"Copy files from this computer into {self._app_label()}'s Documents folder"
            if can_import else
            "Open an app to import files into its shared Documents folder")

    def _filter_rows(self) -> None:
        query = self.search_entry.get_text().strip().casefold()
        row = self.listbox.get_row_at_index(0)
        while row is not None:
            entry = getattr(row, "phone_file", None)
            if entry is not None:
                label = self._display_name(entry)
                row.set_visible(not query or query in label.casefold()
                                or query in entry.kind.casefold() or query in entry.path.casefold())
            row = self.listbox.get_row_at_index(row.get_index() + 1)

    # ------------------------------------------------------------------ preview
    def _preview_file(self, entry: media_files.PhoneFile) -> None:
        self._preview_path = entry.path
        self.preview.show_loading(entry.name)
        udid, remote_path = self.udid, entry.path
        bundle_id = entry.bundle_id or self.app_bundle
        cache = self.preview_cache

        def work(job):
            path = stage_phone_file(cache, udid, remote_path, bundle_id, job,
                                    expected_size=entry.size, modified=entry.modified)
            return prepare_preview(path, job)

        def success(document) -> None:
            if self._preview_path != remote_path:
                return
            technical = f"Accessible phone location: {remote_path}"
            if bundle_id:
                technical += f"\nShared app identifier: {bundle_id}"
            self.preview.show_document(entry.name, document, technical)

        if self._preview_job is not None:
            self._preview_job.cancel()
        _thread, self._preview_job = run_in_thread(
            work, name="prepare-phone-preview", on_success=success,
            on_error=lambda exc: self.preview.clear(f"Preview unavailable: {exc}")
            if self._preview_path == remote_path else None,
        )

    # ------------------------------------------------------------------ export / import
    def _choose_download_folder(self, *_args) -> None:
        if not self._selected_entries():
            self.status.set_text("Select one or more files or apps first.")
            return
        dialog = Gtk.FileDialog(title="Export phone files")
        dialog.select_folder(self._host_window(), None, self._download_folder_chosen, None)

    def _download_folder_chosen(self, dialog: Gtk.FileDialog, result, _data) -> None:
        try:
            folder = dialog.select_folder_finish(result)
        except GLib.Error:
            return
        if folder is None or folder.get_path() is None:
            return
        files = self._selected_entries()
        if not files:
            return
        destination = Path(folder.get_path())
        udid = self.udid
        self.status.set_text(f"Exporting {len(files):,} item(s) from the phone…")

        progress = dialogs.ProgressDialog(self._host_window(), "Exporting phone files",
                                          f"{len(files):,} item(s)")

        def work(job):
            return media_files.pull_items(udid, files, destination, job=job)

        def success(copied) -> None:
            self.status.set_text(f"Exported {len(copied):,} file(s) to {destination}")

        progress.start(work, on_success=success,
                       on_error=lambda exc: self._show_error("Phone export failed", str(exc)),
                       name="phone-export")

    def _choose_upload_files(self, *_args) -> None:
        if self.app_bundle is None:
            self.status.set_text(
                "Open an app first. iOS only allows adding files to an app's shared Documents "
                "folder; the media area is read-only here.")
            return
        dialog = Gtk.FileDialog(title=f"Import files into {self._app_label()}")
        dialog.open_multiple(self._host_window(), None, self._upload_files_chosen, None)

    def _upload_files_chosen(self, dialog: Gtk.FileDialog, result, _data) -> None:
        try:
            files = dialog.open_multiple_finish(result)
        except GLib.Error:
            return
        paths = [Path(files.get_item(i).get_path()) for i in range(files.get_n_items())
                 if files.get_item(i).get_path()]
        if not paths:
            return
        udid, bundle_id = self.udid, self.app_bundle
        if bundle_id is None:
            return
        app_name = self._app_label()
        self.status.set_text(f"Importing {len(paths)} file(s) into {app_name}…")

        progress = dialogs.ProgressDialog(self._host_window(), f"Importing files into {app_name}",
                                          f"{len(paths):,} file(s)")

        def work(job):
            return media_files.push_files(udid, paths, "/", bundle_id, job)

        def success(_result) -> None:
            self.app_entries.pop(bundle_id, None)
            self.status.set_text(f"Imported {len(paths):,} file(s) into {app_name}")
            self._open_app(bundle_id)

        progress.start(work, on_success=success,
                       on_error=lambda exc: self._show_error("Import failed", str(exc)),
                       name="phone-import")

    # ------------------------------------------------------------------ delete
    def _delete_selected(self, *_args) -> None:
        files = [entry for entry in self._selected_entries() if not entry.is_dir]
        if not files:
            self.status.set_text("Select one or more files to delete.")
            return
        host = self._host_window()
        if host is None:
            return
        body = (f"This permanently deletes {len(files):,} file(s) from "
                f"{self.device_name or 'the iPhone'}. There is no Trash and the files cannot "
                "be recovered.")
        if any(entry.path.startswith(("/DCIM/", "/iTunes_Control/")) for entry in files):
            body += ("\n\nCamera Roll photos, videos and Music library tracks are managed by "
                     "iOS: deleting the file here frees the storage but leaves the Photos or "
                     "Music library entry behind. Prefer deleting them in the Photos or Music "
                     "app.")
        dialogs.confirm(host, f"Delete {len(files):,} file(s)?", body, "Delete",
                        lambda: self._confirm_delete(files), destructive=True)

    def _confirm_delete(self, files: list[media_files.PhoneFile]) -> None:
        udid = self.udid
        self.status.set_text(f"Deleting {len(files):,} file(s) from the phone…")
        progress = dialogs.ProgressDialog(self._host_window(), "Deleting phone files",
                                          f"{len(files):,} file(s)")

        def work(job):
            return media_files.delete_items(udid, files, job=job)

        def success(deleted) -> None:
            self._forget(deleted)
            self._render_categories()
            self._render_current()
            self.status.set_text(f"Deleted {len(deleted):,} file(s) from the iPhone.")

        progress.start(work, on_success=success,
                       on_error=lambda exc: self._show_error("Delete failed", str(exc)),
                       name="phone-delete")

    def _forget(self, deleted: list[media_files.PhoneFile]) -> None:
        keys = {(entry.bundle_id, entry.path) for entry in deleted}
        if self.device_entries is not None:
            self.device_entries = [entry for entry in self.device_entries
                                   if (entry.bundle_id, entry.path) not in keys]
        for bundle_id, entries in list(self.app_entries.items()):
            self.app_entries[bundle_id] = [entry for entry in entries
                                           if (entry.bundle_id, entry.path) not in keys]

    # ------------------------------------------------------------------ errors / lifecycle
    def _show_error(self, title: str, message: str) -> None:
        self.status.set_text(message)
        host = self._host_window()
        if host is None:
            return
        signature = (title, message)
        if self._error_dialog is not None and self._error_dialog.get_visible():
            if self._error_signature != signature:
                self._error_dialog.set_heading(title)
                self._error_dialog.set_body(message)
                self._error_signature = signature
            self._error_dialog.present()
            return
        dialog = dialogs.show_error(host, title, message)
        self._error_dialog = dialog
        self._error_signature = signature
        dialog.connect("response", self._error_dialog_closed)
        dialog.connect("close-request", self._error_dialog_closed)

    def _error_dialog_closed(self, dialog, *_args) -> bool:
        if dialog is self._error_dialog:
            self._error_dialog = None
            self._error_signature = None
        return False

    def _dismiss_error_dialog(self) -> None:
        dialog, self._error_dialog = self._error_dialog, None
        self._error_signature = None
        if dialog is not None:
            dialog.close()

    def close_browser(self, *_args) -> bool:
        self._dismiss_error_dialog()
        for job in (self._source_job, self._scan_job, self._app_job, self._preview_job):
            if job is not None:
                job.cancel()
        self.preview_cache.close()
        return False


class PhoneFilesWindow(Gtk.Window):
    """Standalone wrapper retained for callers that want a focused browser window."""

    def __init__(self, parent, device) -> None:
        super().__init__(transient_for=parent, modal=True, title=f"Files on {device.display_name}")
        self.set_default_size(1100, 720)
        self.set_size_request(900, 560)
        header = Adw.HeaderBar()
        close = Gtk.Button(label="Close")
        close.connect("clicked", lambda *_: self.close())
        header.pack_end(close)
        self.set_titlebar(header)
        self.browser = PhoneFilesBrowser(device)
        self.set_child(self.browser)
        self.connect("close-request", self.browser.close_browser)
