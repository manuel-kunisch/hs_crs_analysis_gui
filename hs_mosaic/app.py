import json
import logging
import os
import sys
from pathlib import Path

import numpy as np

# On Windows, importing PyQt before torch can make torch's c10.dll fail to
# initialize. Preload the optional torch modules before any Qt imports so the
# PyTorch NNMF/NNLS backends remain available in source and frozen builds.
# torch_devices also imports the optional torch-directml plugin (DirectML
# backend for AMD / any DX12 GPU on Windows) at this early point.
from hs_mosaic.widgets import nnls_pytorch, torch_devices, torch_nmf  # noqa: F401 (import order matters)
import pyqtgraph as pg
from PyQt5 import QtCore, QtGui, Qt  # Import the necessary modules
from PyQt5 import QtWidgets
from PyQt5.QtGui import QColor, QIcon
from pyqtgraph.dockarea.Dock import Dock
from pyqtgraph.dockarea.DockArea import DockArea

from hs_mosaic.composite_image import CompositeImageViewWidget
from hs_mosaic.widgets import analysis_manager, data_widgets
from hs_mosaic.widgets.color_manager import ComponentColorManager
from hs_mosaic.widgets.data_widgets import DataWidget
from hs_mosaic.widgets.preset_files import (
    accept_drop_as_copy,
    dropped_file_kind,
    first_supported_local_file,
    preset_kind,
    read_preset_json,
)
from hs_mosaic.widgets.scalebar import ScaleBar
from hs_mosaic.widgets.spectral_axis import normalize_spectral_unit, spectral_axis_label

logger = logging.getLogger('Main')
logger.setLevel(logging.INFO)


def resource_path(relative_path: str) -> str:
    """Resolve packaged assets in editable, wheel, and PyInstaller installs.

    Lookup order:
      1. PyInstaller's ``_MEIPASS`` (frozen builds).
      2. ``importlib.resources`` against the ``hs_mosaic`` package — works
         for both editable (``pip install -e .``) and wheel installs.
      3. Filesystem fallback rooted at the current working directory, for
         development scripts that run files directly.

    Accepts both old-style ``contents/HS-MOSAIC-logo.ico`` paths and the
    new ``assets/HS-MOSAIC-logo.ico`` form: a leading ``contents/`` is
    rewritten to ``assets/`` so legacy callers keep working.
    """
    rel = relative_path.replace("\\", "/")
    if rel.startswith("contents/"):
        rel = "assets/" + rel[len("contents/"):]

    # 1) PyInstaller bundle (only set when frozen).
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidate = os.path.join(meipass, rel)
        if os.path.exists(candidate):
            return candidate

    # 2) Package data (editable + wheel installs).
    try:
        from importlib.resources import files
        # rel may contain subdirectories ("assets/HS-MOSAIC-logo.ico").
        resource = files("hs_mosaic").joinpath(rel)
        if resource.is_file():
            # files() may return a MultiplexedPath inside a zip; cast to str
            # so callers that only want a filesystem path still work.
            return str(resource)
    except (ModuleNotFoundError, FileNotFoundError):
        pass

    # 3) CWD fallback for ad-hoc scripts.
    return os.path.join(os.path.abspath("."), rel)


def _run_backend_self_test(output_path: str | None = None) -> int:
    """Hidden maintainer check for packaged PyTorch backend availability."""
    import traceback

    result = {
        "torch_available": False,
        "cuda_available": False,
        "mps_available": False,
        "xpu_available": False,
        "directml_available": False,
        "gpu_available": False,
        "detected_accelerators": [],
        "default_device": None,
        "device_names": {},
        "device_override": None,
        "directml_import_error": None,
        "torch_version": None,
        "torch_cuda_version": None,
        "cuda_device_count": 0,
        "cuda_devices": [],
        "torch_import_error": None,
        "nnls_torch_import_error": None,
        "nmf_backend": None,
        "nnls_backend": None,
        "ok": False,
        "error": None,
    }
    try:
        from hs_mosaic.widgets import nnls_pytorch, torch_nmf
        from hs_mosaic.widgets.multivariate_analyzer import MultivariateAnalyzer

        result["torch_available"] = bool(torch_nmf.torch_available())
        result["torch_import_error"] = (
            None if torch_nmf.import_error() is None else repr(torch_nmf.import_error())
        )
        result["nnls_torch_import_error"] = (
            None if nnls_pytorch.import_error() is None else repr(nnls_pytorch.import_error())
        )
        if torch_nmf.torch_available():
            torch = torch_nmf.torch
            result["torch_version"] = getattr(torch, "__version__", None)
            result["torch_cuda_version"] = getattr(torch.version, "cuda", None)
            result["cuda_available"] = bool(torch.cuda.is_available())
            result["mps_available"] = bool(torch_nmf.mps_available())
            result["xpu_available"] = bool(torch_nmf.xpu_available())
            result["directml_available"] = bool(torch_devices.directml_available())
            result["gpu_available"] = bool(torch_nmf.gpu_available())
            summary = torch_devices.accelerator_summary()
            result["detected_accelerators"] = summary["detected_accelerators"]
            result["default_device"] = summary["default_device"]
            result["device_names"] = summary["device_names"]
            result["device_override"] = summary["device_override"]
            result["directml_import_error"] = summary["directml_import_error"]
            result["cuda_device_count"] = int(torch.cuda.device_count())
            result["cuda_devices"] = [
                torch.cuda.get_device_name(i) for i in range(torch.cuda.device_count())
            ]

        data = np.array(
            [
                [[2.0, 0.2], [1.8, 0.1]],
                [[0.1, 1.9], [0.2, 2.1]],
                [[1.0, 1.0], [0.9, 1.1]],
            ],
            dtype=np.float32,
        )
        analyzer = MultivariateAnalyzer(data, 2, np.arange(data.shape[0]), method="NNMF")
        analyzer.set_nnmf_solver("mu")
        analyzer.set_nnmf_backend_preference("gpu")
        analyzer.seed_H = np.array([[2.0, 0.1, 1.0], [0.1, 2.0, 1.0]], dtype=np.float32)
        analyzer.seed_H_background_flag = np.zeros(2, dtype=bool)
        analyzer.seed_W = np.full((analyzer.data_2d.shape[0], 2), 0.5, dtype=np.float32)
        analyzer._W_prepared = True
        analyzer.NNMF(skip_seed_fining=True)
        result["nmf_backend"] = analyzer.last_nnmf_info.get("backend") if analyzer.last_nnmf_info else None

        nnls_info = analyzer.solve_fixed_H_nnls(
            H_matrix=analyzer.seed_H,
            use_processed_data=False,
            source_key="backend-self-test",
        )
        result["nnls_backend"] = nnls_info.get("backend")

        # Self-test passes if torch is available AND both NMF and NNLS used
        # a torch backend (any device: cuda/mps/xpu/dml/cpu) or — for NNLS —
        # the closed-form path used when k=1 components.
        valid_nnls = {"torch-cuda", "torch-mps", "torch-xpu", "torch-dml", "torch-cpu", "closed-form"}
        result["ok"] = bool(
            result["torch_available"]
            and result["nmf_backend"]
            and str(result["nmf_backend"]).startswith("torch-")
            and result["nnls_backend"] in valid_nnls
        )
    except Exception as exc:
        result["error"] = {
            "message": str(exc),
            "traceback": traceback.format_exc(),
        }

    encoded = json.dumps(result, indent=2)
    if output_path:
        with open(output_path, "w", encoding="utf-8") as fh:
            fh.write(encoded)
    else:
        print(encoded)
    return 0 if result["ok"] else 1


#image_file = imread(
#    '/Users/mkunisch/Nextcloud/Manuel_BA/HS_CARS_Lung_cells_day_2_Vukosaljevic_et_al/2017_03_23_Lungcells_Day2_60mWBoth_2xZoom_16ms_Pos2_HS_CARS_ch-1_C.tif')


# example_image2 = np.moveaxis(tifffile.imread('/Users/mkunisch/Nextcloud/Manuel_BA/HS_CARS_Lung_cells_day_2_Vukosaljevic_et_al/Results/2023_05_23_15614_reshaped_NMF_2017_03_23_Lungcells_Day2_60mWBoth_2xZoom_16ms_Pos2_HS_CARS_ch-1_C.tif'),
#                            0, -1)

class MainApplication(QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        self.main_v_layout = Qt.QVBoxLayout(self)
        self.setLayout(self.main_v_layout)
        self.setWindowTitle("HS Data Viewer")
        self.update_thread = Qt.QThread()
        # setting  the geometry of composite_image
        # setGeometry(left, top, width, height)
        self.setGeometry(0, 0, 1600, 900)

        # color manager for all components
        self.color_manager = ComponentColorManager()
        self.color_manager.sigColorChanged.connect(self.updated_widget_component_colors)

        # widget to visualize the data loaded in the data_handler widget
        self.data_widget = DataWidget(color_manager=self.color_manager)  # raw data handling
        self.analysis_manager = analysis_manager.AnalysisManager(roi_manager=self.data_widget.roi_manager)  # multivariate analysis manager
        self.data_widget.roi_manager.processed_data_signal.connect(self.analysis_manager.update_modified_data)
        self.data_widget.roi_manager.preset_load_signal.connect(self.preset_loaded)
        self.analysis_manager.worker.finished.connect(self._show_results_after_analysis)

        # Create a CompositeImageViewWidget widget to showcase the results
        self.result_viewer_widget = CompositeImageViewWidget(color_manager=self.color_manager)  # Create CompositeImageViewWidget widget
        # pass the label names to the result viewer
        self.data_widget.roi_manager.label_change_signal.connect(self.result_viewer_widget.update_label)
        self.result_viewer_widget.import_result_component_signal.connect(self.import_displayed_result_component)
        # Mirror the result viewer's composite into the raw image viewer when
        # the user picks the "Composite (from analysis)" projection mode.
        self.result_viewer_widget.compositeImageChanged.connect(
            self.data_widget.update_composite_mirror
        )
        # on macos the widget has to be moved to the main thread to be able to open file dialogs etc.
        self.result_viewer_widget.moveToThread(self.thread())

        # add a data handler to manage all the data loading and saving
        # idea is: analysis manager provides layout of settings etc.
        self.data_handler = data_widgets.DataHandler(self.update_data,
                                                     analysis_widget=self.analysis_manager.analysis_widget,
                                                     default_binning=int(self.data_widget.binning_combo_box.currentText()))
        # connect changes of the binning combo box to the data handler to update the binning factor
        self.data_widget.request_binning_signal.connect(lambda x: self.update_binning(int(x)))
        # Add a receiver for the signal when wavenumbers change
        self.data_handler.wavenumber_widget.wavenumbers_changed.connect(self.update_wavenum_changed)
        self.data_handler.loader_widget.physical_units_manager.widget.fov_change_signal.connect(self.update_fov)
        self.data_handler.loader_widget.physical_units_manager.widget.scale_bar_length_spinbox.valueChanged.connect(self.update_scale_bars)
        self.data_handler.wavenumber_widget.custom_unit_combo.currentTextChanged.connect(self.change_spectral_units)

        # add scale bars
        px_size = self.data_handler.loader_widget.physical_units_manager.pixel_size
        self.scale_bar_raw = ScaleBar(self.data_widget.raman_raw_image_view.view.getViewBox(), px_size)
        self.scale_bar_channels = ScaleBar(self.result_viewer_widget.channel_view.view.getViewBox(), px_size)
        self.scale_bar_composite = ScaleBar(self.result_viewer_widget.composite_view.view, px_size)
        self.result_viewer_widget.set_export_scalebar_config(
            pixel_size_um=float(px_size) if px_size is not None else None,
            length=float(self.data_handler.loader_widget.physical_units_manager.widget.scale_bar_length_spinbox.value()),
            unit=self.data_handler.loader_widget.physical_units_manager.unit,
            visible=self.data_handler.loader_widget.physical_units_manager.widget.show_scalebar_checkbox.isChecked(),
        )
        self.data_handler.loader_widget.physical_units_manager.widget.show_scalebar_checkbox.clicked.connect(self.show_scale_bars)
        self.show_scale_bars(self.data_handler.loader_widget.physical_units_manager.widget.show_scalebar_checkbox.isChecked())

        try:
            self.data_handler.wavenumber_widget.set_nframes(
                self.data_widget.raman_raw_image_view.getProcessedImage().shape[0])
        except AttributeError as e:
            # No imaging data exists yet
            self.data_handler.wavenumber_widget.set_nframes(1)


        # bind functionality to the load and save preset buttons
        self.data_handler.loader_widget.save_preset_button.clicked.connect(lambda boo: self.save_state())
        self.data_handler.loader_widget.load_preset_button.clicked.connect(lambda boo: self.load_state())
        # Drag and drop: a preset dropped on the loader's drop zone, or a
        # TIFF / preset dropped anywhere else in the window (see dropEvent).
        self.data_handler.loader_widget.presetRequested.connect(self.load_state_from_path)
        self.data_handler.loader_widget.file_drop_blocked = self._file_load_blocked
        # spectrum / .preset files dropped on the ROI manager's docks
        self.data_widget.roi_manager.file_drop_blocked = self._file_load_blocked
        self.setAcceptDrops(True)

        # %% Initialization of objects done, now create the GUI

        # %% Data
        # Create a DockArea to contain the widgets

        # Get the DockArea from the data widget with the main widgets
        main_dock_area = self.data_widget.dock_area
        loader_dock = self.data_handler.get_dock_widget()
        main_dock_area.addDock(loader_dock, 'right',
                               self.data_widget.image_view_dock)
        self.data_widget.image_view_dock.setStretch(900, 1100)
        loader_dock.setStretch(1300, 1100)
        dock_state_save_widget, save_dock_state = self.get_dock_state_widget()
        # main_dock_area.addDock(dock_state_save_widget, 'right', self.data_widget.roi_manager.roi_table_dock)

        # Making the main composite_image divided into severeal tabs
        self.tab_widget = QtWidgets.QTabWidget()
        self.setCentralWidget(self.tab_widget)

        self.dock_area_widget = QtWidgets.QWidget()  # Placeholder widget to contain the DockArea
        self.main_v_layout = QtWidgets.QVBoxLayout(self.dock_area_widget)  # Layout for the placeholder widget
        self.parent_dock_area = DockArea()
        self.main_v_layout.addWidget(self.parent_dock_area)

        # Create a fixed composite_image for the DockArea
        dock_window = QtWidgets.QWidget()
        dock_layout = QtWidgets.QVBoxLayout(dock_window)
        dock_layout.addWidget(self.parent_dock_area)

        data_layout_widget = QtWidgets.QWidget()
        data_layout_widget.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Expanding)
        data_layout = QtWidgets.QVBoxLayout(data_layout_widget)

        # add the dock with all thew widgets to the data section
        data_layout.addWidget(main_dock_area)
        # Add the fixed dock composite_image to the result section tab
        self.tab_widget.addTab(data_layout_widget, "Data")
        self.tab_widget.addTab(dock_window, "Results")

        self._init_menu_and_statusbar()

        # TODO: remove placeholder in future verions
        # global example_image2
        # self.result_viewer_widget.update_image(example_image2)

        # Final arguments before start
        self.analysis_manager.analysis_data_changed.connect(self.update_results)
        # %% Results
        # Create and configure the DockArea for the CompositeImageViewWidget in the result section

        d1 = Dock("Multivariate Analysis Images", size=(1, 1))
        self.result_dock = d1
        # Put orientation of dock handle
        self.parent_dock_area.addDock(d1, 'top')
        d1.addWidget(self.result_viewer_widget)  # Add the CompositeImageViewWidget widget to the dock
        save_dock_state()





    def _init_menu_and_statusbar(self):
        """Menu bar with the main entry points and a status-bar hover readout."""
        from hs_mosaic.widgets import theme

        file_menu = self.menuBar().addMenu("&File")
        open_action = file_menu.addAction(theme.icon("mdi.folder-open-outline"), "&Open TIFF…")
        open_action.setShortcut(QtGui.QKeySequence.Open)
        open_action.triggered.connect(self.data_handler.loader_widget.load_image_from_file_dialog)
        file_menu.addSeparator()
        load_preset_action = file_menu.addAction(theme.icon("mdi.tray-arrow-up"), "&Load preset…")
        load_preset_action.triggered.connect(self.load_state)
        save_preset_action = file_menu.addAction(theme.icon("mdi.tray-arrow-down"), "&Save preset…")
        save_preset_action.setShortcut(QtGui.QKeySequence.Save)
        save_preset_action.triggered.connect(self.save_state)
        file_menu.addSeparator()
        quit_action = file_menu.addAction("&Quit")
        quit_action.setShortcut("Ctrl+Q")
        quit_action.triggered.connect(self.close)

        view_menu = self.menuBar().addMenu("&View")
        data_tab_action = view_menu.addAction("&Data")
        data_tab_action.setShortcut("Ctrl+1")
        data_tab_action.triggered.connect(lambda: self.tab_widget.setCurrentIndex(0))
        results_tab_action = view_menu.addAction("&Results")
        results_tab_action.setShortcut("Ctrl+2")
        results_tab_action.triggered.connect(lambda: self.tab_widget.setCurrentIndex(1))
        view_menu.addSeparator()
        # Light/dark is applied before any widget exists (see theme.apply_theme),
        # so the toggle persists the choice and takes effect on the next start.
        light_action = view_menu.addAction("&Light mode")
        light_action.setCheckable(True)
        light_action.setChecked(theme.CURRENT_MODE == "light")

        def _toggle_light_mode(checked: bool):
            QtCore.QSettings("HS-MOSAIC", "HS-MOSAIC").setValue(
                "ui/theme", "light" if checked else "dark")
            QtWidgets.QMessageBox.information(
                self, "Theme",
                "The theme is applied when HS-MOSAIC starts.\n"
                "Restart the application to switch to "
                f"{'light' if checked else 'dark'} mode.",
            )

        light_action.toggled.connect(_toggle_light_mode)

        help_menu = self.menuBar().addMenu("&Help")
        docs_action = help_menu.addAction(theme.icon("mdi.book-open-variant"), "&Documentation")
        docs_action.triggered.connect(lambda: QtGui.QDesktopServices.openUrl(
            QtCore.QUrl("https://manuel-kunisch.github.io/hs_crs_analysis_gui/")))
        controls_action = help_menu.addAction("&Mouse and keyboard controls")
        controls_action.triggered.connect(self._show_controls_help)

        # Hover readout: pixel position, value and spectral coordinate of the
        # cursor in the raw-data viewer (fed by DataWidget.hover_info_signal).
        self.readout_label = QtWidgets.QLabel("")
        self.readout_label.setObjectName("ReadoutLabel")
        self.statusBar().addWidget(self.readout_label, 1)
        self.data_widget.hover_info_signal.connect(self.readout_label.setText)
        self.result_viewer_widget.hover_info_signal.connect(self.readout_label.setText)

    @staticmethod
    def _controls_help_html() -> str:
        """
        Rich-text body of the Controls dialog.
        """
        from hs_mosaic.widgets import theme

        key_style = (
            f"color:{theme.INK}; white-space:nowrap; "
            "padding:2px 18px 2px 12px; vertical-align:top;"
        )
        desc_style = f"color:{theme.INK_2}; padding:2px 0;"

        def section(title: str, rows: list[tuple[str, str]]) -> str:
            body = "".join(
                f"<tr><td style='{key_style}'><b>{key}</b></td>"
                f"<td style='{desc_style}'>{desc}</td></tr>"
                for key, desc in rows
            )
            return (
                f"<p style='margin:10px 0 2px 0;'><b>{title}</b></p>"
                f"<table cellspacing='0'>{body}</table>"
            )

        return (
            section("Image view", [
                ("wheel / drag", "zoom and pan; right-click &gt; <i>View All</i> refits"),
                ("hover", "live spectrum in the Seed spectra plot + pixel readout in the status bar"),
                ("click a ROI", "select it (also selects its table row); Esc deselects"),
                ("Space", "play / pause the band sweep"),
                ("A&nbsp;/&nbsp;S", "auto-level / auto-range the image"),
            ])
            + section("Display modes (toolbar)", [
                ("Single band", "browse bands with the timeline slider"),
                ("Band average", "drag the shaded region on the timeline to average bands"),
                ("RGB composite", "drag the R/G/B regions to build a false-color image"),
            ])
            + section("ROI table", [
                ("right-click a row", "all per-ROI actions (export, background, shape…)"),
                ("Del", "remove the selected ROI"),
                ("selected row", "edit fine-tuning in the panel below the table"),
            ])
        )

    def _show_controls_help(self):
        box = QtWidgets.QMessageBox(self)
        box.setWindowTitle("Controls")
        box.setIcon(QtWidgets.QMessageBox.Information)
        box.setTextFormat(QtCore.Qt.RichText)
        box.setText(self._controls_help_html())
        box.exec_()

    def _show_results_after_analysis(self):
        if self.analysis_manager.last_analysis_was_cancelled():
            logger.info("Analysis was cancelled; keeping the current tab and previous results.")
            return
        result_dock = getattr(self, "result_dock", None)
        if result_dock is not None:
            dock_area = getattr(result_dock, "area", None)
            if dock_area is not None and getattr(dock_area, "temporary", False):
                floating_window = getattr(dock_area, "win", None)
                if floating_window is not None:
                    floating_window.showNormal()
                    floating_window.raise_()
                    floating_window.activateWindow()
                    return
        self.tab_widget.setCurrentIndex(1)

    def get_dock_state_widget(self) -> (Dock, callable):
        d1 = Dock("Dock Manager", size=(25, 25))

        w1 = pg.LayoutWidget()
        # label = QtWidgets.QLabel(""" -- DockArea Example --
        #         This composite_image has 6 Dock widgets in it. Each dock can be dragged
        #         by its title bar to occupy a different space within the composite_image
        #         but note that one dock has its title bar hidden). Additionally,
        #         the borders between docks may be dragged to resize. Docks that are dragged on top
        #         of one another are stacked in a tabbed layout. Double-click a dock title
        #         bar to place it in its own composite_image.
        #         """)
        saveBtn = QtWidgets.QPushButton('Save dock state')
        restoreBtn = QtWidgets.QPushButton('Restore dock state')
        restoreBtn.setEnabled(False)
        # w1.addWidget(label, row=0, col=0)
        w1.addWidget(saveBtn, row=1, col=0)
        w1.addWidget(restoreBtn, row=2, col=0)
        d1.addWidget(w1)

        state = None

        def save():
            nonlocal state
            state = self.parent_dock_area.saveState()
            restoreBtn.setEnabled(True)

        def load():
            nonlocal state
            self.parent_dock_area.restoreState(state)

        saveBtn.clicked.connect(save)
        restoreBtn.clicked.connect(load)

        return d1, saveBtn.click

    def update_wavenum_changed(self, wavenumbers):
        logger.info('wavenumbers changeds')
        logger.debug(wavenumbers)
        # A custom axis of channel labels or plain channel indices is discrete:
        # imported spectra are matched to its channels instead of interpolated
        # (a custom axis of numbers only is interpolated like a calculated one).
        # Set it before the updates below, which put imported spectra on the new axis.
        self.data_widget.roi_manager.spectral_axis_is_discrete = \
            self.data_handler.wavenumber_widget.has_discrete_channels()
        self.data_widget.update_wavenumbers(wavenumbers)
        self.analysis_manager.update_wavenumbers(wavenumbers)
        self.result_viewer_widget.update_wavenumbers(wavenumbers)
        axis_labels = self.data_handler.wavenumber_widget.custom_axis_labels
        self.data_widget.set_spectral_axis_labels(axis_labels)
        self.analysis_manager.set_axis_labels(axis_labels)
        self.result_viewer_widget.set_axis_labels(axis_labels)
        self.change_spectral_units(self.data_handler.wavenumber_widget.custom_unit_combo.currentText())
        # Inform Analyzer

    def update_data(self, img_array=None, preserve_channel: bool = False):
        logging.warning('Updating data')
        if img_array is None:
            img_array = self.get_current_image()
        self.analysis_manager.set_analysis_series(
            self.data_handler.get_analysis_image(),
            slice_axis_label=self.data_handler.get_slice_axis_label(),
            current_slice_index=self.data_handler.get_current_slice_index(),
        )
        self.analysis_manager.update_image_data(img_array, self.data_handler.wavenumber_widget.wavenumbers)
        # existing results no longer belong to the new data: stop the composite
        # hover from reading the old cube (and release the reference to it).
        # Browsing slices of a 4D series arrives with preserve_channel=True and
        # keeps the displayed series result valid, so the hover survives it.
        if not preserve_channel:
            self.result_viewer_widget.set_hover_source(None)
        self.data_widget.update_img(img_array, preserve_channel=preserve_channel)
        # make the roi manager highlight all rois again if spectral info exists
        self.data_widget.roi_manager.roi_plotter.remove_all_highlights()
        self.analysis_manager.highlight_all_resonances()
        logger.info("Data update finished")
        logger.info("-" * 50)
        # add in future here callbacks to all classes that have to be informed about the refresh!

    def update_fov(self, fov: tuple, unit: str):
        # update the scale bar lengths
        px_size_um = self.data_handler.loader_widget.physical_units_manager.pixel_size
        if self.data_handler.loader_widget.physical_units_manager.unit == 'nm':
            px_size_um /= 1000
        elif self.data_handler.loader_widget.physical_units_manager.unit == 'mm':
            px_size_um *= 1000
        self.scale_bar_raw.update_pixel_size(px_size_um)
        self.scale_bar_channels.update_pixel_size(px_size_um)
        self.scale_bar_composite.update_pixel_size(px_size_um)
        # adjust the pixel size in the image saver such that physical units are saved correctly in Fiji
        self.result_viewer_widget.fiji_saver.pixel_size_um = px_size_um
        self.result_viewer_widget.set_export_scalebar_config(pixel_size_um=px_size_um, unit=unit)

    def update_scale_bars(self, len: float):
        self.scale_bar_raw.update_scale_bar_len(len)
        self.scale_bar_channels.update_scale_bar_len(len)
        self.scale_bar_composite.update_scale_bar_len(len)
        self.result_viewer_widget.set_export_scalebar_config(length=float(len))

    def change_spectral_units(self, unit: str):
        unit = normalize_spectral_unit(unit)

        # 1) composite/result viewer
        self.result_viewer_widget.set_spectral_units(unit)

        # 2) ROI manager + ROI spectrum plot
        self.data_widget.set_spectral_units(unit)

        # 3) analysis resonance table + seed window label
        self.analysis_manager.set_spectral_units(unit)

        # 4) optional extra ROI plot in data_widgets.py, when it exists
        if getattr(self.data_widget, "roi_avg_plot_wid", None) is not None:
            axis_labels = getattr(self.data_handler.wavenumber_widget, "custom_axis_labels", None)
            self.data_widget.roi_avg_plot_wid.setLabel(
                'bottom',
                'Channel' if axis_labels is not None else spectral_axis_label(unit),
            )


    def updated_widget_component_colors(self, lut_index: int, color: QColor):
        # update the color scheme of all components in the data widget
        logger.info(f'Updating component colors: {lut_index = }, {color.getRgb() = }')
        self.data_widget.roi_manager.reload_colors()
        self.analysis_manager.reload_colors()
        self.result_viewer_widget.reload_color(lut_index)

    def update_binning(self, binning_factor: int):
        old_binning = self.data_handler.get_current_binning()
        if old_binning == binning_factor:
            return
        pum = self.data_handler.loader_widget.physical_units_manager
        current_pixel_size = pum.pixel_size
        self.data_handler.set_binning(binning_factor)
        self.data_widget.sync_binning_ui(binning_factor)
        scale = old_binning / binning_factor
        self.data_widget.roi_manager.move_and_scale_all_rois(scale)
        if current_pixel_size is not None:
            # Keep the physical field of view constant across binning changes by
            # updating the effective pixel size shown in the units manager.
            effective_pixel_size = float(current_pixel_size) * (binning_factor / old_binning)
            pum.set_pixel_size_and_unit(effective_pixel_size, pum.unit)


    def show_scale_bars(self, show: bool):
        self.scale_bar_raw.setVisible(show)
        self.scale_bar_channels.setVisible(show)
        self.scale_bar_composite.setVisible(show)
        self.result_viewer_widget.set_export_scalebar_config(visible=show)


    def get_current_image(self):
        return self.data_handler.get_image()

    def update_results(self):
        # TODO move to update thread, only required for very larged HS images
        spectral_cmps, analyzed_img = self.analysis_manager.get_analysis_data()
        logger.info(f'Results data {analyzed_img.shape = }')
        is_nnmf = self.analysis_manager.nnmf_radio.isChecked()
        self.result_viewer_widget.set_result_mode("NNMF" if is_nnmf else "PCA")
        self.result_viewer_widget.set_scale_w_to_uint16(self.analysis_manager.scale_w_to_16bit_enabled())
        result_spectral_axis = 1 if analyzed_img.ndim == 4 else 0
        # user seeds for a seeded run, the seed-free start (Random/NNDSVD...) otherwise
        seed_spectra, seed_label = self.analysis_manager.get_analysis_seed_spectra()
        self.result_viewer_widget.update_image(analyzed_img,
                                               spectral_cmps=spectral_cmps,
                                               spectral_cmps_seed=seed_spectra if is_nnmf else None,
                                               seed_label=seed_label,
                                               custom_model=self.analysis_manager.mv_analyzer.custom_nnmf_init if is_nnmf else False,
                                               fit_info=self.analysis_manager.get_analysis_fit_info(),
                                               spectral_axis=result_spectral_axis,
                                               outer_axis_label=self.analysis_manager.get_analysis_series_label())
        # hovering the composite compares this cube's pixel spectra with H
        self.result_viewer_widget.set_hover_source(self.analysis_manager.get_analysis_source_stack())

    def import_displayed_result_component(self, target: str, component_index: int, slice_index: int):
        self.analysis_manager.import_current_result_component(target, component_index, slice_index)

    def preset_loaded(self, n_components: int, v_min_vmax_states: list, color_states: list):
        self.analysis_manager.num_components_spinbox.setValue(n_components)
        self.analysis_manager.num_components_spinbox.valueChanged.emit(n_components)
        # new more sophisticated method guaranteeing full restoration of the histograms
        if isinstance(v_min_vmax_states, dict):
            for key, state in sorted(v_min_vmax_states.items(), key=lambda item: int(item[0])):
                self.result_viewer_widget.restore_histogram_state_from_preset(int(key), state)
            logger.info('Loaded %s saved histogram color states from preset.', len(v_min_vmax_states))
            return

        if v_min_vmax_states and isinstance(v_min_vmax_states[0], dict):
            for index, state in enumerate(v_min_vmax_states):
                self.result_viewer_widget.restore_histogram_state_from_preset(index, state)
            logger.info('Loaded %s saved histogram color states from preset.', len(v_min_vmax_states))
            return

        # legacy .preset fallback
        for index, state in enumerate(v_min_vmax_states):
            self.result_viewer_widget.make_color_state(index, state, color_states[index])
        logger.info('Loaded %s saved histogram color states from preset.', len(v_min_vmax_states))

    def _try_load_preset_image(self, preset: dict, preset_file_path: str) -> bool:
        img_path = preset.get("image_path", None)
        if not img_path or not isinstance(img_path, str):
            logger.info("Preset does not contain a valid image path. Continuing without TIFF.")
            return False

        preset_dir = os.path.dirname(preset_file_path)
        fallback_path = os.path.join(preset_dir, os.path.basename(img_path))
        candidates = []
        for candidate in (img_path, fallback_path):
            if candidate and candidate not in candidates:
                candidates.append(candidate)

        for candidate in candidates:
            if not os.path.isfile(candidate):
                logger.info("Preset image candidate not found: %s", candidate)
                continue
            try:
                self.data_handler._suspend_custom_axis_warning = True
                self.data_handler.loader_widget.load_tiff(candidate)
                logger.info("Loaded preset image from %s", candidate)
                return True
            except Exception as exc:
                logger.warning("Failed to load preset image from %s: %s", candidate, exc)
            finally:
                self.data_handler._suspend_custom_axis_warning = False

        logger.warning("Could not resolve preset TIFF. Continuing with ROI/settings import only.")
        return False

    def save_state(self):
        preset = {
            "image_path": self.data_handler.loader_widget.current_path,
            # "image": self.data_handler.loader_widget.image.tolist() if self.data_handler.loader_widget.image is not None else None,
            "binning_factor": self.data_handler.get_current_binning(),
            "current_slice_index": self.data_handler.get_current_slice_index(),
            "fov": self.data_handler.loader_widget.physical_units_manager.get_fov(),
            "unit": self.data_handler.loader_widget.physical_units_manager.unit,
            # wavennumber widget
            "wavenumber_widget": self.data_handler.wavenumber_widget.export_state(),
            "wavenumbers": self.data_handler.wavenumber_widget.wavenumbers.tolist() if self.data_handler.wavenumber_widget.wavenumbers is not None else None,

            # components and resonance settings
            "num_components": self.analysis_manager.num_components_spinbox.value(),
            "analysis_method": self.analysis_manager.mv_analyzer.analysis_method,
            "custom_model": self.analysis_manager.mv_analyzer.custom_nnmf_init,
            # v0.9.11+: start used when custom_model is False (random / nndsvd / nndsvda / nndsvdar).
            "nnmf_seed_free_init": self.analysis_manager.mv_analyzer.seed_free_init,
            # v0.9.11+: how unseeded components are filled when custom_model is True (residual / residual_svd).
            "nnmf_unseeded_fill": self.analysis_manager.mv_analyzer.unseeded_fill,
            "nnmf_solver": self.analysis_manager.mv_analyzer.nnmf_solver,
            "nnmf_backend": self.analysis_manager.mv_analyzer.nnmf_backend_preference,
            "nnmf_max_iter": int(self.analysis_manager.mv_analyzer.nnmf_max_iter),
            "nnls_max_iter": int(self.analysis_manager.mv_analyzer.nnls_max_iter),
            "seed_init_settings": self.analysis_manager.export_seed_init_state(),
            "w_seed_settings": [self.analysis_manager.mv_analyzer.full_W_seed, self.analysis_manager.mv_analyzer.avg_W_seed,
                                self.analysis_manager.mv_analyzer.H_weighted_W_seed],

            # export resonance table state
            "spectral_preset": self.analysis_manager.export_resonance_table_state(),

            # export roi manager state
            "roi_manager": self.data_widget.roi_manager.export_state(),
            "stitch_manager": self.data_handler.loader_widget.stitch_manager.export_state(),
            
            "histogram_states": self.result_viewer_widget.export_histogram_states_for_preset(
                self.result_viewer_widget.histogram_states
            ),
            "labels": self.result_viewer_widget.custom_labels,

            # Active component-colour palette name, e.g. "okabe_ito" (default
            # since v0.9.3, color-blind safe) or "classic_rgb" (legacy).
            # Legacy presets without this key are restored as "classic_rgb"
            # so they keep their pre-v0.9.3 visual identity. See
            # hs_mosaic.widgets.color_manager for the palette definitions.
            "palette_name": self.color_manager.palette_name,

            # Performance-column tunables (v0.9.4+). All three default to
            # values that match pre-v0.9.4 numerical behaviour byte-for-byte,
            # so legacy presets that lack these keys produce the exact same
            # analysis result they did under v0.9.2 / v0.9.3.
            "performance_settings": {
                "w_seed_downsample_factor": int(self.analysis_manager.mv_analyzer.w_seed_downsample_factor),
                "torch_nmf_patience":        int(self.analysis_manager.mv_analyzer.torch_nmf_patience),
                "torch_nmf_use_compile":     bool(self.analysis_manager.mv_analyzer.torch_nmf_use_compile),
                # v0.9.4+: convergence tolerances for the PyTorch backends.
                # Legacy presets without these keys load as 1e-4 each (the
                # behaviour-preserving default that earlier releases used).
                "torch_nmf_tol":             float(self.analysis_manager.mv_analyzer.torch_nmf_tol),
                "torch_nnls_tol":            float(self.analysis_manager.mv_analyzer.torch_nnls_tol),
            },
        }

        # open a file dialog to save the preset
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Save Preset", "", "JSON Files (*.json)")
        if not path:
            return  # user cancelled
        with open(path, 'w') as f:
            json.dump(preset, f, indent=4)
        logger.info(f"Saved preset to {path}")

    _BUSY_MESSAGE = "Wait until seed building or the analysis has finished before loading a preset."

    def _file_load_blocked(self) -> bool:
        """True while seeds are built or an analysis runs.

        Seed building pumps the event loop (user input excluded, but OLE
        drops and timers still run), so a file loaded then would replace the
        data under the running seed loop.
        """
        am = self.analysis_manager
        thread = getattr(am, "thread_analysis", None)
        return bool(
            getattr(am, "_seed_building", False)
            or getattr(am, "_analysis_running", False)
            or (thread is not None and thread.isRunning())
        )

    def load_state(self):
        if self._file_load_blocked():
            QtWidgets.QMessageBox.information(self, "Load Preset", self._BUSY_MESSAGE)
            return
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Load Preset", "", "JSON Files (*.json)")
        if not path:
            return
        self.load_state_from_path(path)

    def load_state_from_path(self, path: str) -> bool:
        """Load a preset file the way File > Load preset does, without the dialog.

        Used by the Load preset dialog and by drag and drop. A stitching
        preset is handed to the stitch manager; any other JSON is rejected
        before it changes the session. Returns True if a preset was applied.
        """
        name = os.path.basename(path)
        if self._file_load_blocked():
            logger.warning("Preset %s not loaded: seed building or analysis in progress.", path)
            self.readout_label.setText(self._BUSY_MESSAGE)
            return False
        try:
            preset = read_preset_json(path)
        except (OSError, ValueError) as exc:
            logger.warning("Could not read preset %s: %s", path, exc)
            QtWidgets.QMessageBox.warning(
                self, "Load Preset", f"Could not read the preset file\n{path}\n\n{exc}")
            return False

        kind = preset_kind(preset)
        if kind == "stitch":
            stitch_manager = self.data_handler.loader_widget.stitch_manager
            if not stitch_manager.apply_preset(preset, path):
                QtWidgets.QMessageBox.warning(
                    self, "Load Preset", f"Could not apply the stitching preset {name}.\n\n"
                                         f"{stitch_manager.status_lbl.text()}")
                return False
            logger.info("Loaded stitching preset from %s", path)
            # The readout label, not statusBar().showMessage: a temporary
            # message would hide the hover readout for its duration.
            self.readout_label.setText(f"Loaded stitching preset {name}")
            return True
        if kind != "session":
            logger.warning("Not an HS-MOSAIC preset, ignored: %s", path)
            QtWidgets.QMessageBox.warning(
                self, "Load Preset",
                f"{name} is not an HS-MOSAIC preset.\n\n"
                "Presets are the .json files written by File > Save preset.")
            return False

        self._apply_session_preset(preset, path)
        logger.info("Loaded preset from %s", path)
        self.readout_label.setText(f"Loaded preset {name}")
        return True

    def _apply_session_preset(self, preset: dict, path: str) -> None:
        # ---- ORDER MATTERS ----
        # 0) Component-colour palette. Apply BEFORE any colour-bearing state
        # (histograms, ROI colours, composite LUTs) so subsequent stages
        # either accept the new palette or override it with their own saved
        # colours, but never start from the wrong default palette.
        #
        # Legacy presets (pre v0.9.3) do not carry a `palette_name` key —
        # those sessions ran on the saturated RGB cycle, so we restore that
        # to keep their visual identity. New presets always serialise their
        # palette name explicitly.
        from hs_mosaic.widgets.color_manager import LEGACY_PRESET_PALETTE, PALETTES
        palette_name = preset.get("palette_name", LEGACY_PRESET_PALETTE)
        if palette_name in PALETTES:
            try:
                self.color_manager.set_palette(palette_name)
            except Exception as exc:
                logger.warning("Failed to apply preset palette %r: %s", palette_name, exc)

        # 0b) Performance tunables (v0.9.4+). Apply BEFORE the analyzer is
        # used so the loaded settings are in effect for any subsequent
        # W-seed estimation or NMF runs in this session. Legacy presets
        # that lack a `performance_settings` block fall back to the
        # behavior-preserving defaults (downsample=1, patience=1,
        # use_compile=False) so v0.9.2 / v0.9.3 presets reproduce their
        # original seed byte-for-byte. NOTE: this fallback downsample=1
        # intentionally differs from the fresh-session default (4) — a
        # loaded legacy preset reproduces what it produced before, while a
        # brand-new session gets the faster downsampled seed.
        perf = preset.get("performance_settings", {})
        mv = self.analysis_manager.mv_analyzer
        # Behavior-preserving defaults used when the loaded preset is from
        # an older release that did not store these keys.
        default_nmf_tol = float(getattr(mv, "torch_nmf_tol", 1e-4))
        default_nnls_tol = float(getattr(mv, "torch_nnls_tol", 1e-4))
        try:
            mv.set_w_seed_downsample_factor(int(perf.get("w_seed_downsample_factor", 1)))
            mv.set_nnmf_patience(int(perf.get("torch_nmf_patience", 1)))
            mv.set_nnmf_use_compile(bool(perf.get("torch_nmf_use_compile", False)))
            # NNMF / NNLS tolerances (v0.9.4+). Legacy presets without these
            # keys restore to the in-code defaults (1e-4 each), which is what
            # earlier releases used unconditionally.
            mv.set_nnmf_tol(float(perf.get("torch_nmf_tol", default_nmf_tol)))
            mv.set_nnls_tol(float(perf.get("torch_nnls_tol", default_nnls_tol)))
        except Exception as exc:
            logger.warning("Failed to apply preset performance settings: %s", exc)
        # Reflect the loaded values in the GUI spinboxes / checkbox so the
        # user can see the active performance settings without re-opening
        # the Analysis panel widgets.
        try:
            self.analysis_manager.w_seed_ds_spinbox.setValue(int(mv.w_seed_downsample_factor))
            self.analysis_manager.nnmf_patience_spinbox.setValue(int(mv.torch_nmf_patience))
            self.analysis_manager.nnmf_use_compile_check.setChecked(bool(mv.torch_nmf_use_compile))
            # Refresh the tolerance dropdowns to match the loaded values.
            # The widgets are editable QComboBoxes (avoid SIP virtual-override
            # crashes that hit the earlier spinbox subclass on Windows);
            # they take text, not a float.
            self.analysis_manager.nnmf_tol_combo.setCurrentText(f"{float(mv.torch_nmf_tol):.0e}")
            self.analysis_manager.nnls_tol_combo.setCurrentText(f"{float(mv.torch_nnls_tol):.0e}")
        except Exception:
            pass  # widgets may not exist if analysis_manager wasn't fully built

        # 1) load image (so n_frames/shape exist)
        image_loaded = self._try_load_preset_image(preset, path)

        # 2) binning (BEFORE ROIs)
        try:
            self.update_binning(int(preset.get("binning_factor", self.data_handler.get_current_binning())))
        except Exception:
            pass

        # 3) physical units
        try:
            pum = self.data_handler.loader_widget.physical_units_manager
            if "unit" in preset:
                pum.unit = preset["unit"]
            if "fov" in preset and hasattr(pum, "set_fov"):
                pum.set_fov(tuple(preset["fov"]))
        except Exception:
            pass

        # 4) wavenumbers (this updates data_widget + analysis_manager + result viewer)
        wav_warning = None
        wav_state = preset.get("wavenumber_widget", None)
        if isinstance(wav_state, dict):
            wav_warning = self.data_handler.wavenumber_widget.import_state(
                wav_state,
                preserve_current_n_frames=bool(image_loaded),
            )
        else:
            # legacy fallback (old preset format)
            if preset.get("lambda_min", None) is not None:
                self.data_handler.wavenumber_widget.min_wavelength_entry.setText(str(preset["lambda_min"]))
            if preset.get("lambda_max", None) is not None:
                self.data_handler.wavenumber_widget.max_wavelength_entry.setText(str(preset["lambda_max"]))
            if preset.get("mode", None) is not None:
                self.data_handler.wavenumber_widget.beam_mode = preset["mode"]

            if preset.get("wavenumbers", None) is not None:
                custom_wavenumbers = np.asarray(preset["wavenumbers"], dtype=np.float32)
                current_frames = int(self.data_handler.wavenumber_widget.n_frames)
                if image_loaded and len(custom_wavenumbers) != current_frames:
                    wav_warning = (
                        f"Preset custom spectral axis has {len(custom_wavenumbers)} points, "
                        f"but the current dataset has {current_frames} frames. "
                        f"Falling back to calculated axis."
                    )
                    self.data_handler.wavenumber_widget.custom_wavenumbers = None
                    self.data_handler.wavenumber_widget.custom_axis_labels = None
                    self.data_handler.wavenumber_widget.source_combo.setCurrentIndex(0)
                    self.data_handler.wavenumber_widget.stack.setCurrentIndex(0)
                else:
                    self.data_handler.wavenumber_widget.custom_wavenumbers = custom_wavenumbers
                    self.data_handler.wavenumber_widget.source_combo.setCurrentIndex(1)  # custom
                    self.data_handler.wavenumber_widget.stack.setCurrentIndex(1)

            self.data_handler.wavenumber_widget.update_wavenums()

        self.change_spectral_units(self.data_handler.wavenumber_widget.custom_unit_combo.currentText())
        if wav_warning:
            QtWidgets.QMessageBox.warning(self, "Preset Wavenumbers Adjusted", wav_warning)
        saved_slice_index = preset.get("current_slice_index", None)
        if image_loaded and saved_slice_index is not None:
            try:
                self.data_handler.set_current_slice_index(int(saved_slice_index))
            except Exception as exc:
                logger.warning("Could not restore preset slice index %s: %s", saved_slice_index, exc)

        # 5) Restore color manager states and in result viewer
        hist = preset.get("histogram_states", None)
        if isinstance(hist, dict):
            # Restore saved LUT colors before ROIs/resonance rows are rebuilt so
            # generated Gaussian model ROIs pick up the preset component colors.
            for k, st in hist.items():
                try:
                    idx = int(k)
                    logger.info("Restoring histogram preset for component %s", idx)
                    self.result_viewer_widget.restore_histogram_state_from_preset(idx, st)
                except Exception as exc:
                    logger.warning("Failed to restore histogram preset for component %s: %s", k, exc)

        # 6) ROIs (after image+binning+wavenumbers exist)
        roi_state = preset.get("roi_manager", None)
        if roi_state and hasattr(self.data_widget.roi_manager, "import_state"):
            try:
                self.data_widget.roi_manager.import_state(roi_state)
            except Exception as exc:
                if image_loaded:
                    logger.warning("Failed to import ROI state from preset: %s", exc)
                else:
                    logger.warning("Preset image is missing; ROI import could not be restored: %s", exc)

        stitch_state = preset.get("stitch_manager", None)
        if stitch_state and hasattr(self.data_handler.loader_widget.stitch_manager, "import_state"):
            try:
                self.data_handler.loader_widget.stitch_manager.import_state(stitch_state)
            except Exception as exc:
                logger.warning("Failed to import stitching state from preset: %s", exc)

        # 7) analysis settings + resonance table
        self.analysis_manager.num_components_spinbox.setValue(int(preset.get("num_components", 3)))
        custom_model = bool(preset.get("custom_model", True))
        if self.analysis_manager.custom_init_check is not None:
            blocker = QtCore.QSignalBlocker(self.analysis_manager.custom_init_check)
            self.analysis_manager.custom_init_check.setChecked(custom_model)
            del blocker
        self.analysis_manager.mv_analyzer.set_custom_nnmf_init(custom_model)
        # Presets from before v0.9.11 have no key; they always ran random seed-free NNMF.
        self.analysis_manager.set_seed_free_init(preset.get("nnmf_seed_free_init", "random"))
        # ... and always filled unseeded components with the residual heuristic.
        self.analysis_manager.set_unseeded_fill(preset.get("nnmf_unseeded_fill", "residual"))
        nnmf_solver = str(preset.get("nnmf_solver", "mu")).lower()
        if nnmf_solver not in {"cd", "mu"}:
            nnmf_solver = "mu"
        if self.analysis_manager.nnmf_solver_dropdown is not None:
            solver_index = self.analysis_manager.nnmf_solver_dropdown.findData(nnmf_solver)
            if solver_index >= 0:
                self.analysis_manager.nnmf_solver_dropdown.setCurrentIndex(solver_index)
            else:
                self.analysis_manager.mv_analyzer.set_nnmf_solver("mu")
        else:
            self.analysis_manager.mv_analyzer.set_nnmf_solver(nnmf_solver)

        nnmf_backend = str(preset.get("nnmf_backend", "gpu")).lower()
        # 'auto' is a legacy alias from v0.9.3 and earlier where the
        # backend dropdown had three items (Automatic, CPU only, Prefer GPU).
        # Functionally identical to 'gpu', so it maps cleanly.
        if nnmf_backend == "auto":
            nnmf_backend = "gpu"
        if nnmf_backend not in {"cpu", "gpu"}:
            nnmf_backend = "gpu"
        if self.analysis_manager.nnmf_backend_dropdown is not None:
            backend_index = self.analysis_manager.nnmf_backend_dropdown.findData(nnmf_backend)
            if backend_index >= 0:
                self.analysis_manager.nnmf_backend_dropdown.setCurrentIndex(backend_index)
            else:
                self.analysis_manager.mv_analyzer.set_nnmf_backend_preference("gpu")
            self.analysis_manager._sync_nnmf_backend_controls()
        else:
            self.analysis_manager.mv_analyzer.set_nnmf_backend_preference(nnmf_backend)
        try:
            nnmf_max_iter = int(preset.get("nnmf_max_iter", self.analysis_manager.mv_analyzer.nnmf_max_iter))
        except Exception:
            nnmf_max_iter = int(self.analysis_manager.mv_analyzer.nnmf_max_iter)
        if self.analysis_manager.nnmf_max_iter_spinbox is not None:
            self.analysis_manager.nnmf_max_iter_spinbox.setValue(nnmf_max_iter)
        else:
            self.analysis_manager.mv_analyzer.set_nnmf_max_iter(nnmf_max_iter)

        try:
            nnls_max_iter = int(preset.get("nnls_max_iter", self.analysis_manager.mv_analyzer.nnls_max_iter))
        except Exception:
            nnls_max_iter = int(self.analysis_manager.mv_analyzer.nnls_max_iter)
        if self.analysis_manager.nnls_max_iter_spinbox is not None:
            self.analysis_manager.nnls_max_iter_spinbox.setValue(nnls_max_iter)
        else:
            self.analysis_manager.mv_analyzer.set_nnls_max_iter(nnls_max_iter)
        self.analysis_manager.import_seed_init_state(
            preset.get("seed_init_settings", preset.get("w_seed_settings"))
        )

        rows = preset.get("spectral_preset", None)
        if rows is not None and hasattr(self.analysis_manager, "import_resonance_table_state"):
            self.analysis_manager.import_resonance_table_state(rows)


        # 8) result-viewer histograms + labels
        labels = preset.get("labels", None)
        if isinstance(labels, dict) and labels:
            # snapshot so iteration can't be affected
            labels_items = list(labels.items())

            # decouple from preset dict (avoid shared reference)
            self.result_viewer_widget.custom_labels = {}

            for k, v in labels_items:
                try:
                    self.result_viewer_widget.update_label(int(k), v)  # update_label should fill custom_labels
                except Exception:
                    pass

    # ---- drag and drop: TIFF stacks and presets anywhere in the window ----
    # Widgets with their own drop handling (the loader's drop zone, the
    # stitching tile drop zone, pyqtgraph dock dragging) accept the drag
    # first; everything else passes file drags up to the main window.
    #
    # Drops are accepted as a Copy (accept_drop_as_copy): a Shift-drag from
    # Explorer proposes a Move, and accepting that makes Explorer delete the
    # file. While seeds are built or an analysis runs, file drops are refused.
    def _accept_file_drag(self, event) -> None:
        if first_supported_local_file(event.mimeData()) is not None and not self._file_load_blocked():
            accept_drop_as_copy(event)
        else:
            event.ignore()

    def dragEnterEvent(self, event):
        self._accept_file_drag(event)

    def dragMoveEvent(self, event):
        self._accept_file_drag(event)

    def _is_on_stitch_page(self, pos) -> bool:
        page = self.data_handler.loader_widget.stitch_manager.stitch_data_widget
        child = self.childAt(pos)
        return child is not None and (child is page or page.isAncestorOf(child))

    def dropEvent(self, event):
        path = first_supported_local_file(event.mimeData())
        kind = dropped_file_kind(path)
        if kind is None or self._file_load_blocked() or not accept_drop_as_copy(event):
            event.ignore()
            return
        # Load after the drop returns: the drag source (e.g. Explorer) waits
        # for this handler, and loading can take a while or open dialogs.
        if kind == "preset":
            QtCore.QTimer.singleShot(0, lambda: self.load_state_from_path(path))
        elif self._is_on_stitch_page(event.pos()):
            # A tile dropped on the stitching tab picks its folder, as the
            # tab's own drop zone does, instead of replacing the main image.
            stitch_manager = self.data_handler.loader_widget.stitch_manager
            QtCore.QTimer.singleShot(0, lambda: stitch_manager.set_folder(Path(path).parent))
        else:
            QtCore.QTimer.singleShot(0, lambda: self._load_dropped_tiff(path))

    def _load_dropped_tiff(self, path: str) -> None:
        if self._file_load_blocked():
            logger.warning("Dropped TIFF %s not loaded: seed building or analysis in progress.", path)
            return
        self.data_handler.loader_widget.load_tiff(path)

    def switch_section(self, index):
        self.stack_widget.setCurrentIndex(index)

    def eventFilter(self, obj, event):
        if event.type() == QtCore.QEvent.Close:
            if obj == self.result_dock:
                self.dock_result_viewer()
                event.ignore()  # Ignore the close event to prevent the composite_image from closing
                return True
        return super().eventFilter(obj, event)

    def dock_result_viewer(self):
        # Reparent the undocked viewer back into the dock
        self.tab_widget.addTab(self.result_dock, "Result Section")
        self.addDockWidget(QtCore.Qt.RightDockWidgetArea, self.result_dock)
        self.tab_widget.setCurrentIndex(0)

    # convenience method to set some default data
    def set_data(self, fpath):
        self.data_handler.loader_widget.load_tiff(fpath)
        # self.data_handler.loader_widget.text_edit.setText(fpath)
        # self.update_data()
        # set the entry in the data widget to the file path

    # set functions for closing the application
    def closeEvent(self, event):
        if self.analysis_manager.seed_window is not None:
            self.analysis_manager.seed_window.close()

def main(argv: list[str] | None = None) -> int:
    """Launch the HS-MOSAIC GUI. Used as the ``hs-mosaic`` console script."""
    if argv is None:
        argv = sys.argv

    if "--backend-self-test" in argv:
        arg_index = argv.index("--backend-self-test")
        output = argv[arg_index + 1] if len(argv) > arg_index + 1 else None
        return _run_backend_self_test(output)

    import faulthandler
    if sys.stderr is not None:
        faulthandler.enable(all_threads=True)
    from hs_mosaic.widgets.darkmode import set_darkmode

    # PyQt5 aborts the whole process (qFatal) when a Python exception escapes
    # a slot and sys.excepthook is still the default. Log it instead: a typo
    # in an input field must not take the session down.
    import traceback

    def _log_unhandled_exception(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        logger.error(
            "Unhandled exception in a GUI callback (the application keeps running):\n%s",
            "".join(traceback.format_exception(exc_type, exc_value, exc_tb)),
        )

    sys.excepthook = _log_unhandled_exception

    # One line users can grep for when asking "is my GPU actually used?"
    logger.info("Compute backends: %s", torch_devices.describe_accelerators())

    app = QtWidgets.QApplication(argv)
    app.setWindowIcon(QIcon(resource_path("assets/HS-MOSAIC-logo.ico")))
    # On Windows, dark mode is not auto-applied by Qt — apply manually.
    set_darkmode(app)
    main_app = MainApplication()
    try:
        ...
        # set default data directory
        # main_app.set_data('./example_data/2016_05_13_Nematode_K11_60mW_816,7nm_60mW_1064nm_PMT804_HyperwaveVar.mat_COR_Channel1.tif')
    except FileNotFoundError as e:
        logger.error(f"Could not load example data: {e}")

    # Fit the window to the screen it opens on: a fixed 1920x1080 overflows
    # smaller displays such as MacBooks (1440x900 / 1512x982 points).
    available = app.primaryScreen().availableGeometry()
    width = min(1920, available.width())
    height = min(1080, available.height() - 40)  # leave room for the title bar
    main_app.resize(width, height)
    main_app.move(available.x() + (available.width() - width) // 2, available.y())
    main_app.setWindowTitle("HS-MOSAIC")
    main_app.show()
    # pyqtgraph splits docks by stretch using the size at construction time;
    # redo it now that the window has its final size.
    main_app.data_widget.dock_area.topContainer.updateStretch()
    return app.exec_()


if __name__ == '__main__':
    sys.exit(main())
