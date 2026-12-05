"""Recognise files dropped onto the GUI: TIFF stacks and preset JSON files.

The main window and the loader's drop zone accept both kinds. (The ROI
manager's docks take spectrum files and .preset files instead; see
``FileDropDock`` and ``local_files_with_extension``.) A dropped file
is sorted by extension only, because drag-enter and drag-move events fire
continuously while the cursor moves and must stay cheap (no disk access).
The JSON content is checked once, when the preset is actually loaded, so a
``wavelength.json`` or any other unrelated JSON is rejected before it can
touch the session (palette, performance settings, ...).
"""
from __future__ import annotations

import os
from typing import Iterable, Mapping, Optional

TIFF_EXTENSIONS = (".tif", ".tiff")
PRESET_EXTENSIONS = (".json",)

# Keys written by MainApplication.save_state, plus the pre-0.9 keys
# (lambda_min / lambda_max) that load_state still understands. A session
# preset carries several of these; none of them occur in a stitch preset or
# in a wavelength.json. "mode", "unit" and "labels" are left out on purpose:
# stitch presets and wavelength.json files use those names too.
SESSION_PRESET_KEYS = frozenset({
    "image_path",
    "binning_factor",
    "current_slice_index",
    "fov",
    "wavenumber_widget",
    "wavenumbers",
    "lambda_min",
    "lambda_max",
    "num_components",
    "analysis_method",
    "custom_model",
    "nnmf_seed_free_init",
    "nnmf_unseeded_fill",
    "nnmf_solver",
    "nnmf_backend",
    "nnmf_max_iter",
    "nnls_max_iter",
    "seed_init_settings",
    "w_seed_settings",
    "spectral_preset",
    "roi_manager",
    "stitch_manager",
    "histogram_states",
    "palette_name",
    "performance_settings",
})

# Keys written by StitchManager.export_state that only a stitch preset has.
STITCH_PRESET_KEYS = frozenset({
    "overlap_row_raw",
    "overlap_col_raw",
    "sigma_interval",
    "scan_x_direction",
    "scan_y_direction",
    "input_channel_order",
    "filename_regex",
    "blending_profile",
    "match_tile_intensities",
})


def dropped_file_kind(path: Optional[str]) -> Optional[str]:
    """Return ``"tiff"``, ``"preset"`` or ``None`` from the file extension."""
    if not path:
        return None
    ext = os.path.splitext(str(path))[1].lower()
    if ext in TIFF_EXTENSIONS:
        return "tiff"
    if ext in PRESET_EXTENSIONS:
        return "preset"
    return None


def first_supported_file(paths: Iterable[Optional[str]]) -> Optional[str]:
    """First path in ``paths`` that is a TIFF stack or a preset JSON."""
    for path in paths:
        if dropped_file_kind(path) is not None:
            return path
    return None


def first_supported_local_file(mime_data) -> Optional[str]:
    """First local TIFF / preset file in a drag's ``QMimeData``, or ``None``."""
    if mime_data is None or not mime_data.hasUrls():
        return None
    local_paths = [url.toLocalFile() for url in mime_data.urls() if url.isLocalFile()]
    return first_supported_file(local_paths)


def local_files_with_extension(mime_data, extensions: Iterable[str]) -> list[str]:
    """Local files in a drag's ``QMimeData`` whose extension is in ``extensions``, in drag order."""
    if mime_data is None or not mime_data.hasUrls():
        return []
    wanted = tuple(ext.lower() for ext in extensions)
    paths = [url.toLocalFile() for url in mime_data.urls() if url.isLocalFile()]
    return [path for path in paths if path and os.path.splitext(path)[1].lower() in wanted]


def accept_drop_as_copy(event) -> bool:
    """Accept a file drag/drop as a Copy, never as the proposed action.

    Holding Shift while dragging from Explorer proposes a Move. Accepting
    that (``acceptProposedAction``) reports a completed move back to the
    drag source, and Explorer then deletes the original file. Returns False
    (and ignores the event) if the source does not allow copying.
    """
    from PyQt5 import QtCore  # local: keeps this module free of Qt at import time

    if event.possibleActions() & QtCore.Qt.CopyAction:
        event.setDropAction(QtCore.Qt.CopyAction)
        event.accept()
        return True
    event.ignore()
    return False


def read_preset_json(path: str):
    """Parse a preset file: UTF-8 (with or without BOM), else the locale codec.

    The GUI writes ASCII-only JSON, so both decode it the same way. UTF-8 is
    tried first because editors save hand-edited presets as UTF-8; the
    locale fallback keeps older hand edits in e.g. cp1252 loading.
    Raises OSError or ValueError (including UnicodeDecodeError).
    """
    import json

    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except UnicodeDecodeError:
        with open(path, "r") as f:
            return json.load(f)


def preset_kind(data) -> Optional[str]:
    """Classify parsed preset JSON.

    Returns ``"session"`` for a full HS-MOSAIC preset (File > Load preset),
    ``"stitch"`` for a stitching preset (HS Image Stitching > Load preset),
    or ``None`` for anything else.
    """
    if not isinstance(data, Mapping):
        return None
    keys = set(data.keys())
    if keys & SESSION_PRESET_KEYS:
        return "session"
    if keys & STITCH_PRESET_KEYS:
        return "stitch"
    return None
