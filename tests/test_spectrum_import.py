"""Importing reference spectra into the ROI manager (file menu and drag and drop).

Covers ``SpectrumLoader`` (CSV parsing; on a custom, discrete axis matching
channels by label, by value or by file order without interpolation; on a
calculated axis interpolation), the ROI manager's import paths and the
channel-order warning, the drop handling of its two docks (``FileDropDock``),
and keeping imported spectra on the right channels when the axis changes.

Run headless:  QT_QPA_PLATFORM=offscreen python -m pytest tests -q
"""
from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

# hs_mosaic.app preloads torch before PyQt (Windows DLL import order), so it
# is imported before any Qt module.
from hs_mosaic import app as app_module  # noqa: E402
from hs_mosaic.widgets.file_drop_dock import FileDropDock  # noqa: E402
from hs_mosaic.widgets.preset_files import local_files_with_extension  # noqa: E402
from hs_mosaic.widgets.spectrum_loader import SpectrumLoader, channel_label_key  # noqa: E402
from PyQt5 import QtCore, QtGui, QtWidgets  # noqa: E402

# The custom channel labels of the multi-filter light-sheet data this was
# reported on, and two spectra exported from it with ROI > Export spectrum.
LABELS = ["470/40 - 525 /50", "546/10 - 632/60", "546/10 - 690/50", "577/25 -632/60",
          "577/25 - 690/50", "640/30-690/50", "640/30-810 /90"]
AUTOFLU = [43927.049019607846, 4186.764705882353, 4725.254901960784, 4883.813725490196,
           4307.745098039216, 3708.6960784313724, 3576.5196078431372]
PHANTOM = [341.2402597402597, 195.62337662337663, 678.5584415584416, 5319.720779220779,
           3498.0194805194806, 16783.551948051947, 900.1493506493506]
AXIS = np.arange(7, dtype=np.float32)  # custom labels without values: channel numbers


def _label_csv(path: Path, labels, values, header="Channel Label, rel. Intensity (a.u.)", encoding="utf-8"):
    lines = [header] if header is not None else []
    lines += [f"{label},{value!r}" for label, value in zip(labels, values)]
    path.write_text("\n".join(lines) + "\n", encoding=encoding)
    return path


def _loader(target=AXIS, labels=LABELS, discrete=True) -> SpectrumLoader:
    """Loader for an image axis; by default the custom 7-label axis (discrete)."""
    return SpectrumLoader(target_wavenumbers=target, target_labels=labels, discrete_axis=discrete)


# ── SpectrumLoader: channel-label files ─────────────────────────────────────

def test_label_csv_is_matched_to_the_image_channels_by_name(tmp_path):
    path = _label_csv(tmp_path / "autoflu.csv", LABELS, AUTOFLU)
    loader = _loader()
    spectra = loader.load_spectrum(str(path))
    assert loader.mapping == "by_label"
    np.testing.assert_allclose(spectra[0], AUTOFLU)
    assert np.isfinite(spectra[0]).all()
    assert loader.names == ["autoflu"]  # generic export header -> file name


def test_label_rows_in_another_order_or_spelling_are_put_on_the_right_channel(tmp_path):
    order = [6, 0, 3, 1, 5, 2, 4]
    respelled = [LABELS[i].replace(" ", "").upper() if i % 2 else f"  {LABELS[i]} " for i in order]
    path = _label_csv(tmp_path / "shuffled.csv", respelled, [AUTOFLU[i] for i in order])
    loader = _loader()
    np.testing.assert_allclose(loader.load_spectrum(str(path))[0], AUTOFLU)
    assert loader.mapping == "by_label"


def test_extra_file_channels_are_left_out(tmp_path):
    path = _label_csv(tmp_path / "more.csv", LABELS + ["405/20 - 450/50"], AUTOFLU + [1.0])
    loader = _loader()
    np.testing.assert_allclose(loader.load_spectrum(str(path))[0], AUTOFLU)
    assert loader.unused_labels == ["405/20 - 450/50"]


def test_unmatched_labels_with_same_count_are_taken_in_file_order(tmp_path):
    other = [f"filter {i}" for i in range(7)]
    path = _label_csv(tmp_path / "other.csv", other, PHANTOM)
    loader = _loader()
    np.testing.assert_allclose(loader.load_spectrum(str(path))[0], PHANTOM)
    assert loader.mapping == "by_position"
    assert "don't match the image's" in loader.position_note
    assert "'470/40 - 525 /50'" in loader.position_note


def test_unmatched_labels_with_other_count_are_refused(tmp_path):
    path = _label_csv(tmp_path / "short.csv", ["a", "b", "c"], [1.0, 2.0, 3.0])
    with pytest.raises(ValueError, match="the file has 3 channels while the image has 7"):
        _loader().load_spectrum(str(path))


def test_label_file_on_an_axis_without_labels_is_taken_in_file_order(tmp_path):
    path = _label_csv(tmp_path / "autoflu.csv", LABELS, AUTOFLU)
    loader = _loader(labels=None, discrete=False)
    np.testing.assert_allclose(loader.load_spectrum(str(path))[0], AUTOFLU)
    assert loader.mapping == "by_position"
    assert "the image's spectral axis has none" in loader.position_note


def test_repeated_labels_are_not_matched_by_name(tmp_path):
    path = _label_csv(tmp_path / "dup.csv", LABELS + [LABELS[0]], AUTOFLU + [1.0])
    with pytest.raises(ValueError, match="more than once"):
        _loader().load_spectrum(str(path))


def test_channel_numbers_on_a_labels_only_axis_are_matched_by_index(tmp_path):
    # the reporter's spectrum_phantom_seq_idx.csv: "Channel Label" header, rows 0..6.
    # The labels-only axis has the values 0..6, so this is a channel-number match,
    # which nothing in the file confirms: the GUI warns about it.
    rows = [3, 0, 6, 1, 5, 2, 4]
    path = _label_csv(tmp_path / "spectrum_phantom_seq_idx.csv", [str(i) for i in rows], [PHANTOM[i] for i in rows])
    loader = _loader()
    np.testing.assert_allclose(loader.load_spectrum(str(path))[0], PHANTOM)
    assert loader.mapping == "by_index"
    assert "by number" in loader.position_note


FILTERS = ["DAPI", "FITC", "Cy5"]  # labelled axis that also has channel values (nm)


def test_repeated_channel_values_in_the_same_order_match_by_value(tmp_path):
    values = [525.0, 632.0, 690.0, 632.0, 690.0]
    labels = ["A 525", "B 632", "B 690", "C 632", "C 690"]
    path = tmp_path / "pairs.csv"
    path.write_text("Wavelength (nm), s\n" + "\n".join(f"{v},{i}" for i, v in enumerate(values)), encoding="utf-8")
    loader = _loader(target=np.array(values, dtype=np.float32), labels=labels)
    np.testing.assert_allclose(loader.load_spectrum(str(path))[0], [0, 1, 2, 3, 4])
    assert loader.mapping == "by_value"
    # in another order they can't be told apart: file order, and the note says why
    path.write_text("Wavelength (nm), s\n" + "\n".join(f"{v},{i}" for i, v in enumerate(values[::-1])),
                    encoding="utf-8")
    loader.load_spectrum(str(path))
    assert loader.mapping == "by_position"
    assert "channel values repeat" in loader.position_note


def test_channel_values_on_a_labelled_axis_are_matched_by_value_not_interpolated(tmp_path):
    path = tmp_path / "filters.csv"
    path.write_text("Wavelength (nm), s\n690,3\n525.3,1\n632,2\n", encoding="utf-8")
    loader = _loader(target=np.array([525.3, 632.0, 690.0], dtype=np.float32), labels=FILTERS)
    np.testing.assert_allclose(loader.load_spectrum(str(path))[0], [1.0, 2.0, 3.0])
    assert loader.mapping == "by_value"


def test_extra_rows_on_a_labelled_axis_are_refused(tmp_path):
    path = tmp_path / "filters.csv"
    path.write_text("Wavelength (nm), s\n690,3\n525,1\n632,2\n800,9\n", encoding="utf-8")
    with pytest.raises(ValueError, match="the file has 4 channels while the image has 3"):
        _loader(target=np.array([525.0, 632.0, 690.0]), labels=FILTERS).load_spectrum(str(path))


def test_other_axis_values_on_a_labelled_axis_are_taken_in_file_order(tmp_path):
    path = _label_csv(tmp_path / "one_based.csv", [str(i) for i in range(1, 8)], AUTOFLU, header="Channel, s")
    loader = _loader()
    np.testing.assert_allclose(loader.load_spectrum(str(path))[0], AUTOFLU)  # no interpolation shift
    assert loader.mapping == "by_position"
    assert "made of named channels" in loader.position_note


def test_continuous_spectrum_on_a_labelled_axis_is_refused_not_interpolated(tmp_path):
    path = tmp_path / "spectrometer.csv"
    x = np.linspace(400, 800, 401)
    path.write_text("Wavelength (nm), s\n" + "\n".join(f"{v},{v / 10}" for v in x), encoding="utf-8")
    loader = _loader(target=np.array([525.0, 632.0, 690.0]), labels=FILTERS)
    with pytest.raises(ValueError, match="An axis of channel labels or channel numbers is not interpolated"):
        loader.load_spectrum(str(path))
    # the same file on an axis of spectral positions (calculated, or custom numbers) is interpolated
    loader = _loader(target=np.array([525.0, 632.0, 690.0]), labels=None, discrete=False)
    np.testing.assert_allclose(loader.load_spectrum(str(path))[0], [52.5, 63.2, 69.0])
    assert loader.mapping == "interpolated"


def test_numeric_looking_labels_matching_the_image_labels_are_matched_by_name(tmp_path):
    labels = ["405", "488", "561"]
    path = _label_csv(tmp_path / "lasers.csv", ["561", "405", "488"], [3.0, 1.0, 2.0], header="Laser, counts")
    loader = _loader(target=np.arange(3.0), labels=labels)
    np.testing.assert_allclose(loader.load_spectrum(str(path))[0], [1.0, 2.0, 3.0])
    assert loader.mapping == "by_label"
    assert loader.names == ["counts"]


def test_channel_label_key_ignores_case_spaces_and_dash_variants():
    assert channel_label_key(" 577/25 -632/60 ") == channel_label_key("577/25 – 632/60".upper())
    assert channel_label_key("DAPI") != channel_label_key("FITC")


# ── SpectrumLoader: numeric files and parsing ───────────────────────────────

def test_numeric_csv_is_interpolated_onto_the_image_axis(tmp_path):
    path = tmp_path / "raman.csv"
    path.write_text("Wavenumber (1/cm), lipid\n2800,0\n2900,10\n3000,20\n", encoding="utf-8")
    loader = SpectrumLoader(target_wavenumbers=np.array([2850.0, 2950.0]))
    np.testing.assert_allclose(loader.load_spectrum(str(path))[0], [5.0, 15.0])
    assert loader.names == ["lipid"]


def test_interpolating_an_unsorted_file_keeps_its_row_order(tmp_path):
    path = tmp_path / "unsorted.csv"
    path.write_text("Wavenumber (1/cm), s\n3000,20\n2800,0\n2900,10\n", encoding="utf-8")
    loader = SpectrumLoader(target_wavenumbers=np.array([2850.0]))
    np.testing.assert_allclose(loader.load_spectrum(str(path))[0], [5.0])
    np.testing.assert_allclose(loader.spectra[0], [20.0, 0.0, 10.0])
    assert loader.labels == ["3000", "2800", "2900"]


def test_numeric_axis_that_misses_the_image_axis_is_refused(tmp_path):
    path = tmp_path / "nm.csv"
    path.write_text("Wavelength (nm), s\n500,1\n600,2\n", encoding="utf-8")
    with pytest.raises(ValueError, match="does not overlap"):
        _loader(labels=None, discrete=False).load_spectrum(str(path))


def test_hash_header_from_savetxt_names_multiple_columns(tmp_path):
    path = tmp_path / "H_seeds.csv"
    data = np.column_stack([AXIS, AUTOFLU, PHANTOM])
    np.savetxt(path, data, delimiter=",", header="Channel, lipid, protein")
    loader = _loader(labels=None, discrete=False)
    spectra = loader.load_spectrum(str(path))
    assert loader.mapping == "interpolated"
    assert loader.names == ["lipid", "protein"]
    np.testing.assert_allclose(spectra[1], PHANTOM)


@pytest.mark.parametrize(
    "header",
    ["Wavenumber,0,1", ",0,1", "Wavenumber (1/cm),1,2", "# Wavenumber (1/cm), 0, 1", "Channel,0,1"],
)
def test_header_with_numeric_column_names_is_a_header(tmp_path, header):
    # pandas DataFrame.to_csv with integer columns, np.savetxt with numeric names
    path = tmp_path / "numeric_names.csv"
    rows = [f"{w},{a},{p}" for w, a, p in zip(AXIS, AUTOFLU, PHANTOM)]
    path.write_text("\n".join([header] + rows) + "\n", encoding="utf-8")
    loader = _loader(labels=None, discrete=False)
    spectra = loader.load_spectrum(str(path))
    assert loader.mapping == "interpolated"
    np.testing.assert_allclose(spectra[0], AUTOFLU)
    assert len(loader.spectra[0]) == 7


def test_labels_starting_with_hash_are_data(tmp_path):
    labels = [f"#{i}" for i in range(1, 8)]
    path = _label_csv(tmp_path / "hash.csv", labels, AUTOFLU)
    loader = _loader(labels=labels)
    np.testing.assert_allclose(loader.load_spectrum(str(path))[0], AUTOFLU)
    assert loader.mapping == "by_label"


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("2800,nan\n2900,1\n", "Line 1: 'nan' is not a number"),
        ("Wavenumber, s\nnan,nan\n2900,1\n", "Line 2: 'nan' is not a number"),
        ("nan,1\n2900,1\n", "Line 1: 'nan' is not a number"),
        ("Channel Label, s\nBF,nan\n405,1\n", "Line 2: 'nan' is not a number"),
    ],
)
def test_nan_in_the_first_data_row_is_reported_not_taken_as_header(tmp_path, content, message):
    path = tmp_path / "nan_first.csv"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        _loader(target=np.array([2850.0]), labels=None, discrete=False).load_spectrum(str(path))


LASER_LABELS = ["BF", "405", "488", "561", "640"]


@pytest.mark.parametrize("header", ["Channel Label, rel. Intensity (a.u.)", "# Channel Label, s", None])
def test_first_text_label_before_numeric_labels_is_a_channel(tmp_path, header):
    # Export spectrum as CSV on an axis labelled BF, 405, 488, ... (laser lines)
    path = _label_csv(tmp_path / "lasers.csv", LASER_LABELS, [10.0, 20.0, 30.0, 40.0, 50.0], header=header)
    loader = _loader(target=np.arange(5.0), labels=LASER_LABELS)
    np.testing.assert_allclose(loader.load_spectrum(str(path))[0], [10.0, 20.0, 30.0, 40.0, 50.0])
    assert loader.mapping == "by_label"


def test_pandas_header_with_empty_index_name_over_label_rows(tmp_path):
    # pd.Series(values, index=labels).to_csv() writes ",0" over the label rows
    path = _label_csv(tmp_path / "series.csv", [f"f{i}" for i in range(7)], PHANTOM, header=",0")
    loader = _loader()
    np.testing.assert_allclose(loader.load_spectrum(str(path))[0], PHANTOM)
    assert loader.mapping == "by_position" and len(loader.spectra[0]) == 7


def test_title_line_above_the_header_is_skipped(tmp_path):
    path = tmp_path / "titled.csv"
    path.write_text("Reference spectra 2026\nWavenumber (1/cm), lipid\n2800,0\n2900,10\n", encoding="utf-8")
    loader = _loader(target=np.array([2850.0]), labels=None, discrete=False)
    np.testing.assert_allclose(loader.load_spectrum(str(path))[0], [5.0])
    assert loader.names == ["lipid"]


def test_file_without_header_keeps_its_first_row(tmp_path):
    path = _label_csv(tmp_path / "bare.csv", LABELS, AUTOFLU, header=None)
    loader = _loader()
    np.testing.assert_allclose(loader.load_spectrum(str(path))[0], AUTOFLU)
    assert loader.names == ["bare"]


def test_several_generic_columns_are_named_after_the_file(tmp_path):
    path = tmp_path / "pair.csv"
    path.write_text("Channel Label,,\n" + "\n".join(f"{l},{a},{p}" for l, a, p in zip(LABELS, AUTOFLU, PHANTOM)),
                    encoding="utf-8")
    loader = _loader()
    loader.load_spectrum(str(path))
    assert loader.names == ["pair 1", "pair 2"]


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-8", "cp1252"])
def test_non_ascii_labels_in_any_common_encoding(tmp_path, encoding):
    labels = ["µ-filter", "Em 525 – 50", "Ex 640"]
    path = _label_csv(tmp_path / "enc.csv", labels, [1.0, 2.0, 3.0], encoding=encoding)
    loader = _loader(target=np.arange(3.0), labels=labels)
    np.testing.assert_allclose(loader.load_spectrum(str(path))[0], [1.0, 2.0, 3.0])


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("Channel Label, s\n470,1\n525,abc\n", "Line 3: 'abc' is not a number"),
        ("Channel Label, s\na,1\nb,2,3\n", "Line 3 has 2 intensity values"),
        ("Channel Label, s\n", "No spectrum data found"),
        ("470/40;525/50;1\n", "No spectrum data found"),
        ("Channel Label, s\na,1\nb,nan\n", "'nan' is not a number"),
    ],
)
def test_malformed_files_raise_a_clear_error(tmp_path, content, message):
    path = tmp_path / "bad.csv"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        _loader().load_spectrum(str(path))


def test_extension_is_case_insensitive_and_unknown_types_are_refused(tmp_path):
    upper = _label_csv(tmp_path / "AUTOFLU.CSV", LABELS, AUTOFLU)
    np.testing.assert_allclose(_loader().load_spectrum(str(upper))[0], AUTOFLU)
    other = tmp_path / "spectrum.xlsx"
    other.write_bytes(b"PK")
    with pytest.raises(ValueError, match="Unsupported spectrum file type"):
        _loader().load_spectrum(str(other))


def test_without_an_image_axis_the_loader_says_to_load_an_image(tmp_path):
    path = _label_csv(tmp_path / "autoflu.csv", LABELS, AUTOFLU)
    with pytest.raises(ValueError, match="Load an image first"):
        SpectrumLoader(target_wavenumbers=None).load_spectrum(str(path))


# ── ROI manager import (GUI) ────────────────────────────────────────────────

@pytest.fixture(scope="module")
def qapp():
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    yield app


@pytest.fixture(scope="module")
def window(qapp, tmp_path_factory):
    import tifffile

    win = app_module.MainApplication()
    win.resize(1600, 1000)
    win.show()
    qapp.processEvents()
    stack = tmp_path_factory.mktemp("stack") / "seven_channels.tif"
    tifffile.imwrite(str(stack), (np.arange(7 * 24 * 24, dtype=np.uint16) % 4000).reshape(7, 24, 24))
    win.data_handler.loader_widget.load_tiff(str(stack))
    qapp.processEvents()
    yield win
    rm = win.data_widget.roi_manager
    for roi in rm.rois.copy():
        rm.remove_roi(roi)
    win.close()
    for _ in range(3):
        qapp.processEvents()
    # Let Qt delete the window tree. Left to Python's garbage collector, the
    # destruction order is arbitrary and sometimes crashes the test process.
    win.deleteLater()
    QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
    for _ in range(3):
        qapp.processEvents()
    _forget_dead_pyqtgraph_views()


def _forget_dead_pyqtgraph_views():
    """Drop deleted views from pyqtgraph's global ViewBox registry.

    pyqtgraph refreshes every registered view's menu whenever a view is
    created; entries of the deleted window would make the next module's
    window fail with "wrapped C/C++ object ... has been deleted".
    """
    import pyqtgraph as pg

    from PyQt5 import sip

    def alive(view):
        try:
            widgets = [view, view.menu] + [ctrl.linkCombo for ctrl in view.menu.ctrl]
        except (RuntimeError, AttributeError):
            return False
        return not any(sip.isdeleted(widget) for widget in widgets)

    for view in list(pg.ViewBox.AllViews.keys()):
        if not alive(view):
            pg.ViewBox.AllViews.pop(view, None)
    for name, view in list(pg.ViewBox.NamedViews.items()):
        if not alive(view):
            pg.ViewBox.NamedViews.pop(name, None)


@pytest.fixture
def roi_manager(window, qapp, monkeypatch):
    """The window's ROI manager on a 7-channel image with the custom labels, no rows."""
    _set_axis(window, AXIS, LABELS)
    rm = window.data_widget.roi_manager
    for roi in rm.rois.copy():
        rm.remove_roi(roi)
    monkeypatch.setattr(QtWidgets.QInputDialog, "getInt", staticmethod(lambda *a, **k: (1, True)))
    yield rm
    for roi in rm.rois.copy():
        rm.remove_roi(roi)
    qapp.processEvents()


def _set_axis(window, wavenumbers, labels):
    """Switch the spectral-axis widget to Custom / Manual with these values and labels.

    Goes through the widget's own update (wavenumbers_changed -> the app's
    update_wavenum_changed), as when the user loads custom points.
    """
    widget = window.data_handler.wavenumber_widget
    widget.custom_wavenumbers = np.asarray(wavenumbers, dtype=np.float32)
    widget.custom_axis_labels = None if labels is None else list(labels)
    if widget.source_combo.currentIndex() != 1:
        widget.source_combo.setCurrentIndex(1)
    else:
        widget.update_wavenums()


@pytest.fixture
def dialogs(monkeypatch):
    """Record message boxes instead of opening them; questions answer ``dialogs.answer``."""

    class Recorder(list):
        answer = QtWidgets.QMessageBox.Yes

    shown = Recorder()

    def record(kind):
        def fake(parent, title, text, *args, **kwargs):
            shown.append((kind, title, text))
            return shown.answer if kind == "question" else QtWidgets.QMessageBox.Ok
        return staticmethod(fake)

    for kind in ("warning", "information", "question", "critical"):
        monkeypatch.setattr(QtWidgets.QMessageBox, kind, record(kind))
    return shown


def _rows(rm):
    return [(roi.label, np.asarray(roi.spectrum_data, dtype=float)) for roi in rm.rois]


def test_import_label_csv_adds_a_row_with_the_file_values(roi_manager, dialogs, tmp_path):
    path = _label_csv(tmp_path / "autoflu.csv", LABELS, AUTOFLU)
    assert roi_manager.import_spectrum_file(str(path))
    (label, values), = _rows(roi_manager)
    assert label == "autoflu"
    np.testing.assert_allclose(values, AUTOFLU)
    np.testing.assert_allclose(roi_manager.get_roi_average(roi_manager.rois[0]), AUTOFLU)
    assert dialogs == []


def test_import_menu_uses_the_same_path(roi_manager, dialogs, tmp_path, monkeypatch):
    path = _label_csv(tmp_path / "phantom.csv", LABELS, PHANTOM)
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: (str(path), "")))
    roi_manager.load_spectra()
    np.testing.assert_allclose(_rows(roi_manager)[0][1], PHANTOM)


def test_the_custom_axis_is_known_to_the_roi_manager(roi_manager):
    assert roi_manager.spectral_axis_is_discrete
    assert roi_manager.axis_labels == LABELS


def test_file_order_import_warns(roi_manager, dialogs, tmp_path):
    path = _label_csv(tmp_path / "other.csv", [f"f{i}" for i in range(7)], PHANTOM)
    assert roi_manager.import_spectrum_file(str(path))
    np.testing.assert_allclose(_rows(roi_manager)[0][1], PHANTOM)
    (kind, title, text), = dialogs
    assert kind == "warning" and title == "Spectrum Matched by Channel Order"
    assert "not interpolated" in text and "(470/40 - 525 /50)" in text


def test_matching_labels_import_without_warning(roi_manager, dialogs, tmp_path):
    by_label = _label_csv(tmp_path / "autoflu.csv", LABELS[::-1], AUTOFLU[::-1])
    assert roi_manager.import_spectrum_file(str(by_label))
    assert dialogs == []
    np.testing.assert_allclose(_rows(roi_manager)[0][1], AUTOFLU)


def test_channel_numbers_import_with_a_channel_number_warning(roi_manager, dialogs, tmp_path):
    by_index = _label_csv(tmp_path / "seq_idx.csv", [str(i) for i in range(7)], PHANTOM)
    assert roi_manager.import_spectrum_file(str(by_index))
    np.testing.assert_allclose(_rows(roi_manager)[0][1], PHANTOM)
    (kind, title, text), = dialogs
    assert title == "Spectrum Matched by Channel Number"
    assert "0 to the first channel (470/40 - 525 /50)" in text


def test_calculated_axis_interpolates_and_custom_axis_does_not(roi_manager, dialogs, tmp_path):
    window = roi_manager_window(roi_manager)
    widget = window.data_handler.wavenumber_widget
    path = tmp_path / "ramp.csv"
    path.write_text("Index, s\n" + "\n".join(f"{i},{10 * i}" for i in range(-50, 1000)), encoding="utf-8")
    widget.source_combo.setCurrentIndex(0)  # Calculated: a continuous axis
    try:
        assert not roi_manager.spectral_axis_is_discrete
        assert roi_manager.import_spectrum_file(str(path))
        axis = np.asarray(roi_manager.wavenumbers, dtype=float)
        np.testing.assert_allclose(_rows(roi_manager)[0][1], 10 * axis, rtol=1e-5)
    finally:
        _set_axis(window, AXIS, LABELS)
    assert roi_manager.spectral_axis_is_discrete
    assert not roi_manager.import_spectrum_file(str(path))  # 1050 rows, 7 channels
    assert "not interpolated" in dialogs[-1][2]


def test_custom_axis_of_numbers_only_is_interpolated_and_extrapolated(roi_manager, dialogs, tmp_path):
    window = roi_manager_window(roi_manager)
    custom_nm = [800.0, 850.0, 900.0, 950.0, 1000.0, 1100.0, 1200.0]
    path = tmp_path / "dye.csv"
    path.write_text("Wavelength (nm), dye\n" + "\n".join(f"{w},{w / 10}" for w in range(820, 1101, 10)),
                    encoding="utf-8")
    try:
        _set_axis(window, custom_nm, None)
        assert window.data_handler.wavenumber_widget.is_custom_source_active()
        assert not roi_manager.spectral_axis_is_discrete
        assert roi_manager.import_spectrum_file(str(path))
        # interpolated inside 820..1100 nm, extrapolated flat at the edges (800 -> 82, 1200 -> 110)
        np.testing.assert_allclose(_rows(roi_manager)[0][1], [82.0, 85.0, 90.0, 95.0, 100.0, 110.0, 110.0])
        assert dialogs == []
    finally:
        _set_axis(window, AXIS, LABELS)
        _flush()
    assert roi_manager.spectral_axis_is_discrete


def test_labels_or_default_indices_make_the_custom_axis_discrete(roi_manager):
    window = roi_manager_window(roi_manager)
    widget = window.data_handler.wavenumber_widget
    try:
        _set_axis(window, [525.0, 632.0, 690.0, 700.0, 710.0, 720.0, 730.0], LABELS)  # labels shown
        assert roi_manager.spectral_axis_is_discrete
        widget.custom_wavenumbers = None  # "Default: Indices"
        widget.custom_axis_labels = None
        widget.update_wavenums()
        assert roi_manager.spectral_axis_is_discrete
    finally:
        _set_axis(window, AXIS, LABELS)
        _flush()


def test_mismatched_channel_count_is_reported_and_adds_nothing(roi_manager, dialogs, tmp_path):
    path = _label_csv(tmp_path / "three.csv", ["a", "b", "c"], [1.0, 2.0, 3.0])
    assert not roi_manager.import_spectrum_file(str(path))
    assert roi_manager.rois == []
    (kind, title, text), = dialogs
    assert kind == "warning" and "the file has 3 channels while the image has 7" in text


def test_export_then_import_round_trip_with_labels(roi_manager, dialogs, tmp_path, monkeypatch):
    labels = LABELS[:-1] + ["Em 810 – λ"]  # non-Latin-1: needs the UTF-8 export
    _set_axis(roi_manager_window(roi_manager), AXIS, labels)
    source = _label_csv(tmp_path / "source.csv", labels, AUTOFLU)
    assert roi_manager.import_spectrum_file(str(source))
    exported = tmp_path / "exported.csv"
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName",
                        staticmethod(lambda *a, **k: (str(exported), "")))
    roi_manager.export_roi(roi_manager.rois[0])
    assert exported.read_bytes().startswith(b"\xef\xbb\xbf")  # BOM: Excel reads it as UTF-8
    assert exported.read_text(encoding="utf-8-sig").splitlines()[0] == "Channel Label, rel. Intensity (a.u.)"
    assert roi_manager.import_spectrum_file(str(exported))
    np.testing.assert_allclose(_rows(roi_manager)[1][1], AUTOFLU)
    assert dialogs == []


def roi_manager_window(rm):
    return rm.roi_table.window()


def _flush():
    for _ in range(3):
        QtWidgets.QApplication.processEvents()


def test_relabelled_axis_moves_imported_values_to_their_channels(roi_manager, dialogs, tmp_path):
    path = _label_csv(tmp_path / "autoflu.csv", LABELS, AUTOFLU)
    roi_manager.import_spectrum_file(str(path))
    _set_axis(roi_manager_window(roi_manager), AXIS, LABELS[::-1])
    _flush()
    np.testing.assert_allclose(_rows(roi_manager)[0][1], AUTOFLU[::-1])
    assert dialogs == []


@pytest.mark.parametrize("change", ["rename a label", "switch to Calculated"])
def test_axis_change_never_silently_reorders_a_label_match(roi_manager, dialogs, tmp_path, change):
    path = _label_csv(tmp_path / "shuffled.csv", LABELS[::-1], AUTOFLU[::-1])
    roi_manager.import_spectrum_file(str(path))
    window = roi_manager_window(roi_manager)
    try:
        if change == "rename a label":
            _set_axis(window, AXIS, LABELS[:-1] + ["640/30-810/90 IR"])
        else:
            window.data_handler.wavenumber_widget.source_combo.setCurrentIndex(0)
        _flush()
        # the image's channels did not move: each keeps its value (file order would reverse them)
        np.testing.assert_allclose(_rows(roi_manager)[0][1], AUTOFLU)
        (kind, title, text), = dialogs
        assert title == "Imported Spectrum Kept"
    finally:
        _set_axis(window, AXIS, LABELS)
        _flush()
    np.testing.assert_allclose(_rows(roi_manager)[0][1], AUTOFLU)


def test_spectrum_that_no_longer_fits_stops_being_a_seed_until_it_fits_again(roi_manager, dialogs, tmp_path):
    path = _label_csv(tmp_path / "autoflu.csv", LABELS, AUTOFLU)
    roi_manager.import_spectrum_file(str(path))
    window = roi_manager_window(roi_manager)
    _set_axis(window, np.arange(5, dtype=np.float32), [f"x{i}" for i in range(5)])
    _flush()
    roi = roi_manager.rois[0]
    assert not roi.seed_H_enabled
    assert roi_manager.get_roi_mean_curves() == []  # no 7-value seed on a 5-channel axis
    (kind, title, text), = dialogs
    assert title == "Imported Spectra Don't Fit the Axis" and "autoflu" in text
    _set_axis(window, AXIS, LABELS)
    _flush()
    assert roi.seed_H_enabled
    np.testing.assert_allclose(_rows(roi_manager)[0][1], AUTOFLU)
    assert len(dialogs) == 1


def test_kept_warning_is_shown_once_until_the_match_is_confirmed_again(roi_manager, dialogs, tmp_path):
    path = _label_csv(tmp_path / "shuffled.csv", LABELS[::-1], AUTOFLU[::-1])
    roi_manager.import_spectrum_file(str(path))
    window = roi_manager_window(roi_manager)
    try:
        _set_axis(window, AXIS, LABELS[:-1] + ["renamed 1"])
        _flush()
        _set_axis(window, AXIS, LABELS[:-1] + ["renamed 2"])
        _flush()
        _set_axis(window, AXIS, ["other"] + LABELS[1:-1] + ["renamed 3"])
        _flush()
        assert [title for _, title, _ in dialogs] == ["Imported Spectrum Kept"]
        _set_axis(window, AXIS, LABELS)  # confirmed again: silent
        _flush()
        assert len(dialogs) == 1
        _set_axis(window, AXIS, LABELS[:-1] + ["renamed 4"])  # lost again: warned again
        _flush()
        assert [title for _, title, _ in dialogs] == ["Imported Spectrum Kept"] * 2
        np.testing.assert_allclose(_rows(roi_manager)[0][1], AUTOFLU)
    finally:
        _set_axis(window, AXIS, LABELS)
        _flush()


def test_transient_axis_states_in_one_update_report_only_the_final_state(roi_manager, dialogs, tmp_path):
    # Loading a TIFF with another channel count while Custom is active: the
    # widget first switches to Calculated (same count), then the count changes.
    roi_manager.import_spectrum_file(str(_label_csv(tmp_path / "autoflu.csv", LABELS, AUTOFLU)))
    window = roi_manager_window(roi_manager)
    try:
        window.data_handler.wavenumber_widget.source_combo.setCurrentIndex(0)
        _set_axis(window, np.arange(5, dtype=np.float32), None)
        _flush()
        assert [title for _, title, _ in dialogs] == ["Imported Spectra Don't Fit the Axis"]
        assert not roi_manager.rois[0].seed_H_enabled
    finally:
        _set_axis(window, AXIS, LABELS)
        _flush()
    assert roi_manager.rois[0].seed_H_enabled


def test_calculated_axis_without_overlap_switches_the_seed_off(roi_manager, dialogs, tmp_path):
    path = tmp_path / "raman.csv"
    path.write_text("Wavenumber (1/cm), lipid\n" + "\n".join(f"{v},{v / 100}" for v in range(2700, 3101, 10)),
                    encoding="utf-8")
    calculated = np.linspace(2800, 3000, 7)
    roi_manager.spectral_axis_is_discrete = False
    roi_manager.set_axis_labels(None)
    roi_manager.update_wavenumbers(calculated)
    try:
        assert roi_manager.import_spectrum_file(str(path))
        roi_manager.update_wavenumbers(np.linspace(500, 600, 7))  # unit switched to nm: no overlap
        _flush()
        assert not roi_manager.rois[0].seed_H_enabled
        (kind, title, text), = dialogs
        assert title == "Imported Spectra Don't Fit the Axis" and "does not overlap" in text
        roi_manager.update_wavenumbers(calculated)
        _flush()
        assert roi_manager.rois[0].seed_H_enabled
        np.testing.assert_allclose(_rows(roi_manager)[0][1], calculated / 100)
    finally:
        _set_axis(roi_manager_window(roi_manager), AXIS, LABELS)
        _flush()


def test_a_seed_the_user_switched_off_stays_off(roi_manager, dialogs, tmp_path):
    roi_manager.import_spectrum_file(str(_label_csv(tmp_path / "autoflu.csv", LABELS, AUTOFLU)))
    window = roi_manager_window(roi_manager)
    _set_axis(window, np.arange(5, dtype=np.float32), None)
    _flush()
    assert not roi_manager.rois[0].seed_H_enabled
    roi_manager.set_row_seed_enabled(0, True)   # the user turns it on ...
    roi_manager.set_row_seed_enabled(0, False)  # ... and off again
    _set_axis(window, AXIS, LABELS)
    _flush()
    assert not roi_manager.rois[0].seed_H_enabled


def _write_lut_preset(path, seeds, wave_numbers, with_seeds=True):
    lines = ["colormap_colors = [(255, 0, 0), (0, 255, 0)]", f"wave_numbers = {list(wave_numbers)}"]
    if with_seeds:
        lines.append(f"seeds = {[list(map(float, s)) for s in seeds]}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def lut_and_rois_choice(monkeypatch):
    """Answer the LUT preset mode box with 'LUTs + ROIs' without showing it."""
    monkeypatch.setattr(QtWidgets.QMessageBox, "exec_", lambda self: 0)
    monkeypatch.setattr(QtWidgets.QMessageBox, "clickedButton",
                        lambda self: next(b for b in self.buttons() if b.text() == "LUTs + ROIs"))


def test_lut_preset_without_seeds_applies_luts_without_error(roi_manager, dialogs, tmp_path, lut_and_rois_choice):
    path = _write_lut_preset(tmp_path / "colors.preset", [], range(7), with_seeds=False)
    roi_manager.import_lut_preset_file(str(path))
    assert roi_manager.rois == [] and dialogs == []


def test_lut_preset_warns_about_channel_numbers_before_asking_to_delete_rois(
        roi_manager, dialogs, tmp_path, lut_and_rois_choice):
    roi_manager.import_spectrum_file(str(_label_csv(tmp_path / "autoflu.csv", LABELS, AUTOFLU)))
    path = _write_lut_preset(tmp_path / "seeds.preset", [PHANTOM, AUTOFLU], range(7))
    roi_manager.import_lut_preset_file(str(path))
    assert [title for _, title, _ in dialogs] == ["Spectrum Matched by Channel Number", "Delete all ROIs?"]
    assert [label for label, _ in _rows(roi_manager)] == ["seeds H0", "seeds H1"]
    np.testing.assert_allclose(_rows(roi_manager)[0][1], PHANTOM)


def test_broken_lut_preset_shows_a_warning(roi_manager, dialogs, tmp_path):
    path = tmp_path / "broken.preset"
    path.write_text("colormap_colors = [(1, 2\n", encoding="utf-8")
    roi_manager.import_lut_preset_file(str(path))
    assert dialogs and dialogs[0][1] == "Preset Load Failed"
    assert roi_manager.rois == []


# ── drag and drop onto the ROI manager docks ────────────────────────────────

def _send_drop(window, widget, paths, actions=QtCore.Qt.CopyAction | QtCore.Qt.MoveAction,
               modifiers=QtCore.Qt.NoModifier):
    """Drag ``paths`` over ``widget`` and drop, through the window like the platform does."""
    mime = QtCore.QMimeData()
    mime.setUrls([QtCore.QUrl.fromLocalFile(str(p)) for p in paths])
    pos = widget.mapTo(window, widget.visibleRegion().boundingRect().center())
    handle = window.windowHandle()
    enter = QtGui.QDragEnterEvent(pos, actions, mime, QtCore.Qt.LeftButton, modifiers)
    QtWidgets.QApplication.sendEvent(handle, enter)
    move = QtGui.QDragMoveEvent(pos, actions, mime, QtCore.Qt.LeftButton, modifiers)
    QtWidgets.QApplication.sendEvent(handle, move)
    drop = QtGui.QDropEvent(QtCore.QPointF(pos), actions, mime, QtCore.Qt.LeftButton, modifiers)
    QtWidgets.QApplication.sendEvent(handle, drop)
    result = (enter.isAccepted(), drop.isAccepted(), drop.dropAction())
    for _ in range(3):
        QtWidgets.QApplication.processEvents()
    return result


@pytest.mark.parametrize("target", ["table", "plot"])
def test_csv_dropped_on_a_roi_manager_dock_is_imported(roi_manager, dialogs, tmp_path, target):
    path = _label_csv(tmp_path / "autoflu.csv", LABELS, AUTOFLU)
    widget = roi_manager.roi_table.viewport() if target == "table" else roi_manager.roi_plotter.viewport()
    entered, dropped, action = _send_drop(roi_manager_window(roi_manager), widget, [path])
    assert entered and dropped and action == QtCore.Qt.CopyAction
    np.testing.assert_allclose(_rows(roi_manager)[0][1], AUTOFLU)


def test_shift_drop_of_several_files_imports_each_as_a_copy(roi_manager, dialogs, tmp_path):
    first = _label_csv(tmp_path / "autoflu.csv", LABELS, AUTOFLU)
    second = _label_csv(tmp_path / "phantom.csv", LABELS, PHANTOM)
    skipped = tmp_path / "notes.md"
    skipped.write_text("x", encoding="utf-8")
    _, dropped, action = _send_drop(roi_manager_window(roi_manager), roi_manager.roi_table.viewport(),
                                    [first, skipped, second], modifiers=QtCore.Qt.ShiftModifier)
    assert dropped and action == QtCore.Qt.CopyAction
    assert [label for label, _ in _rows(roi_manager)] == ["autoflu", "phantom"]


def test_tiff_dropped_on_a_roi_manager_dock_still_loads_as_image(roi_manager, dialogs, tmp_path, monkeypatch):
    window = roi_manager_window(roi_manager)
    loads = []
    monkeypatch.setattr(window.data_handler.loader_widget, "load_tiff", lambda p: loads.append(p))
    stack = tmp_path / "other.tif"
    stack.write_bytes(b"II*\x00")
    _, dropped, _ = _send_drop(window, roi_manager.roi_plotter.viewport(), [stack])
    assert dropped and [Path(p) for p in loads] == [stack]
    assert roi_manager.rois == []


def test_unsupported_file_on_a_roi_manager_dock_is_refused(roi_manager, dialogs, tmp_path):
    image = tmp_path / "picture.png"
    image.write_bytes(b"\x89PNG")
    entered, dropped, _ = _send_drop(roi_manager_window(roi_manager), roi_manager.roi_table.viewport(), [image])
    assert not entered and not dropped
    assert roi_manager.rois == [] and dialogs == []


def test_move_only_drag_is_refused(roi_manager, dialogs, tmp_path):
    path = _label_csv(tmp_path / "autoflu.csv", LABELS, AUTOFLU)
    entered, dropped, _ = _send_drop(roi_manager_window(roi_manager), roi_manager.roi_table.viewport(), [path],
                                     actions=QtCore.Qt.MoveAction)
    assert not dropped
    assert roi_manager.rois == []


@pytest.mark.parametrize("flag", ["_seed_building", "_analysis_running"])
def test_drops_are_refused_while_busy(roi_manager, dialogs, tmp_path, monkeypatch, flag):
    window = roi_manager_window(roi_manager)
    monkeypatch.setattr(window.analysis_manager, flag, True)
    path = _label_csv(tmp_path / "autoflu.csv", LABELS, AUTOFLU)
    entered, dropped, _ = _send_drop(window, roi_manager.roi_table.viewport(), [path])
    assert not entered and not dropped
    assert roi_manager.rois == []


def test_deferred_import_rechecks_busy(roi_manager, dialogs, tmp_path, monkeypatch):
    path = _label_csv(tmp_path / "autoflu.csv", LABELS, AUTOFLU)
    monkeypatch.setattr(roi_manager_window(roi_manager).analysis_manager, "_seed_building", True)
    roi_manager.import_dropped_files([str(path)])
    assert roi_manager.rois == []


def test_lut_preset_drop_goes_to_the_preset_import(roi_manager, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(roi_manager, "import_lut_preset_file", lambda p: calls.append(p))
    preset = tmp_path / "colors.preset"
    preset.write_text("x", encoding="utf-8")
    _, dropped, _ = _send_drop(roi_manager_window(roi_manager), roi_manager.roi_plotter.viewport(), [preset])
    assert dropped and [Path(p) for p in calls] == [preset]


class _FakeDragEvent:
    def __init__(self, source, mime):
        self._source, self._mime = source, mime

    def source(self):
        return self._source

    def mimeData(self):
        return self._mime


def test_dragging_a_dock_is_left_to_pyqtgraph(roi_manager, tmp_path):
    mime = QtCore.QMimeData()
    mime.setUrls([QtCore.QUrl.fromLocalFile(str(tmp_path / "a.csv"))])
    dock = roi_manager.roi_table_dock
    assert isinstance(dock, FileDropDock)
    assert dock._dropped_files(_FakeDragEvent(roi_manager.roi_plot_dock, mime)) == []
    assert dock._dropped_files(_FakeDragEvent(None, mime)) == [QtCore.QUrl.fromLocalFile(str(tmp_path / "a.csv")).toLocalFile()]


def test_local_files_with_extension_filters_and_keeps_order(qapp, tmp_path):
    mime = QtCore.QMimeData()
    urls = [QtCore.QUrl.fromLocalFile(str(tmp_path / name)) for name in ("b.CSV", "a.tif", "c.asc")]
    mime.setUrls(urls + [QtCore.QUrl("https://example.com/x.csv")])
    found = local_files_with_extension(mime, (".csv", ".asc"))
    assert [Path(p).name for p in found] == ["b.CSV", "c.asc"]
    assert local_files_with_extension(None, (".csv",)) == []
