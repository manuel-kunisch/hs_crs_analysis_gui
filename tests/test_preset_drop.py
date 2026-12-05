"""Drag and drop of preset files (and TIFF stacks) onto the main window.

Covers the file sorting in ``hs_mosaic.widgets.preset_files``, the shared
``MainApplication.load_state_from_path`` used by File > Load preset and by
drops, and the drop handlers of the main window and the loader's drop zone.

Run headless:  QT_QPA_PLATFORM=offscreen python -m pytest tests -q
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

# hs_mosaic.app preloads torch before PyQt (Windows DLL import order), so it
# is imported before any Qt module.
from hs_mosaic import app as app_module  # noqa: E402
from hs_mosaic.widgets.preset_files import (  # noqa: E402
    dropped_file_kind,
    first_supported_file,
    first_supported_local_file,
    preset_kind,
)
from PyQt5 import QtCore, QtGui, QtWidgets  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]


# ── file sorting (no Qt window needed) ───────────────────────────────────────

@pytest.mark.parametrize(
    ("path", "kind"),
    [
        ("C:/data/stack.tif", "tiff"),
        ("C:/data/STACK.TIFF", "tiff"),
        ("/home/u/session.json", "preset"),
        ("/home/u/Session.JSON", "preset"),
        ("/home/u/old.preset", None),
        ("/home/u/notes.txt", None),
        ("/home/u/folder", None),
        ("", None),
        (None, None),
    ],
)
def test_dropped_file_kind(path, kind):
    assert dropped_file_kind(path) == kind


def test_first_supported_file_skips_unsupported_files():
    assert first_supported_file(["a.txt", "b.json", "c.tif"]) == "b.json"
    assert first_supported_file(["a.txt", "", None]) is None
    assert first_supported_file([]) is None


def test_preset_kind_session_preset_written_by_save_state():
    preset = {
        "image_path": "C:/data/stack.tif",
        "binning_factor": 1,
        "unit": "µm",
        "num_components": 3,
        "roi_manager": {},
        "palette_name": "okabe_ito",
    }
    assert preset_kind(preset) == "session"


def test_preset_kind_legacy_session_preset():
    # pre-0.9 presets: no wavenumber_widget block, lambda_min/max + mode instead
    assert preset_kind({"lambda_min": 780.0, "lambda_max": 820.0, "mode": "SRS"}) == "session"


def test_preset_kind_stitch_preset():
    stitch = {
        "pattern": "*.tif", "binning": 1, "overlap_row_raw": 180, "overlap_col_raw": 180,
        "sigma_interval": 2.0, "mode": "sigma mean", "filename_regex": ".*",
    }
    assert preset_kind(stitch) == "stitch"


@pytest.mark.parametrize(
    "path",
    ["wavelength.example.json", "docs/examples/synthetic_quickstart_data/wavelength.json"],
)
def test_preset_kind_rejects_wavelength_json_from_repo(path):
    with open(REPO_ROOT / path, "r", encoding="utf-8") as f:
        data = json.load(f)
    assert preset_kind(data) is None


@pytest.mark.parametrize("data", [{}, [], [{"num_components": 3}], "text", 3, None, {"labels": {}}])
def test_preset_kind_rejects_other_json(data):
    assert preset_kind(data) is None


def _mime_for(*paths: str) -> QtCore.QMimeData:
    mime = QtCore.QMimeData()
    mime.setUrls([QtCore.QUrl.fromLocalFile(p) for p in paths])
    return mime


def test_first_supported_local_file_reads_urls(qapp, tmp_path):
    txt, preset = str(tmp_path / "a.txt"), str(tmp_path / "b.json")
    assert Path(first_supported_local_file(_mime_for(txt, preset))) == Path(preset)
    assert first_supported_local_file(_mime_for(txt)) is None
    remote = QtCore.QMimeData()
    remote.setUrls([QtCore.QUrl("https://example.com/p.json")])
    assert first_supported_local_file(remote) is None
    assert first_supported_local_file(QtCore.QMimeData()) is None
    assert first_supported_local_file(None) is None


# ── the main window ──────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def qapp():
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    yield app


@pytest.fixture(scope="module")
def window(qapp):
    win = app_module.MainApplication()
    win.show()
    qapp.processEvents()
    yield win
    win.close()


@pytest.fixture
def warnings_shown(monkeypatch):
    """Record QMessageBox.warning calls instead of opening modal dialogs."""
    shown = []

    def fake_warning(parent, title, text, *args, **kwargs):
        shown.append((title, text))
        return QtWidgets.QMessageBox.Ok

    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", staticmethod(fake_warning))
    return shown


def _save_preset(window, monkeypatch, path: Path) -> dict:
    monkeypatch.setattr(
        QtWidgets.QFileDialog, "getSaveFileName",
        staticmethod(lambda *a, **k: (str(path), "JSON Files (*.json)")))
    window.save_state()
    with open(path, "r") as f:
        return json.load(f)


def test_saved_preset_round_trips_through_load_state_from_path(window, monkeypatch, tmp_path, warnings_shown):
    preset = _save_preset(window, monkeypatch, tmp_path / "session.json")
    assert preset_kind(preset) == "session"

    target = 5 if window.analysis_manager.num_components_spinbox.value() != 5 else 4
    preset["num_components"] = target
    path = tmp_path / "session_edited.json"
    path.write_text(json.dumps(preset))

    assert window.load_state_from_path(str(path)) is True
    assert window.analysis_manager.num_components_spinbox.value() == target
    assert window.readout_label.text() == "Loaded preset session_edited.json"
    assert warnings_shown == []


def test_load_state_dialog_uses_the_same_loader(window, monkeypatch, tmp_path):
    path = tmp_path / "via_dialog.json"
    path.write_text("{}")
    monkeypatch.setattr(
        QtWidgets.QFileDialog, "getOpenFileName",
        staticmethod(lambda *a, **k: (str(path), "JSON Files (*.json)")))
    seen = []
    monkeypatch.setattr(window, "load_state_from_path", lambda p: seen.append(p) or True)
    window.load_state()
    assert seen == [str(path)]


def test_load_state_dialog_cancel_loads_nothing(window, monkeypatch):
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: ("", "")))
    seen = []
    monkeypatch.setattr(window, "load_state_from_path", lambda p: seen.append(p) or True)
    window.load_state()
    assert seen == []


def test_non_preset_json_is_rejected_without_touching_the_session(window, tmp_path, warnings_shown):
    palette_before = window.color_manager.palette_name
    ds_before = window.analysis_manager.mv_analyzer.w_seed_downsample_factor
    n_before = window.analysis_manager.num_components_spinbox.value()

    wavelength = tmp_path / "wavelength.json"
    wavelength.write_text(json.dumps({"custom_values": [1.0, 2.0], "custom_labels": ["a", "b"]}))

    assert window.load_state_from_path(str(wavelength)) is False
    assert len(warnings_shown) == 1 and "not an HS-MOSAIC preset" in warnings_shown[0][1]
    # A legacy preset would have reset these (classic_rgb palette, downsample 1).
    assert window.color_manager.palette_name == palette_before
    assert window.analysis_manager.mv_analyzer.w_seed_downsample_factor == ds_before
    assert window.analysis_manager.num_components_spinbox.value() == n_before


@pytest.mark.parametrize("content", ["{not json", ""])
def test_unreadable_preset_shows_a_warning(window, tmp_path, warnings_shown, content):
    path = tmp_path / "broken.json"
    path.write_text(content)
    assert window.load_state_from_path(str(path)) is False
    assert len(warnings_shown) == 1 and "Could not read the preset file" in warnings_shown[0][1]


def test_missing_preset_file_shows_a_warning(window, tmp_path, warnings_shown):
    assert window.load_state_from_path(str(tmp_path / "gone.json")) is False
    assert len(warnings_shown) == 1


def test_stitch_preset_goes_to_the_stitch_manager(window, tmp_path, warnings_shown):
    stitch_manager = window.data_handler.loader_widget.stitch_manager
    state = stitch_manager.export_state()
    state["overlap_row_raw"] = int(state["overlap_row_raw"]) + 7
    path = tmp_path / "stitch.json"
    path.write_text(json.dumps(state))

    assert window.load_state_from_path(str(path)) is True
    assert stitch_manager.export_state()["overlap_row_raw"] == state["overlap_row_raw"]
    assert stitch_manager.status_lbl.text() == "Loaded preset: stitch.json"
    assert warnings_shown == []


# ── drop events ──────────────────────────────────────────────────────────────

# Qt drop events only point at their QMimeData and do not own it: the event
# keeps a Python reference so the mime data is not freed before the handler
# reads it (a dangling pointer is an access violation, not an exception).
EXPLORER_ACTIONS = QtCore.Qt.CopyAction | QtCore.Qt.MoveAction | QtCore.Qt.LinkAction


def _drop_event(mime: QtCore.QMimeData, actions=QtCore.Qt.CopyAction,
                modifiers=QtCore.Qt.NoModifier, pos=QtCore.QPoint(5, 5)) -> QtGui.QDropEvent:
    event = QtGui.QDropEvent(QtCore.QPointF(pos), actions, mime, QtCore.Qt.LeftButton, modifiers)
    event.keep_mime_alive = mime
    return event


def _drag_enter_event(mime: QtCore.QMimeData, actions=QtCore.Qt.CopyAction,
                      modifiers=QtCore.Qt.NoModifier) -> QtGui.QDragEnterEvent:
    event = QtGui.QDragEnterEvent(QtCore.QPoint(5, 5), actions, mime, QtCore.Qt.LeftButton, modifiers)
    event.keep_mime_alive = mime
    return event


def _flush(qapp):
    # The drop handlers defer loading with QTimer.singleShot(0, ...)
    for _ in range(3):
        qapp.processEvents()


def test_window_drop_of_preset_loads_it_after_the_drop_returns(window, qapp, monkeypatch, tmp_path):
    preset = tmp_path / "dropped.json"
    preset.write_text("{}")
    seen = []
    monkeypatch.setattr(window, "load_state_from_path", lambda p: seen.append(p) or True)

    mime = _mime_for(str(tmp_path / "readme.txt"), str(preset))
    event = _drop_event(mime)
    window.dropEvent(event)
    assert event.isAccepted()
    assert seen == []  # deferred, so the drag source is not blocked
    _flush(qapp)
    assert [Path(p) for p in seen] == [preset]


def test_window_drop_of_tiff_loads_the_image(window, qapp, monkeypatch, tmp_path):
    tiff = tmp_path / "stack.tif"
    seen = []
    monkeypatch.setattr(window.data_handler.loader_widget, "load_tiff", lambda p: seen.append(p))
    window.dropEvent(_drop_event(_mime_for(str(tiff))))
    _flush(qapp)
    assert [Path(p) for p in seen] == [tiff]


def test_window_ignores_unsupported_drops(window, qapp, monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(window, "load_state_from_path", lambda p: seen.append(p) or True)
    monkeypatch.setattr(window.data_handler.loader_widget, "load_tiff", lambda p: seen.append(p))

    mime = _mime_for(str(tmp_path / "notes.txt"))
    enter = _drag_enter_event(mime)
    window.dragEnterEvent(enter)
    assert not enter.isAccepted()

    drop = _drop_event(mime)
    window.dropEvent(drop)
    _flush(qapp)
    assert not drop.isAccepted()
    assert seen == []


def test_file_drag_over_an_image_view_reaches_the_main_window(window, qapp, tmp_path):
    """pyqtgraph views and docks must pass file drags up to the main window."""
    import pyqtgraph as pg

    views = [v for v in window.findChildren(pg.GraphicsView) if v.isVisible()]
    assert views, "expected visible pyqtgraph views in the main window"

    received = []
    original = window.dragEnterEvent

    def spy(event):
        received.append(event)
        original(event)

    window.dragEnterEvent = spy
    try:
        mime = _mime_for(str(tmp_path / "session.json"))
        enter = _drag_enter_event(mime)
        QtWidgets.QApplication.sendEvent(views[0].viewport(), enter)
    finally:
        del window.dragEnterEvent
    assert received, "the drag never reached MainApplication.dragEnterEvent"
    assert enter.isAccepted()


def test_drop_zone_emits_preset_dropped(window, qapp, tmp_path, warnings_shown):
    # warnings_shown: the real load_state_from_path also receives the signal
    # and warns about the missing file; no modal dialog in a headless run.
    loader = window.data_handler.loader_widget
    preset = tmp_path / "zone.json"
    emitted = []
    loader.presetRequested.connect(emitted.append)
    try:
        event = _drop_event(_mime_for(str(preset)))
        loader.drop_event(event)
        assert event.isAccepted()
        _flush(qapp)
    finally:
        loader.presetRequested.disconnect(emitted.append)
    assert [Path(p) for p in emitted] == [preset]


def test_drop_zone_loads_tiff(window, qapp, monkeypatch, tmp_path):
    loader = window.data_handler.loader_widget
    tiff = tmp_path / "zone.tiff"
    seen = []
    monkeypatch.setattr(loader, "load_tiff", lambda p: seen.append(p))
    loader.drop_event(_drop_event(_mime_for(str(tiff))))
    _flush(qapp)
    assert [Path(p) for p in seen] == [tiff]


def test_drop_zone_rejects_other_files(window, qapp, monkeypatch, tmp_path):
    loader = window.data_handler.loader_widget
    seen = []
    monkeypatch.setattr(loader, "load_tiff", lambda p: seen.append(p))
    loader.presetRequested.connect(seen.append)
    try:
        event = _drop_event(_mime_for(str(tmp_path / "old.preset")))
        loader.drop_event(event)
        _flush(qapp)
    finally:
        loader.presetRequested.disconnect(seen.append)
    assert seen == []
    assert "Invalid file type" in loader.drag_label.text()


def test_preset_dropped_signal_is_wired_to_the_loader(window, qapp, tmp_path, warnings_shown):
    """The drop zone's signal reaches the real load_state_from_path."""
    path = tmp_path / "zone_not_a_preset.json"
    path.write_text(json.dumps({"custom_values": [1.0]}))
    window.data_handler.loader_widget.presetRequested.emit(str(path))
    _flush(qapp)
    assert len(warnings_shown) == 1 and "not an HS-MOSAIC preset" in warnings_shown[0][1]


# ── review findings: regression tests ────────────────────────────────────────

@pytest.mark.parametrize("name", ["session.json", "stack.tif"])
def test_shift_drop_from_explorer_is_accepted_as_copy_not_move(window, qapp, monkeypatch, tmp_path,
                                                               warnings_shown, name):
    """Accepting Explorer's proposed Move (Shift held) makes Explorer delete the file."""
    monkeypatch.setattr(window, "load_state_from_path", lambda p: True)
    loader = window.data_handler.loader_widget
    monkeypatch.setattr(loader, "load_tiff", lambda p: None)
    mime = _mime_for(str(tmp_path / name))

    enter = _drag_enter_event(mime, EXPLORER_ACTIONS, QtCore.Qt.ShiftModifier)
    window.dragEnterEvent(enter)
    assert enter.isAccepted() and enter.dropAction() == QtCore.Qt.CopyAction

    drop = _drop_event(mime, EXPLORER_ACTIONS, QtCore.Qt.ShiftModifier)
    assert drop.proposedAction() == QtCore.Qt.MoveAction  # what Qt proposes with Shift
    window.dropEvent(drop)
    assert drop.isAccepted() and drop.dropAction() == QtCore.Qt.CopyAction

    zone_enter = _drag_enter_event(mime, EXPLORER_ACTIONS, QtCore.Qt.ShiftModifier)
    loader.drag_enter_event(zone_enter)
    assert zone_enter.isAccepted() and zone_enter.dropAction() == QtCore.Qt.CopyAction

    zone_drop = _drop_event(mime, EXPLORER_ACTIONS, QtCore.Qt.ShiftModifier)
    loader.drop_event(zone_drop)
    assert zone_drop.isAccepted() and zone_drop.dropAction() == QtCore.Qt.CopyAction
    _flush(qapp)  # presetRequested reaches the real loader: warnings_shown keeps it headless


def test_move_only_drop_is_refused(window, qapp, monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(window, "load_state_from_path", lambda p: seen.append(p) or True)
    drop = _drop_event(_mime_for(str(tmp_path / "session.json")), QtCore.Qt.MoveAction)
    window.dropEvent(drop)
    _flush(qapp)
    assert not drop.isAccepted()
    assert seen == []


@pytest.mark.parametrize("flag", ["_seed_building", "_analysis_running"])
def test_file_drops_are_refused_while_seeds_build_or_analysis_runs(window, qapp, monkeypatch, tmp_path, flag):
    monkeypatch.setattr(window.analysis_manager, flag, True)
    loader = window.data_handler.loader_widget
    seen = []
    monkeypatch.setattr(loader, "load_tiff", lambda p: seen.append(p))
    loader.presetRequested.connect(seen.append)

    preset = tmp_path / "session.json"
    preset.write_text(json.dumps({"num_components": 7}))
    n_before = window.analysis_manager.num_components_spinbox.value()

    try:
        for name in ("session.json", "stack.tif"):
            mime = _mime_for(str(tmp_path / name))
            enter = _drag_enter_event(mime)
            window.dragEnterEvent(enter)
            assert not enter.isAccepted()
            drop = _drop_event(mime)
            window.dropEvent(drop)
            assert not drop.isAccepted()
            zone_enter = _drag_enter_event(mime)
            loader.drag_enter_event(zone_enter)
            assert not zone_enter.isAccepted()
            zone_drop = _drop_event(mime)
            loader.drop_event(zone_drop)
            assert not zone_drop.isAccepted()
        _flush(qapp)
    finally:
        loader.presetRequested.disconnect(seen.append)
    assert seen == []

    # A load that was already scheduled when seed building started is refused too.
    assert window.load_state_from_path(str(preset)) is False
    assert window.analysis_manager.num_components_spinbox.value() == n_before
    assert "Wait until seed building" in window.readout_label.text()


def test_load_preset_dialog_is_not_opened_while_busy(window, monkeypatch):
    monkeypatch.setattr(window.analysis_manager, "_seed_building", True)
    infos, dialogs = [], []
    monkeypatch.setattr(QtWidgets.QMessageBox, "information",
                        staticmethod(lambda *a, **k: infos.append(a[2])))
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName",
                        staticmethod(lambda *a, **k: dialogs.append(a) or ("", "")))
    window.load_state()
    assert dialogs == [] and len(infos) == 1


def test_utf8_stitch_preset_loads_like_the_stitching_tab_does(window, tmp_path, warnings_shown):
    stitch_manager = window.data_handler.loader_widget.stitch_manager
    state = stitch_manager.export_state()
    state["pattern"] = "*_µm_Δ.tif"
    path = tmp_path / "stitch_utf8.json"
    path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    assert window.load_state_from_path(str(path)) is True
    assert stitch_manager.export_state()["pattern"] == "*_µm_Δ.tif"
    assert warnings_shown == []


def test_read_preset_json_accepts_utf8_bom(tmp_path):
    from hs_mosaic.widgets.preset_files import read_preset_json

    path = tmp_path / "bom.json"
    path.write_bytes(b"\xef\xbb\xbf" + json.dumps({"unit": "µm"}, ensure_ascii=False).encode("utf-8"))
    assert read_preset_json(str(path)) == {"unit": "µm"}


def test_read_preset_json_falls_back_to_the_locale_codec(tmp_path):
    import codecs
    import locale

    from hs_mosaic.widgets.preset_files import read_preset_json

    encoding = locale.getpreferredencoding(False)
    if codecs.lookup(encoding).name == "utf-8":
        pytest.skip("locale codec is UTF-8; there is no second codec to fall back to")
    try:
        raw = '{"unit": "µm"}'.encode(encoding)
    except UnicodeEncodeError:
        pytest.skip(f"locale codec {encoding} cannot encode the test text")
    path = tmp_path / "legacy.json"
    path.write_bytes(raw)
    assert read_preset_json(str(path)) == {"unit": "µm"}


def test_drop_zone_clears_an_old_error_after_a_valid_drop(window, qapp, monkeypatch, tmp_path, warnings_shown):
    # warnings_shown: presetRequested also reaches the real load_state_from_path
    # (connected at start-up), which warns about the missing file.
    loader = window.data_handler.loader_widget
    ok_text = loader._drag_label_ok_text
    loader.drop_event(_drop_event(_mime_for(str(tmp_path / "notes.txt"))))
    assert "Invalid file type" in loader.drag_label.text()

    monkeypatch.setattr(window, "load_state_from_path", lambda p: True)
    emitted = []
    loader.presetRequested.connect(emitted.append)
    try:
        loader.drop_event(_drop_event(_mime_for(str(tmp_path / "stitch.json"))))
        _flush(qapp)
    finally:
        loader.presetRequested.disconnect(emitted.append)
    assert loader.drag_label.text() == ok_text
    assert len(emitted) == 1


def test_stitch_drop_zone_leaves_presets_to_the_main_window(window, tmp_path):
    stitch_manager = window.data_handler.loader_widget.stitch_manager
    folder_before = getattr(stitch_manager, "_folder", None)

    preset_enter = _drag_enter_event(_mime_for(str(tmp_path / "stitch.json")))
    stitch_manager._drag_enter(preset_enter)
    assert not preset_enter.isAccepted()  # so the drag propagates up to MainApplication

    preset_drop = _drop_event(_mime_for(str(tmp_path / "stitch.json")))
    stitch_manager._drop(preset_drop)
    assert getattr(stitch_manager, "_folder", None) == folder_before

    tile_enter = _drag_enter_event(_mime_for(str(tmp_path / "tile_001.tif")))
    stitch_manager._drag_enter(tile_enter)
    assert tile_enter.isAccepted()


def test_tiff_dropped_on_the_stitching_tab_selects_the_tile_folder(window, qapp, monkeypatch, tmp_path):
    loader = window.data_handler.loader_widget
    stitch_manager = loader.stitch_manager
    tabs = loader.findChild(QtWidgets.QTabWidget)
    page_index = next(i for i in range(tabs.count()) if tabs.tabText(i) == "HS Image Stitching")
    previous_index = tabs.currentIndex()
    tabs.setCurrentIndex(page_index)
    qapp.processEvents()
    try:
        # A point the stitching page really occupies on screen. The page sits
        # in a scroll area, so its own rect (or a child's) can be clipped.
        page = stitch_manager.stitch_data_widget
        visible = page.visibleRegion().boundingRect()
        assert not visible.isEmpty(), "stitching page not visible in the test window"
        pos = page.mapTo(window, visible.center())
        assert window._is_on_stitch_page(pos)
        assert not window._is_on_stitch_page(QtCore.QPoint(5, 5))

        folders, tiffs = [], []
        monkeypatch.setattr(stitch_manager, "set_folder", lambda p: folders.append(p))
        monkeypatch.setattr(loader, "load_tiff", lambda p: tiffs.append(p))
        tile = tmp_path / "tiles" / "tile_001.tif"
        window.dropEvent(_drop_event(_mime_for(str(tile)), pos=pos))
        _flush(qapp)
        assert [Path(f) for f in folders] == [tile.parent]
        assert tiffs == []
    finally:
        tabs.setCurrentIndex(previous_index)
        qapp.processEvents()


def test_clicking_the_drop_zone_can_open_a_preset_or_a_tiff(window, monkeypatch, tmp_path, warnings_shown):
    loader = window.data_handler.loader_widget
    picks = iter([str(tmp_path / "session.json"), str(tmp_path / "stack.tif"), ""])
    filters = []

    def fake_dialog(parent, caption, directory, file_filter, *a, **k):
        filters.append(file_filter)
        return next(picks), ""

    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", staticmethod(fake_dialog))
    presets, tiffs = [], []
    monkeypatch.setattr(loader, "load_tiff", lambda p: tiffs.append(p))
    monkeypatch.setattr(window, "load_state_from_path", lambda p: True)
    loader.presetRequested.connect(presets.append)
    try:
        for _ in range(3):  # a preset, a TIFF, then a cancelled dialog
            loader.browse_tiff_or_preset(None)
    finally:
        loader.presetRequested.disconnect(presets.append)
    assert "*.json" in filters[0] and "*.tif" in filters[0]
    assert [Path(p).name for p in presets] == ["session.json"]
    assert [Path(p).name for p in tiffs] == ["stack.tif"]


def test_open_tiff_menu_routes_a_forced_json_to_the_preset_loader(window, monkeypatch, tmp_path, warnings_shown):
    loader = window.data_handler.loader_widget
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName",
                        staticmethod(lambda *a, **k: (str(tmp_path / "session.json"), "")))
    tiffs, presets = [], []
    monkeypatch.setattr(loader, "load_tiff", lambda p: tiffs.append(p))
    monkeypatch.setattr(window, "load_state_from_path", lambda p: True)
    loader.presetRequested.connect(presets.append)
    try:
        loader.load_image_from_file_dialog(False)  # QAction.triggered passes checked=False
    finally:
        loader.presetRequested.disconnect(presets.append)
    assert tiffs == [] and len(presets) == 1
