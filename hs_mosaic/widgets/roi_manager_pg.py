import logging
import os
import sys
import weakref
from dataclasses import dataclass, replace as dc_replace

import numpy as np
import pyqtgraph as pg
from PyQt5 import QtCore, QtWidgets, QtGui
from PyQt5.QtGui import QColor
from pyqtgraph.dockarea import Dock
from scipy.ndimage import gaussian_filter1d, gaussian_filter, label, maximum_filter
from scipy.cluster.hierarchy import linkage, fcluster

from hs_mosaic.composite_image import max_dtype_val, CompositeImageViewWidget as ci
from hs_mosaic.widgets import theme
from hs_mosaic.widgets.custom_pyqt_objects import ImageViewYX
from hs_mosaic.widgets.file_drop_dock import FileDropDock
from hs_mosaic.widgets.hs_image_view import ColorButton
from hs_mosaic.widgets.spectrum_loader import SPECTRUM_FILE_EXTENSIONS, UNCONFIRMED_MAPPINGS, SpectrumLoader
from hs_mosaic.widgets.spectral_axis import normalize_spectral_unit, spectral_axis_label, spectral_csv_header
from hs_mosaic.widgets.vca import extract_endmember_spectra
from hs_mosaic.widgets.unmixing_diagnostics import purify_spectrum, separability
from hs_mosaic.widgets.unmixing_diagnostics_dialog import apply_badge, separability_badge

logger = logging.getLogger('ROI Manager')

# LUT + spectra presets saved from the result viewer (Import > LUT + spectra preset).
LUT_PRESET_EXTENSIONS = (".preset",)
# Files the ROI manager's docks take by drag and drop: the Import menu's two kinds.
DROPPABLE_EXTENSIONS = SPECTRUM_FILE_EXTENSIONS + LUT_PRESET_EXTENSIONS


@dataclass(slots=True)
class AutoROISuggestionSettings:
    projection_mode: str = "Average image"
    use_processed_data: bool = False
    local_background_sigma: float = 8.0
    spatial_bin_factor: int = 1
    smoothing_sigma: float = 1.0
    threshold_ratio: float = 0.65
    peak_region_ratio: float = 0.72
    peak_window: int = 5
    min_group_area: int = 3
    min_roi_diagonal_px: int = 0
    max_groups_per_component: int = 3
    max_rois_per_group: int = 1
    candidate_pool_factor: int = 6
    padding_px: int = 4
    merge_similar_spectra: bool = True
    spectral_similarity_threshold: float = 0.82
    use_gradient_fingerprint: bool = True
    use_hierarchical_grouping: bool = True
    spectral_smoothing_sigma: float = 1.0
    replace_previous_auto: bool = True


@dataclass(slots=True)
class AutoROISuggestion:
    component: int
    y: int
    x: int
    height: int
    width: int
    score: float

class ROIManager(QtCore.QObject):
    max_component_slots = 9
    default_colors = [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0), (0, 255, 255), (255, 0, 255),
                      (255, 255, 255), (128, 128, 128), (128, 0, 0), (128, 128, 0), (0, 128, 0), (128, 0, 128),
                      (0, 128, 128), (0, 0, 128)]
    new_roi_signal = QtCore.pyqtSignal(int)  # Signal to inform about new ROIs
    plot_roi_signal = QtCore.pyqtSignal(str, np.ndarray, str)  # Signal with ROI index and signal
    remove_roi_plot_signal = QtCore.pyqtSignal(str)  # Signal to inform about removed plots.
    processed_data_signal = QtCore.pyqtSignal(np.ndarray)  # Signal to send the processed data to the main composite_image
    color_change_signal = QtCore.pyqtSignal(int, tuple)  # Signal when color is changed in the ROI table
    label_change_signal = QtCore.pyqtSignal(int, str)  # Signal when label is changed in the ROI table
    preset_load_signal = QtCore.pyqtSignal(int, object, object)  # Signal to load a preset
    component_selected_signal = QtCore.pyqtSignal(int)  # 0-based component of the selected ROI row, -1 = none

    def __init__(self, image_view: pg.ImageView, color_manager=None):
        super().__init__()
        self.image_view = image_view
        self.spectral_units = "cm⁻¹"
        self.axis_labels = None
        # True while the spectral axis is made of channel labels or plain
        # channel indices (custom axis without numeric values): imported
        # spectra are then matched to the channels, never interpolated.
        self.spectral_axis_is_discrete = False
        # Axis changes: imported spectra to report once the update is done
        # (see _refit_loaded_spectra / _check_imported_spectra_fit).
        self._imported_spectra_to_warn: dict = {}
        self._imported_spectra_check_pending = False
        self.rois = []  # list that stores each roi object sorted by index
        self.gaussian_specs_by_component: dict[int, list[tuple[float, float, float]]] = {}
        self.roi_region_change_signals = {}
        self.roi_click_signals = {}
        self.active_roi = None
        self.fill_roi = None
        self.subtract_signal = None
        self.wavenumbers = None
        self.roi_id_idx = {}
        self._selection_sync_in_progress = False
        self._highlighted_table_row = None
        self.raw_data = self.image_view.getImageItem().image
        self.subtracted_data = None
        self.normalize_roi_plot_to_unity = False
        self.spectrum_loaders = dict()
        self.auto_roi_settings = AutoROISuggestionSettings()
        self.fixed_w_seed_view = None
        # Wired up by the AnalysisManager, which owns the diagnostics dialog.
        self._diagnostics_open_callback = None
        self._diagnostics_dirty_callback = None
        self._diagnostics_badge = None
        self._diagnostics_button = None
        self._purify_button = None
        # Per-ROI timers for live drag updates (keeps dragging fluid
        # on large stacks: at most one full ROI-mean recompute per interval).
        self._live_update_timers: dict[str, QtCore.QTimer] = {}
        # Live seed-pixel overlay in the image view (one scatter per
        # resonance-driven component, fed by the analysis manager's preview)
        self._seed_pixel_scatters: dict[int, pg.ScatterPlotItem] = {}
        self._seed_overlay_visible = True
        # component index -> user-facing name, mirrored into the combo items
        self._component_display_labels: dict[int, str] = {}
        self._inspector_syncing = False

        # ── Seed table dock ────────────────────────────────────────────
        # Column KEYS stay stable (presets and the analysis manager address
        # columns by these names); only the header display text differs, and
        # rarely-used columns are hidden — their widgets keep existing so all
        # state import/export and per-row logic is unchanged. The hidden
        # controls are surfaced through the inspector panel + context menu.
        # Both ROI-manager docks take spectrum files and LUT/spectra .preset
        # files dropped from the file manager (same as the Import menu). The
        # app replaces file_drop_blocked while seeds are built or a run is busy.
        self.file_drop_blocked = lambda: False
        self.roi_table_dock = FileDropDock("Seed ROIs", size=(810, 500), drop_extensions=DROPPABLE_EXTENSIONS)
        self.roi_table = QtWidgets.QTableWidget()
        cols = ['Name', 'Color', 'Resonance', 'Background', 'Subtract', 'Scale', 'Offset', 'Gaussian σ', 'Export',
                'ROI Shape', 'Live Update', 'Plot', 'Show', 'Remove']
        self.widget_columns = dict(**{col: idx for idx, col in enumerate(cols)})
        self._column_display_names = {'Resonance': 'Component', 'Gaussian σ': 'Smooth σ', 'Show': 'Locate'}
        self._hidden_column_names = ['Background', 'Subtract', 'Scale', 'Offset', 'Gaussian σ',
                                     'Export', 'ROI Shape', 'Live Update', 'Remove']
        self.roi_table.setColumnCount(len(cols))
        self.roi_table.setHorizontalHeaderLabels([self._column_display_names.get(c, c) for c in cols])
        self.roi_table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.roi_table.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        self.roi_table.setAlternatingRowColors(True)
        self.roi_table.verticalHeader().setVisible(False)
        for name in self._hidden_column_names:
            self.roi_table.setColumnHidden(self.widget_columns[name], True)

        self.color_manager = color_manager

        # Connect the selection changed signal of the table to a slot
        self.roi_table.currentCellChanged.connect(self.update_selected_roi)

        # ── Toolbar above the table ────────────────────────────────────
        def _tool_button(text, icon_name, tooltip, slot=None):
            button = QtWidgets.QToolButton()
            button.setText(text)
            button.setIcon(theme.icon(icon_name))
            button.setToolButtonStyle(QtCore.Qt.ToolButtonTextBesideIcon)
            button.setToolTip(tooltip)
            if slot is not None:
                button.clicked.connect(slot)
            return button

        add_roi_button = _tool_button(
            "Add ROI", 'mdi.plus-box-outline',
            "Draw a new rectangular seed ROI in the image (asks for its component).",
            slot=lambda: self.add_roi(),
        )
        suggest_spectra_button = _tool_button(
            "Suggest (VCA)", 'mdi.auto-fix',
            "Automatically estimate pure component spectra (H seeds) from the data "
            "with Vertex Component Analysis, and add them as ROIs or spectrum rows. "
            "Best when each component has at least one near-pure pixel.\n\n"
            "The legacy clustering-based 'Suggest ROIs' method is available "
            "via a toggle inside the dialog.",
            slot=self.suggest_spectra_vca,
        )
        import_button = _tool_button(
            "Import", 'mdi.folder-open-outline',
            "Add seed spectra from measured files or from a saved .preset.",
        )
        import_button.setPopupMode(QtWidgets.QToolButton.InstantPopup)
        import_menu = QtWidgets.QMenu(import_button)
        import_menu.addAction(theme.icon('mdi.chart-line'), "Spectra from file…", self.load_spectra)
        import_menu.addAction(theme.icon('mdi.palette-swatch-outline'),
                              "LUT + spectra preset (.preset)…", self.load_presets)
        import_button.setMenu(import_menu)

        clear_button = QtWidgets.QToolButton()
        clear_button.setIcon(theme.icon('mdi.delete-sweep-outline'))
        clear_button.setToolTip("Remove all ROIs from the image and the table")
        clear_button.clicked.connect(self._confirm_remove_all_rois)

        # Palette selector — bidirectionally synced with the matching selector
        # in the result-viewer toolbar
        from hs_mosaic.widgets.color_manager import create_palette_selector
        palette_label, palette_combobox = create_palette_selector(self.color_manager)

        toolbar_layout = QtWidgets.QHBoxLayout()
        toolbar_layout.setContentsMargins(4, 2, 4, 0)
        toolbar_layout.setSpacing(4)
        toolbar_layout.addWidget(add_roi_button)
        toolbar_layout.addWidget(suggest_spectra_button)
        toolbar_layout.addWidget(import_button)
        toolbar_layout.addStretch(1)
        toolbar_layout.addWidget(palette_label)
        toolbar_layout.addWidget(palette_combobox)
        toolbar_layout.addWidget(clear_button)
        toolbar_widget = QtWidgets.QWidget()
        toolbar_widget.setLayout(toolbar_layout)
        self.roi_table_dock.addWidget(toolbar_widget)
        # table on the left, the selected-ROI inspector as a sidebar
        center_splitter = QtWidgets.QSplitter(QtCore.Qt.Horizontal)
        center_splitter.setChildrenCollapsible(False)
        center_splitter.addWidget(self.roi_table)
        center_splitter.addWidget(self._build_inspector_panel())
        center_splitter.setStretchFactor(0, 1)
        center_splitter.setStretchFactor(1, 0)
        self.roi_table_dock.addWidget(center_splitter)

        # ── Footer: separability badge + seed tools ───────────────────
        diag_layout = QtWidgets.QHBoxLayout()
        diag_layout.setContentsMargins(6, 0, 6, 2)
        self._diagnostics_badge = QtWidgets.QLabel("")
        self._diagnostics_badge.setWordWrap(True)
        self._diagnostics_badge.setToolTip(
            "Smallest eta among the current component spectra: the fraction of the\n"
            "hardest component's fingerprint that no combination of the others can\n"
            "imitate. Small values mean noise and spectral errors are strongly\n"
            "amplified when unmixing."
        )
        self._diagnostics_button = QtWidgets.QPushButton("Separability…")
        self._diagnostics_button.setIcon(theme.icon('mdi.scale-balance'))
        self._diagnostics_button.setToolTip(
            "Open the unmixing diagnostics on the separability tab"
        )
        self._diagnostics_button.setEnabled(False)
        self._diagnostics_button.clicked.connect(self._open_diagnostics)
        diag_layout.addWidget(self._diagnostics_badge, stretch=1)
        diag_layout.addWidget(self._diagnostics_button)
        self._purify_button = QtWidgets.QPushButton("Purify seed…")
        self._purify_button.setIcon(theme.icon('mdi.filter-outline'))
        self._purify_button.setToolTip(
            "Remove another component's contribution from a mixed seed spectrum.\n"
            "Subtracts the largest multiple of a reference seed that keeps the\n"
            "result non-negative, the extrapolation to the pure spectrum when\n"
            "no pure pixel exists."
        )
        self._purify_button.clicked.connect(lambda: self.purify_seed())
        diag_layout.addWidget(self._purify_button)
        diag_widget = QtWidgets.QWidget()
        diag_widget.setLayout(diag_layout)
        self.roi_table_dock.addWidget(diag_widget)
        self.update_diagnostics_badge(None)
        # bind shortcut on del press to remove the selected row / ROI
        del_shortcut = QtWidgets.QShortcut(QtGui.QKeySequence("Del"), self.roi_table)
        del_shortcut.activated.connect(self._remove_selected_or_active_roi)
        esc_shortcut = QtWidgets.QShortcut(QtGui.QKeySequence("Escape"), self.roi_table)
        esc_shortcut.activated.connect(lambda: self._select_roi(None))
        # Right-click menu: all per-row actions (the hidden columns' controls)
        self.roi_table.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
        self.roi_table.customContextMenuRequested.connect(self._show_roi_table_context_menu)
        self._refresh_roi_table_layout()
        QtCore.QTimer.singleShot(0, self._refresh_roi_table_layout)
        self._sync_inspector(None)

        # %% ROI plot
        self.roi_plot_dock = FileDropDock("Seed spectra", size=(320, 240), closable=False,
                                          drop_extensions=DROPPABLE_EXTENSIONS)
        self.roi_plot_dock.setStretch(320, 240)
        self.roi_plotter = ROIPlotter(self)
        self.roi_plot_dock.addWidget(self.roi_plotter)
        # The docks reach back through a weak reference: a closure over self
        # would tie the docks and this manager into a reference cycle, leaving
        # their destruction to Python's garbage collector instead of Qt.
        manager_ref = weakref.ref(self)
        for dock in (self.roi_table_dock, self.roi_plot_dock):
            dock.file_drop_blocked = lambda ref=manager_ref: ref() is None or bool(ref().file_drop_blocked())
            dock.filesDropped.connect(self.import_dropped_files)

    # ------------------------------------------------------------------
    # Inspector panel: fine-tuning controls for the selected row.
    # Each control proxies the (hidden) table-cell widget of that row, so
    # every existing handler, preset import/export and analysis lookup keeps
    # working on the table widgets as before.
    # ------------------------------------------------------------------
    def _build_inspector_panel(self) -> QtWidgets.QWidget:
        panel = QtWidgets.QWidget()
        panel.setObjectName("InspectorPanel")
        panel.setMinimumWidth(210)
        panel.setMaximumWidth(300)
        layout = QtWidgets.QVBoxLayout(panel)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(6)

        header = QtWidgets.QHBoxLayout()
        self._insp_title = QtWidgets.QLabel("No ROI selected")
        header.addWidget(self._insp_title, stretch=1)
        self._insp_export = QtWidgets.QToolButton()
        self._insp_export.setIcon(theme.icon('mdi.export-variant'))
        self._insp_export.setToolTip("Export the selected seed spectrum as CSV")
        self._insp_export.clicked.connect(
            lambda: self._call_for_selected_roi(self.export_roi))
        header.addWidget(self._insp_export)
        self._insp_remove = QtWidgets.QToolButton()
        self._insp_remove.setIcon(theme.icon('mdi.trash-can-outline'))
        self._insp_remove.setToolTip("Remove the selected ROI (Del)")
        self._insp_remove.clicked.connect(self._remove_selected_or_active_roi)
        header.addWidget(self._insp_remove)
        layout.addLayout(header)

        form = QtWidgets.QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(8)
        form.setVerticalSpacing(4)
        form.setLabelAlignment(QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter)

        def _add_form_row(label_text, widget, tooltip):
            label = QtWidgets.QLabel(label_text)
            label.setToolTip(tooltip)
            widget.setToolTip(tooltip)
            form.addRow(label, widget)
            return widget

        self._insp_shape = QtWidgets.QComboBox()
        self._insp_shape.addItems(["LineROI", "RectROI", "EllipseROI", "RotatableRectROI"])
        _add_form_row("Shape", self._insp_shape, "Geometry of the selected ROI")
        self._insp_shape.currentTextChanged.connect(
            lambda text: self._forward_inspector_combo('ROI Shape', text))

        self._insp_scale = QtWidgets.QDoubleSpinBox()
        self._insp_scale.setRange(1e-2, 1e6)
        self._insp_scale.setDecimals(2)
        _add_form_row("Scale", self._insp_scale,
                      "Multiply the ROI's mean spectrum before it is used as a seed")
        self._insp_scale.valueChanged.connect(
            lambda value: self._forward_inspector_value('Scale', value))

        self._insp_offset = QtWidgets.QDoubleSpinBox()
        self._insp_offset.setRange(-max_dtype_val, max_dtype_val)
        self._insp_offset.setSingleStep(500)
        _add_form_row("Offset", self._insp_offset,
                      "Add a constant to the ROI's mean spectrum (negative values are clipped at 0)")
        self._insp_offset.valueChanged.connect(
            lambda value: self._forward_inspector_value('Offset', value))

        self._insp_sigma = QtWidgets.QDoubleSpinBox()
        self._insp_sigma.setRange(0, 100)
        self._insp_sigma.setSingleStep(0.5)
        _add_form_row("Smooth σ", self._insp_sigma,
                      "Gaussian smoothing of the ROI's mean spectrum (in channels)")
        self._insp_sigma.valueChanged.connect(
            lambda value: self._forward_inspector_value('Gaussian σ', value))

        layout.addLayout(form)

        self._insp_live = QtWidgets.QCheckBox("Live update")
        self._insp_live.setToolTip("Update the seed spectrum while dragging the ROI "
                                   "(uncheck to update only when the drag ends)")
        layout.addWidget(self._insp_live)
        self._insp_live.toggled.connect(
            lambda state: self._forward_inspector_check('Live Update', state))

        self._insp_background = QtWidgets.QCheckBox("Background comp.")
        self._insp_background.setToolTip(
            "Mark this row's component as a background component "
            "(its seed is computed from unsubtracted data)")
        layout.addWidget(self._insp_background)
        self._insp_background.toggled.connect(
            lambda state: self._forward_inspector_check('Background', state))

        self._insp_subtract = QtWidgets.QCheckBox("Subtract BG")
        self._insp_subtract.setToolTip(
            "Subtract this ROI's mean spectrum from every pixel of the stack "
            "(only one ROI can be the subtraction source)")
        layout.addWidget(self._insp_subtract)
        self._insp_subtract.toggled.connect(self._forward_inspector_subtract)

        layout.addStretch(1)

        self._inspector_panel = panel
        self._inspector_row_widgets = {
            'ROI Shape': self._insp_shape,
            'Scale': self._insp_scale,
            'Offset': self._insp_offset,
            'Gaussian σ': self._insp_sigma,
            'Live Update': self._insp_live,
            'Background': self._insp_background,
            'Subtract': self._insp_subtract,
        }
        return panel

    def _selected_inspector_row(self) -> int | None:
        row = self.roi_table.currentRow()
        if 0 <= row < len(self.rois):
            return row
        return None

    def _call_for_selected_roi(self, func):
        row = self._selected_inspector_row()
        if row is not None:
            func(self.rois[row])

    def _forward_inspector_value(self, column: str, value: float):
        if self._inspector_syncing:
            return
        row = self._selected_inspector_row()
        if row is None:
            return
        widget = self.roi_table.cellWidget(row, self.widget_columns[column])
        if widget is not None:
            widget.setValue(value)  # the cell widget's own handler does the work

    def _forward_inspector_combo(self, column: str, text: str):
        if self._inspector_syncing:
            return
        row = self._selected_inspector_row()
        if row is None:
            return
        widget = self.roi_table.cellWidget(row, self.widget_columns[column])
        if widget is not None and widget.currentText() != text:
            widget.setCurrentText(text)

    def _forward_inspector_check(self, column: str, state: bool):
        if self._inspector_syncing:
            return
        row = self._selected_inspector_row()
        if row is None:
            return
        widget = self.roi_table.cellWidget(row, self.widget_columns[column])
        if widget is not None:
            widget.setChecked(state)  # stateChanged handlers fire from here

    def _forward_inspector_subtract(self, state: bool):
        if self._inspector_syncing:
            return
        row = self._selected_inspector_row()
        if row is None:
            return
        widget = self.roi_table.cellWidget(row, self.widget_columns['Subtract'])
        if widget is None:
            return
        # the Subtract checkbox is wired to `clicked`, which programmatic
        # setChecked does not emit — call the handler explicitly
        with QtCore.QSignalBlocker(widget):
            widget.setChecked(state)
        self._handle_subtract_toggled(widget, state)

    def _sync_inspector(self, row: int | None):
        """Mirror the selected row's (hidden) cell widgets into the inspector."""
        panel = getattr(self, "_inspector_panel", None)
        if panel is None:
            return
        if row is None or not 0 <= row < len(self.rois):
            self._inspector_syncing = True
            try:
                self._insp_title.setText("No ROI selected")
                for widget in self._inspector_row_widgets.values():
                    widget.setEnabled(False)
                self._insp_export.setEnabled(False)
                self._insp_remove.setEnabled(False)
            finally:
                self._inspector_syncing = False
            return

        roi = self.rois[row]
        self._inspector_syncing = True
        try:
            color = self._get_roi_base_color(roi)
            name_widget = self.roi_table.cellWidget(row, self.widget_columns['Name'])
            name = name_widget.text() if name_widget is not None else getattr(roi, 'label', '')
            self._insp_title.setText(
                f"<span style='color:{color.name()};'>◼</span> <b>{name}</b>")
            for column, widget in self._inspector_row_widgets.items():
                cell = self.roi_table.cellWidget(row, self.widget_columns[column])
                if cell is None:
                    widget.setEnabled(False)
                    continue
                widget.setEnabled(cell.isEnabled())
                if isinstance(widget, QtWidgets.QComboBox):
                    widget.setCurrentText(cell.currentText())
                elif isinstance(widget, QtWidgets.QCheckBox):
                    widget.setChecked(cell.isChecked())
                else:
                    widget.setValue(cell.value())
            self._insp_export.setEnabled(True)
            self._insp_remove.setEnabled(True)
        finally:
            self._inspector_syncing = False

    # ------------------------------------------------------------------
    # Live seed-pixel overlay (markers in the image view, one per component)
    # ------------------------------------------------------------------
    def set_seed_pixel_overlay(self, component: int, pixels):
        """Show (or clear, with ``pixels=None``) a component's seed pixels.

        ``pixels`` is the ``(y_coords, x_coords)`` tuple that
        ``find_seed_pixels`` returns; markers are drawn as crosses in the
        component's color, on top of the image but below the ROIs' handles.
        """
        scatter = self._seed_pixel_scatters.get(component)
        if pixels is None or len(pixels[0]) == 0:
            if scatter is not None:
                self.image_view.getView().removeItem(scatter)
                del self._seed_pixel_scatters[component]
            return
        color = self._component_qcolor(component) or QtGui.QColor(255, 255, 255)
        pen = pg.mkPen(color, width=1)
        if scatter is None:
            scatter = pg.ScatterPlotItem(symbol='+', size=7, brush=None, pxMode=True)
            scatter.setZValue(50)
            scatter.setVisible(self._seed_overlay_visible)
            self._seed_pixel_scatters[component] = scatter
            self.image_view.getView().addItem(scatter)
        scatter.setData(
            x=np.asarray(pixels[1], dtype=float) + 0.5,
            y=np.asarray(pixels[0], dtype=float) + 0.5,
            pen=pen,
        )

    def prune_seed_pixel_overlays(self, keep_components: set[int]):
        """Remove overlays of components that no longer have a live preview."""
        for component in list(self._seed_pixel_scatters):
            if component not in keep_components:
                self.set_seed_pixel_overlay(component, None)

    def set_seed_overlay_visible(self, visible: bool):
        self._seed_overlay_visible = bool(visible)
        for scatter in self._seed_pixel_scatters.values():
            scatter.setVisible(self._seed_overlay_visible)

    def refresh_seed_overlay_colors(self):
        for component, scatter in self._seed_pixel_scatters.items():
            color = self._component_qcolor(component)
            if color is not None:
                scatter.setPen(pg.mkPen(color, width=1))

    def _confirm_remove_all_rois(self):
        if not self.rois:
            return
        answer = QtWidgets.QMessageBox.question(
            None, "Clear all ROIs",
            f"Remove all {len(self.rois)} ROI rows (including loaded spectra)?",
            QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
            QtWidgets.QMessageBox.No,
        )
        if answer == QtWidgets.QMessageBox.Yes:
            self.remove_all_rois()

    def update_data(self, data_cyx: np.ndarray = None):
        """
        Callback when new data is loaded into the image view.

        Parameters
        ----------
        data_cyx : np.ndarray, optional
            New data to use. If None, uses the current image data.
        Returns
        -------
        """
        logger.info(f"Updating raw data in ROI Manager")
        self.raw_data = data_cyx
        # check if there is a roi that is used for background subtraction
        if self.fill_roi is not None:
            # find the index of this roi and subtract it
            logger.info('Reapplying background subtraction to new data')
            for row in range(self.roi_table.rowCount()):
                if self.roi_table.cellWidget(row, self.widget_columns['Subtract']).isChecked():
                    self.subtract_background(self.rois[row], refill=False)
                    # break the for loop, only one roi can be used for background subtraction
                    break

        logger.info("Updating gaussian models")
        # check for gaussian model rois and replot them
        self.update_gaussian_models_from_spectral_info(self.gaussian_specs_by_component)

        # remove all fixed W from the rois (when new data is loaded, or after binning)
        c = 0
        for roi in self.rois:
            if hasattr(roi, 'fixed_W'):
                del roi.fixed_W
                c += 1
                logger.info(f"Removed fixed W from {c} ROIs after data update")
        # prompt a warning to the user if any fixed W were removed
        if c > 0:
            QtWidgets.QMessageBox.warning(None, "Fixed W removed",
                                          f"{c} ROIs had fixed W values assigned which were removed after data update.")
        self.replot_all_rois()

    def update_wavenumbers(self, wavenumbers):
        self.wavenumbers = wavenumbers
        self._refit_loaded_spectra()

    def set_axis_labels(self, labels):
        """Store the spectral axis' custom channel labels (None = no labels).

        Spectra imported from files are put on the axis again, because
        label files are matched to the channels by these labels.
        """
        self.axis_labels = None if labels is None else [str(label) for label in labels]
        if self.spectrum_loaders:
            self._refit_loaded_spectra()

    def _refit_loaded_spectra(self):
        """Put spectra imported from files on the current spectral axis again.

        Runs on every axis change. The app sets the new axis values before the
        new labels, so this can briefly see a mix of both; nothing here is
        final until ``_check_imported_spectra_fit`` runs after the update.

        * A spectrum whose channels were confirmed (by label, value or
          interpolation) but could now only be placed by channel number or
          file order, or not at all on a custom axis, keeps its current values
          while the channel count is unchanged: the image's channels did not
          move, only their description did. The user is told once, until a
          later axis confirms the match again.
        * A spectrum placed newly by channel number or file order (the
          channel count changed) is warned about like an import.
        * A spectrum that cannot be put on the axis otherwise (another
          channel count, or no overlap with a calculated axis) keeps its values
          but the check afterwards turns its H seed off, and on again once it
          fits.

        The last refit of an update decides what is reported, so the brief
        mix of new values and old labels never produces a warning.
        """
        groups: dict[int, tuple[SpectrumLoader, list]] = {}
        for roi_id, (spec, index) in self.spectrum_loaders.items():
            row = self.roi_id_idx.get(roi_id)
            if row is None:
                continue
            groups.setdefault(id(spec), (spec, []))[1].append((self.rois[row], index))

        n_channels = None if self.wavenumbers is None else int(np.size(self.wavenumbers))
        for key, (spec, members) in groups.items():
            name = getattr(members[0][0], "label", "") or "imported spectrum"
            previous_mapping, previous_spectra = spec.mapping, spec.target_spectra
            confirmed_before = previous_mapping is not None and previous_mapping not in UNCONFIRMED_MAPPINGS
            same_length = bool(previous_spectra) and len(previous_spectra[0]) == n_channels
            spec.update_target_axis(self.wavenumbers, self.axis_labels, self.spectral_axis_is_discrete)
            self._imported_spectra_to_warn.pop(key, None)
            spec.unfit_reason = None
            try:
                spec.prepare_spectrum()
            except ValueError as exc:
                logger.info("Imported spectrum '%s' does not fit the spectral axis (yet): %s", name, exc)
                spec.mapping, spec.target_spectra = previous_mapping, previous_spectra
                if confirmed_before and same_length and self.spectral_axis_is_discrete:
                    reason = str(exc).rstrip(".")
                    self._queue_kept_warning(key, spec, name, reason[:1].lower() + reason[1:])
                else:
                    spec.unfit_reason = str(exc)
                continue

            if spec.mapping not in UNCONFIRMED_MAPPINGS:
                spec.kept_warned = False
            elif confirmed_before:
                if same_length:
                    note = spec.position_note
                    spec.mapping, spec.target_spectra = previous_mapping, previous_spectra
                    self._queue_kept_warning(key, spec, name, note)
                    continue
                spec.kept_warned = False
                self._imported_spectra_to_warn[key] = (spec, name, "reordered", None)

            for roi, index in members:
                roi.update_spectrum(spec.target_spectra[index])

        self._schedule_imported_spectra_check()
        try:
            self.replot_all_rois()
        except Exception as e:
            logger.error(f"Error while replotting ROIs after wavenumber update: {e}. Data must still be updated")

    def _queue_kept_warning(self, key, spec, name, note):
        """Report once that a spectrum keeps its per-channel values (until it is confirmed again)."""
        if not getattr(spec, "kept_warned", False):
            self._imported_spectra_to_warn[key] = (spec, name, "kept", note)

    def _schedule_imported_spectra_check(self):
        if self.spectrum_loaders and not self._imported_spectra_check_pending:
            self._imported_spectra_check_pending = True
            QtCore.QTimer.singleShot(0, self._check_imported_spectra_fit)

    def _check_imported_spectra_fit(self):
        """After an axis update: switch off seeds that no longer fit, and tell the user once."""
        self._imported_spectra_check_pending = False
        n_channels = None if self.wavenumbers is None else int(np.size(self.wavenumbers))
        switched_off, switched_on = [], []
        for roi_id, (spec, index) in list(self.spectrum_loaders.items()):
            row = self.roi_id_idx.get(roi_id)
            if row is None:
                continue
            roi = self.rois[row]
            reason = getattr(spec, "unfit_reason", None)
            fits = reason is None and n_channels is not None and np.size(roi.spectrum_data) == n_channels
            if not fits and getattr(roi, "seed_H_enabled", True):
                self.set_row_seed_enabled(row, False, by_axis=True)
                switched_off.append((roi.label, reason))
            elif fits and getattr(roi, "seed_off_for_axis", False):
                self.set_row_seed_enabled(row, True, by_axis=True)
                switched_on.append(roi.label)

        pending, self._imported_spectra_to_warn = self._imported_spectra_to_warn, {}
        live_loaders = {id(spec) for spec, _ in self.spectrum_loaders.values()}
        for key, (spec, name, kind, note) in pending.items():
            if key not in live_loaders:
                continue
            if kind == "reordered":
                self._warn_if_matched_by_channel_order(spec, name)
            else:
                spec.kept_warned = True
                QtWidgets.QMessageBox.warning(
                    None,
                    "Imported Spectrum Kept",
                    f"{name}: after the spectral-axis change, {note}.\n\n"
                    "The row keeps the values it had on each channel. Check them, or import "
                    "the file again if the image's channels changed.",
                )
        if switched_off:
            lines = "\n".join(f"• {label}" + (f": {reason}" if reason else "") for label, reason in switched_off)
            QtWidgets.QMessageBox.warning(
                None,
                "Imported Spectra Don't Fit the Axis",
                "These imported spectra could not be put on the current spectral axis "
                f"({n_channels} channels):\n\n{lines}\n\n"
                "Their rows no longer act as H seeds. They do again if the axis fits them again "
                "during this session; otherwise import the files again.",
            )
        if switched_on:
            logger.info("Imported spectra fit the axis again; H seeds back on: %s", ", ".join(switched_on))

    def eventFilter(self, watched, event):
        """
        Intercept events on ROI table widgets to synchronize selection with the image view.
        """
        if not self._selection_sync_in_progress and event.type() in (QtCore.QEvent.MouseButtonPress, QtCore.QEvent.FocusIn):
            row = self._row_for_table_widget(watched)
            if row is not None:
                is_click = event.type() == QtCore.QEvent.MouseButtonPress
                already_active = is_click and 0 <= row < len(self.rois) and self.rois[row] is self.active_roi
                if already_active:
                    QtCore.QTimer.singleShot(0, lambda: self._select_roi(None))
                else:
                    QtCore.QTimer.singleShot(
                        0,
                        lambda row=row: self._select_roi_by_row(
                            row,
                            ensure_image_visible=False,
                            ensure_table_visible=False,
                            sync_table_selection=False,
                        ),
                    )
        return super().eventFilter(watched, event)

    def _register_table_selection_widget(self, widget: QtWidgets.QWidget | None, roi_id: str | None = None):
        """
        Install event filters on the given widget and all its child widgets to synchronize selection with the image view.
        The stable ROI id is tagged onto the widgets so `_row_for_table_widget` resolves the row in O(1)
        (rows shift on removal, ids do not).
        """
        if widget is None:
            return
        for child in [widget, *widget.findChildren(QtWidgets.QWidget)]:
            if roi_id is not None:
                child.setProperty("hs_roi_id", roi_id)
            if child.property("roi_selection_filter_installed"):
                continue
            child.setProperty("roi_selection_filter_installed", True)
            child.installEventFilter(self)

    def _retag_row_widgets(self, row: int, roi_id: str):
        """Update the ROI-id tag on every cell widget of a row (after the ROI object was replaced)."""
        for col in range(self.roi_table.columnCount()):
            cell = self.roi_table.cellWidget(row, col)
            if cell is None:
                continue
            for child in [cell, *cell.findChildren(QtWidgets.QWidget)]:
                child.setProperty("hs_roi_id", roi_id)

    def _row_for_table_widget(self, widget: QtCore.QObject | None) -> int | None:
        # Fast path: the widgets carry their ROI's stable id as a property.
        current = widget
        while isinstance(current, QtCore.QObject):
            roi_id = current.property("hs_roi_id")
            if roi_id:
                row = self.roi_id_idx.get(str(roi_id))
                if row is not None:
                    return row
            current = current.parent() if hasattr(current, "parent") else None
        # Fallback: exhaustive scan (widgets created before tagging existed)
        current = widget
        while isinstance(current, QtCore.QObject):
            for row in range(self.roi_table.rowCount()):
                for col in range(self.roi_table.columnCount()):
                    if self.roi_table.cellWidget(row, col) is current:
                        return row
            current = current.parent() if hasattr(current, "parent") else None
        return None

    def _refresh_roi_table_layout(self):
        """
        Adjust column widths based on content and available space, with special handling for checkbox columns.
        Only the visible columns matter; hidden columns keep their widgets but take no space.
        """
        header = self.roi_table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(QtWidgets.QHeaderView.Interactive)
        auto_widths = getattr(self, "_roi_table_auto_widths", {})
        checkbox_columns = {"Plot"}
        indicator_width = self.roi_table.style().pixelMetric(QtWidgets.QStyle.PM_IndicatorWidth) + 16

        default_widths = {
            "Name": 170,
            "Resonance": 150,
            "Color": 48,
            "Plot": 52,
            "Show": 64,
        }
        for name, width in default_widths.items():
            if name in self.widget_columns:
                column = self.widget_columns[name]
                desired_width = width
                if name in checkbox_columns:
                    # adjust checkbox column to fit the header text if it's wider than the indicator
                    header_item = self.roi_table.horizontalHeaderItem(column)
                    header_text = header_item.text() if header_item is not None else name
                    desired_width = max(header.fontMetrics().horizontalAdvance(header_text) + 12, indicator_width)

                current_width = self.roi_table.columnWidth(column)
                previous_auto_width = auto_widths.get(column)
                if previous_auto_width is None or abs(current_width - previous_auto_width) <= 2 or current_width < desired_width:
                    self.roi_table.setColumnWidth(column, desired_width)
                    auto_widths[column] = desired_width

        # After setting default widths, distribute remaining space to the "Name"
        # and "Resonance" columns — capped, so a very wide table does not blow
        # the first two columns up to half the window each.
        flexible_columns = [
            (self.widget_columns[name], cap)
            for name, cap in (("Name", 340), ("Resonance", 260))
            if name in self.widget_columns
        ]
        available_width = self.roi_table.viewport().width()
        current_width = sum(
            self.roi_table.columnWidth(col)
            for col in range(self.roi_table.columnCount())
            if not self.roi_table.isColumnHidden(col)
        )
        extra_width = available_width - current_width
        if extra_width > 0 and flexible_columns:
            extra_per_column, remainder = divmod(extra_width, len(flexible_columns))
            for index, (column, cap) in enumerate(flexible_columns):
                new_width = self.roi_table.columnWidth(column) + extra_per_column + (1 if index < remainder else 0)
                new_width = min(new_width, cap)
                self.roi_table.setColumnWidth(column, new_width)
                auto_widths[column] = new_width

        self.roi_table.resizeRowsToContents()
        self._roi_table_auto_widths = auto_widths

    def _remove_selected_or_active_roi(self):
        """
        Remove the selected or active ROI highlight from the image view, if possible.
        """
        if self.active_roi in self.rois:
            self.remove_roi(self.active_roi)
            return
        row = self.roi_table.currentRow()
        if 0 <= row < len(self.rois):
            self.remove_roi(self.rois[row])

    def _select_table_row(
        self,
        row: int,
        ensure_visible: bool = False,
    ):
        if not 0 <= row < self.roi_table.rowCount():
            return

        model_index = self.roi_table.model().index(row, 0)
        self.roi_table.clearSelection()
        self.roi_table.setCurrentIndex(model_index)
        self.roi_table.selectRow(row)
        if ensure_visible:
            self.roi_table.scrollTo(model_index, QtWidgets.QAbstractItemView.PositionAtCenter)

    def _apply_table_row_highlight(self, row: int, highlighted: bool):
        """
        Apply or remove highlight styling to the 'Name' widget of the specified table row if selected.
        """
        if not 0 <= row < self.roi_table.rowCount():
            return

        name_widget = self.roi_table.cellWidget(row, self.widget_columns['Name'])
        if name_widget is None:
            return

        base_style = name_widget.property("roi_base_style")
        if base_style is None:
            base_style = name_widget.styleSheet()
            name_widget.setProperty("roi_base_style", base_style)

        if highlighted:
            accent = QtGui.QColor(theme.ACCENT)
            r, g, b = accent.red(), accent.green(), accent.blue()
            highlight_style = (
                f"{base_style}\n"
                "QLineEdit {"
                f" border: 2px solid rgb({r}, {g}, {b});"
                f" background-color: rgba({r}, {g}, {b}, 0.15);"
                " }"
            )
            name_widget.setStyleSheet(highlight_style)
        else:
            name_widget.setStyleSheet(str(base_style))
            name_widget.style().unpolish(name_widget)
            name_widget.style().polish(name_widget)
            name_widget.update()
        self.roi_table.resizeRowToContents(row)

    def _set_table_row_highlight(self, row: int | None):
        previous_row = self._highlighted_table_row
        if previous_row is not None and previous_row != row:
            self._apply_table_row_highlight(previous_row, highlighted=False)

        if row is None or not 0 <= row < self.roi_table.rowCount():
            self._highlighted_table_row = None
            return

        self._apply_table_row_highlight(row, highlighted=True)
        self._highlighted_table_row = row

    def _ensure_roi_visible(self, roi: pg.ROI, always_center: bool = False):
        """
        Adjust the view to ensure the given ROI is fully visible.
        """
        if roi is None or isinstance(roi, DummyROI):
            return

        bounds = roi.mapRectToParent(roi.boundingRect())
        if not bounds.isValid() or bounds.isNull():
            return

        view = self.image_view.getView()
        view_box = view.getViewBox() if hasattr(view, "getViewBox") else view
        x_range, y_range = view_box.viewRange()
        x0, x1 = sorted((float(x_range[0]), float(x_range[1])))
        y0, y1 = sorted((float(y_range[0]), float(y_range[1])))

        fully_visible = (
            bounds.left() >= x0
            and bounds.right() <= x1
            and bounds.top() >= y0
            and bounds.bottom() <= y1
        )
        if fully_visible and not always_center:
            return

        view_width = max(1.0, x1 - x0, float(bounds.width()) * 1.15)
        view_height = max(1.0, y1 - y0, float(bounds.height()) * 1.15)
        center = bounds.center()
        center_x = float(center.x())
        center_y = float(center.y())

        image = self.raw_data if self.raw_data is not None else self.image_view.getImageItem().image
        if image is not None:
            image_shape = np.shape(image)
            if len(image_shape) >= 2:
                image_height = float(image_shape[-2])
                image_width = float(image_shape[-1])
                if view_width < image_width:
                    center_x = float(np.clip(center_x, view_width / 2.0, image_width - view_width / 2.0))
                else:
                    center_x = image_width / 2.0
                if view_height < image_height:
                    center_y = float(np.clip(center_y, view_height / 2.0, image_height - view_height / 2.0))
                else:
                    center_y = image_height / 2.0

        target_x = (center_x - view_width / 2.0, center_x + view_width / 2.0)
        target_y = (center_y - view_height / 2.0, center_y + view_height / 2.0)
        if hasattr(view_box, "setRange"):
            view_box.setRange(xRange=target_x, yRange=target_y, padding=0.0)
        else:
            view_box.setXRange(*target_x, padding=0.0)
            view_box.setYRange(*target_y, padding=0.0)

    def _select_roi(
        self,
        roi: pg.ROI | None,
        ensure_image_visible: bool = False,
        ensure_table_visible: bool = False,
        sync_table_selection: bool = True,
    ):
        """
        Select the given ROI, update the table selection and highlight, and optionally ensure visibility in the image view and table.
        """
        row = self.roi_id_idx.get(str(roi)) if roi is not None else None
        if row is None or not 0 <= row < len(self.rois):
            self.active_roi = None
            for other_roi in self.rois:
                self.set_roi_highlight(other_roi, highlighted=False)
            self._set_table_row_highlight(None)
            self._sync_inspector(None)
            self.component_selected_signal.emit(-1)
            return

        self.active_roi = roi
        if sync_table_selection:
            self._selection_sync_in_progress = True
            try:
                self._select_table_row(
                    row,
                    ensure_visible=ensure_table_visible,
                )
            finally:
                self._selection_sync_in_progress = False

        for other_roi in self.rois:
            self.set_roi_highlight(other_roi, highlighted=other_roi == roi)
        self._set_table_row_highlight(row)
        self._sync_inspector(row)
        component = self.component_number_from_table_index(row)
        self.component_selected_signal.emit(-1 if component is None else int(component))

        if ensure_image_visible:
            self._ensure_roi_visible(roi)

    def _select_roi_by_row(
        self,
        row: int,
        ensure_image_visible: bool = False,
        ensure_table_visible: bool = False,
        sync_table_selection: bool = True,
    ):
        if not 0 <= row < len(self.rois):
            return
        self._select_roi(
            self.rois[row],
            ensure_image_visible=ensure_image_visible,
            ensure_table_visible=ensure_table_visible,
            sync_table_selection=sync_table_selection,
        )

    def _show_roi_by_row(self, row: int):
        if not 0 <= row < len(self.rois):
            return
        self._select_roi_by_row(row, ensure_image_visible=False, ensure_table_visible=True)
        self._ensure_roi_visible(self.rois[row], always_center=True)

    def _show_roi_for_table_widget(self, widget: QtWidgets.QWidget | None):
        row = self._row_for_table_widget(widget)
        if row is None:
            return
        # handle dummy rois with only W data
        roi = self.rois[row] if 0 <= row < len(self.rois) else None
        if roi is not None and hasattr(roi, "fixed_W"):
            self._show_fixed_w_seed(roi)
            return
        self._show_roi_by_row(row)

    def _show_fixed_w_seed(self, roi: pg.ROI):
        fixed_W = getattr(roi, "fixed_W", None)
        if fixed_W is None or self.raw_data is None or np.ndim(self.raw_data) < 3:
            return

        _, height, width = self.raw_data.shape
        if np.size(fixed_W) != height * width:
            logger.warning(
                "Cannot show fixed W seed for ROI %s because shape %s does not match image size (%s, %s).",
                roi,
                np.shape(fixed_W),
                height,
                width,
            )
            return

        w_image = np.asarray(fixed_W, dtype=float).reshape(height, width)
        if self.fixed_w_seed_view is None:
            self.fixed_w_seed_view = ImageViewYX()
            self.fixed_w_seed_view.ui.roiBtn.hide()
            self.fixed_w_seed_view.ui.menuBtn.hide()

        color = self._get_roi_base_color(roi)
        cmap = pg.ColorMap(
            pos=np.array([0.0, 1.0]),
            color=np.array([[0, 0, 0, 255], [color.red(), color.green(), color.blue(), 255]]),
        )
        self.fixed_w_seed_view.setColorMap(cmap)
        self.fixed_w_seed_view.setImage(w_image)
        self.fixed_w_seed_view.setWindowTitle(f"{roi.label} W Seed")
        self.fixed_w_seed_view.show()
        self.fixed_w_seed_view.raise_()

    def _component_from_table_widget(self, widget: QtWidgets.QWidget | None) -> int | None:
        row = self._row_for_table_widget(widget)
        if row is None:
            return None
        return self.component_number_from_table_index(row)

    def _set_component_color(self, component_number: int | None, qcolor: QtGui.QColor, emit_signal: bool = True):
        """
        Helper method to set the color for a given component number, update the default colors,
        and optionally emit a signal to the color manager.
        """
        if component_number is None:
            return
        rgb = qcolor.getRgb()[:-1]
        self.default_colors[component_number % len(self.default_colors)] = rgb
        if self.color_manager is None:
            return
        if emit_signal:
            self.color_manager.set_color_rgb(component_number, rgb)
            return
        blocker = QtCore.QSignalBlocker(self.color_manager)
        self.color_manager.set_color_rgb(component_number, rgb)
        del blocker

    def _component_qcolor(self, component_number: int | None) -> QtGui.QColor | None:
        if component_number is None:
            return None
        if self.color_manager is not None:
            return QtGui.QColor(self.color_manager.get_qcolor(component_number))
        rgb = self.default_colors[component_number % len(self.default_colors)]
        return QtGui.QColor(*rgb)

    def _swap_component_colors(self, first_component: int | None, second_component: int | None):
        """
        Swap component colors when a ROI is reassigned between components.

        The visual identity follows the reassigned ROI: if a row moves from
        component 2 to component 3, component 3 receives component 2's previous
        color and component 2 receives component 3's previous color.
        """
        if first_component is None or second_component is None:
            return
        first_component = int(first_component)
        second_component = int(second_component)
        if first_component == second_component:
            return

        first_color = self._component_qcolor(first_component)
        second_color = self._component_qcolor(second_component)
        if first_color is None or second_color is None:
            return

        self._set_component_color(first_component, second_color, emit_signal=False)
        self._set_component_color(second_component, first_color, emit_signal=False)
        self.reload_colors()
        self._emit_component_color_updates([first_component, second_component])

    def _emit_component_color_updates(self, component_numbers):
        """
        Send color update signals for the specified component numbers to ensure all listeners are updated with the current colors.
        """
        if self.color_manager is None:
            return
        seen = set()    # make sure each component number only emits one signal, even if it appears multiple times in the list (e.g. multiple ROIs with same component)
        for component_number in component_numbers:
            if component_number is None or component_number in seen:
                continue
            seen.add(component_number)
            self.color_manager.sigColorChanged.emit(component_number, self.color_manager.get_qcolor(component_number))

    def _apply_row_color(self, row: int, qcolor: QtGui.QColor, update_widget: bool = True):
        if not 0 <= row < len(self.rois):
            return
        roi = self.rois[row]
        label_widget = self.roi_table.cellWidget(row, self.widget_columns['Name'])
        label_text = label_widget.text() if label_widget is not None else getattr(roi, "label", f"ROI {row + 1}")
        self.set_roi_properties(roi, qcolor, label_text)
        color_widget: ColorButton | None = self.roi_table.cellWidget(row, self.widget_columns['Color'])
        if update_widget and color_widget is not None:
            color_widget.setColor(qcolor)
        self.update_roi_plot(roi)
        component_number = self.component_number_from_table_index(row)
        if component_number is not None:
            self.roi_plotter.update_component_fallback(component_number)

    def _handle_color_button_changed(self, widget: QtWidgets.QWidget | None, qcolor: QtGui.QColor):
        """
        Set the component color based on the color button change, update the ROI color, and emit signals to update the color manager if applicable.
        """
        row = self._row_for_table_widget(widget)
        if row is None:
            return
        component_number = self.component_number_from_table_index(row)
        if self.color_manager is not None and component_number is not None:
            self.update_roi_color(row, qcolor, emit_signal=False)
            self._set_component_color(component_number, qcolor, emit_signal=True)
            return
        self.update_roi_color(row, qcolor)

    def _handle_component_changed(self, widget: QtWidgets.QWidget | None):
        row = self._row_for_table_widget(widget)
        if row is None or not 0 <= row < len(self.rois):
            return
        old_component = widget.property("last_component_number")
        new_component = self.component_number_from_table_index(row)
        widget.setProperty("last_component_number", new_component)
        self.roi_plotter.roi_component_changed(str(self.rois[row]), new_component)
        if old_component is not None and old_component != new_component:
            self._swap_component_colors(int(old_component), new_component)
            self._emit_label_for_component(int(old_component))
        if new_component is not None:
            self._emit_label_for_component(new_component, preferred_row=row)

    def _handle_shape_changed(self, widget: QtWidgets.QWidget | None, roi_shape: str):
        row = self._row_for_table_widget(widget)
        if row is None:
            return
        self.change_roi_type(roi_shape, row)

    def _row_and_roi_for_table_widget(self, widget: QtWidgets.QWidget | None) -> tuple[int | None, pg.ROI | None]:
        row = self._row_for_table_widget(widget)
        if row is None or not 0 <= row < len(self.rois):
            return None, None
        return row, self.rois[row]

    def _handle_name_changed(self, widget: QtWidgets.QWidget | None, text: str):
        row, roi = self._row_and_roi_for_table_widget(widget)
        if roi is None:
            return
        self.set_roi_properties(
            roi,
            self._get_roi_base_color(roi),
            text,
            replot=True,
        )
        component_number = self.component_number_from_table_index(row)
        if component_number is not None:
            self._emit_label_for_component(component_number, preferred_row=row)

    def _component_label_text_from_row(self, row: int) -> str:
        name_widget = self.roi_table.cellWidget(row, self.widget_columns['Name'])
        if name_widget is None:
            return ""
        try:
            return str(name_widget.text())
        except Exception:
            return ""

    def component_display_text(self, component_number: int) -> str:
        """Combo-item text for a component: its number plus the user's name for it."""
        label = self._component_display_labels.get(component_number, "")
        default = f"Component {component_number + 1}"
        if label and label != default:
            return f"C{component_number + 1} · {label}"
        return default

    def _refresh_component_combo_texts(self, component_number: int):
        """Show the user-facing component name inside every row's component combo.

        Only the item TEXT changes — every lookup uses the combo's currentIndex,
        so renaming components never breaks the component mapping.
        """
        if not 0 <= component_number < self.max_component_slots:
            return
        text = self.component_display_text(component_number)
        col = self.widget_columns['Resonance']
        for row in range(self.roi_table.rowCount()):
            combo = self.roi_table.cellWidget(row, col)
            if isinstance(combo, QtWidgets.QComboBox) and component_number < combo.count():
                combo.setItemText(component_number, text)

    def _emit_label_for_component(self, component_number: int, preferred_row: int | None = None):
        candidate_rows = []
        if preferred_row is not None and 0 <= preferred_row < self.roi_table.rowCount():
            candidate_rows.append(preferred_row)
        candidate_rows.extend(
            row for row in range(self.roi_table.rowCount())
            if row != preferred_row and self.component_number_from_table_index(row) == component_number
        )

        for row in candidate_rows:
            if self.component_number_from_table_index(row) != component_number:
                continue
            text = self._component_label_text_from_row(row)
            self._component_display_labels[component_number] = text or f"Component {component_number + 1}"
            self._refresh_component_combo_texts(component_number)
            self.label_change_signal.emit(component_number, text or f"Component {component_number}")
            return

        self._component_display_labels.pop(component_number, None)
        self._refresh_component_combo_texts(component_number)
        self.label_change_signal.emit(component_number, f"Component {component_number}")

    def _emit_all_component_labels(self):
        seen_components = set()
        for row in range(self.roi_table.rowCount()):
            component_number = self.component_number_from_table_index(row)
            if component_number is None or component_number in seen_components:
                continue
            seen_components.add(component_number)
            self._emit_label_for_component(component_number, preferred_row=row)

    def _handle_remove_button_clicked(self, widget: QtWidgets.QWidget | None):
        _, roi = self._row_and_roi_for_table_widget(widget)
        if roi is None:
            return
        self.remove_roi(roi)

    def _handle_roi_update_widget_changed(self, widget: QtWidgets.QWidget | None):
        _, roi = self._row_and_roi_for_table_widget(widget)
        if roi is None:
            return
        self.update_roi(roi)

    def _handle_export_button_clicked(self, widget: QtWidgets.QWidget | None):
        _, roi = self._row_and_roi_for_table_widget(widget)
        if roi is None:
            return
        self.export_roi(roi)

    def _handle_subtract_toggled(self, widget: QtWidgets.QWidget | None, state: bool):
        _, roi = self._row_and_roi_for_table_widget(widget)
        if roi is None:
            return
        if state:
            self.subtract_background(roi)
        else:
            self.remove_subtraction(roi)

    def _handle_plot_toggled(self, widget: QtWidgets.QWidget | None, state: bool):
        _, roi = self._row_and_roi_for_table_widget(widget)
        if roi is None:
            return
        self.hide_roi(roi, state)

    def _handle_live_update_toggled(self, widget: QtWidgets.QWidget | None, state: bool):
        _, roi = self._row_and_roi_for_table_widget(widget)
        if roi is None:
            return
        self.connect_signals_to_roi(roi, state)

    def _handle_background_toggled(self, widget: QtWidgets.QWidget | None, state: bool):
        _, roi = self._row_and_roi_for_table_widget(widget)
        if roi is None:
            return
        self.sync_components(roi, state)

    def _on_roi_clicked(self, roi: pg.ROI, *_):
        if roi is self.active_roi:
            self._select_roi(None)
        else:
            self._select_roi(roi, ensure_image_visible=False, ensure_table_visible=True)

    def component_prompt(self) -> int | None:
        default_component_number = self._suggest_component_number()
        component_number, ok = QtWidgets.QInputDialog.getInt(
            None,
            "Component Number",
            "Enter the component number",
            default_component_number,
            1,
            self.max_component_slots,
            1,
        )
        if not ok:
            return None
        return component_number

    def add_roi(self, user_prompt=True):
        component_number = self.component_prompt() if user_prompt else self._suggest_component_number()
        if component_number is None:
            return

        # get the center position of the image view
        view_range = self.image_view.getView().viewRange()
        center = np.array(view_range)
        # average the x and y values to get the center
        center = np.mean(center, axis=1)

        # set roi size to 15% of the current view range
        roi_size = np.array([view_range[0][1] - view_range[0][0], view_range[1][1] - view_range[1][0]]) * 0.15

        # Assuming a RectROI for simplicity, adjust as needed for other ROI types
        roi = pg.RectROI(center - np.array(roi_size) / 2, roi_size, pen=(0, 9))
        roi_number = len(self.rois)
        color = self.color_manager.get_color_rgb(component_number-1) if self.color_manager else self.default_colors[
            roi_number % len(self.default_colors)]
        label = "ROI {}".format(roi_number + 1)
        self.set_roi_properties(roi, color, label)
        self.image_view.getView().addItem(roi)
        self.rois.append(roi)  # Add the ROI to the list
        # Generate a unique ID to identify the ROI
        roi_id = str(roi)
        self.roi_id_idx[roi_id] = len(self.rois) - 1
        cur_index = self.add_last_roi_to_table(new_roi_id=roi_id,
                                               component_number=component_number - 1)  # Update the table view
        self.connect_signals_to_roi(roi,
                                    on_region_change=self.roi_table.cellWidget(cur_index, self.widget_columns['Live Update']).isChecked())
        self.request_plot_avg_intensity(roi_id)
        self.new_roi_signal.emit(self.component_number_from_table_index(cur_index))


    # ------------------------------------
    # ROI Auto Suggestion Methods
    # ------------------------------------
    def add_rect_roi_from_bounds(
        self,
        component_number: int,
        pos: tuple[float, float],
        size: tuple[float, float],
        label_text: str | None = None,
        auto_suggested: bool = False,
        score: float | None = None,
    ) -> str:
        """
        Add a rectangular ROI to the image view based on specified position and size, with optional labeling and auto-suggestion metadata.
        """
        component_number = int(component_number)
        color = self.color_manager.get_color_rgb(component_number) if self.color_manager else self.default_colors[
            component_number % len(self.default_colors)
        ]
        roi = pg.RectROI(pos, size, pen=pg.mkPen(color), movable=True)
        label_text = label_text or f"ROI {len(self.rois) + 1}"
        self.set_roi_properties(roi, color, label_text)
        if auto_suggested:
            roi.is_auto_suggested = True
            roi.auto_suggestion_score = float(score if score is not None else 0.0)

        self.image_view.getView().addItem(roi)
        self.rois.append(roi)
        roi_id = str(roi)
        self.roi_id_idx[roi_id] = len(self.rois) - 1
        cur_index = self.add_last_roi_to_table(
            new_roi_id=roi_id,
            component_number=component_number,
            roi_name=label_text,
        )
        self.connect_signals_to_roi(
            roi,
            on_region_change=self.roi_table.cellWidget(cur_index, self.widget_columns['Live Update']).isChecked(),
        )
        self.request_plot_avg_intensity(roi_id)
        self.new_roi_signal.emit(self.component_number_from_table_index(cur_index))
        return roi_id

    def clear_auto_suggested_rois(self) -> int:
        """
        Remove all ROIs that were marked as auto-suggested and return the count of removed ROIs.
        """
        rois_to_remove = [roi for roi in list(self.rois) if getattr(roi, "is_auto_suggested", False)]
        for roi in rois_to_remove[::-1]:
            self.remove_roi(roi)
        return len(rois_to_remove)

    def _prompt_vca_settings(self):
        """Small dialog for the VCA seed extractor: number of endmembers, and
        whether to place real ROIs in the image. Returns (n_endmembers,
        place_rois, grow_mode, max_radius, use_legacy) or None if canceled.
        When use_legacy is True the caller hands off to the deprecated
        clustering-based suggester instead of running VCA."""
        n_bands = int(self.raw_data.shape[0])
        max_p = max(2, min(20, n_bands - 1))
        # Default to the currently selected component count (from the analysis
        # panel) when that getter is available; otherwise fall back to 4.
        default_p = min(4, max_p)
        count_getter = getattr(self, "vca_component_count_getter", None)
        if count_getter is not None:
            try:
                selected = int(count_getter())
                if selected >= 2:
                    default_p = min(max(2, selected), max_p)
            except Exception:
                pass

        dialog = QtWidgets.QDialog()
        dialog.setWindowTitle("Suggest spectra (VCA)")
        dialog.setModal(True)
        layout = QtWidgets.QVBoxLayout(dialog)

        form = QtWidgets.QFormLayout()
        spin = QtWidgets.QSpinBox()
        spin.setRange(2, max_p)
        spin.setValue(default_p)
        form.addRow("Number of endmember spectra:", spin)
        layout.addLayout(form)

        place_checkbox = QtWidgets.QCheckBox("Place ROIs in the image (grow a region around each VCA pixel)")
        place_checkbox.setChecked(True)
        place_checkbox.setToolTip(
            "For each endmember, anchor on the pixel VCA selected as that "
            "endmember and grow a rectangular ROI around it (out to the connected "
            "region that stays similar, see 'Grow region by' below). The ROI's "
            "mean spectrum becomes the seed. If the region degenerates to nothing, "
            "a dummy spectrum row is added instead.\n\n"
            "Uncheck to add the VCA spectra directly as dummy rows without placing "
            "ROIs."
        )
        layout.addWidget(place_checkbox)

        # When placing ROIs, each one is grown outward from the pixel VCA picked
        # as that endmember, expanding while pixels stay similar by this measure.
        score_form = QtWidgets.QFormLayout()
        score_combo = QtWidgets.QComboBox()
        score_combo.addItem("Cosine similarity to endmember spectrum", "cosine")
        score_combo.addItem("Least-squares abundance", "least_squares")
        score_combo.addItem("Selective score", "selective_score")
        score_combo.addItem("NNLS abundance", "nnls")
        score_combo.setCurrentIndex(0)  # cosine similarity: spectral-shape default
        score_combo.setToolTip(
            "The ROI is anchored on the pixel VCA selected for each endmember and "
            "grown to the connected region around it, stopping where this measure "
            "drops off:\n"
            "- Cosine similarity to the endmember spectrum (default): grows while "
            "neighboring spectra keep the same shape. Scale-invariant.\n"
            "- Least-squares / Selective score / NNLS abundance: grow on the "
            "corresponding abundance map instead (NNLS uses the analysis backend; "
            "slower on large images)."
        )
        score_form.addRow("Grow region by:", score_combo)
        layout.addLayout(score_form)

        # Maximum ROI half-size: caps how far the box may grow from the seed pixel.
        size_form = QtWidgets.QFormLayout()
        max_size_spin = QtWidgets.QSpinBox()
        max_size_spin.setRange(0, 200)
        max_size_spin.setValue(15)
        max_size_spin.setToolTip(
            "Maximum ROI half-size in pixels, measured from the endmember pixel.\n"
            "The box grows outward from that pixel (by the measure above) but never "
            "exceeds this half-size, so the largest possible box is (2 x value + 1) "
            "px per side, centered on the endmember pixel.\n\n"
            "0 = use only the single endmember pixel (no growth).\n"
            "Scale this to the size of your structures: larger for big homogeneous "
            "regions, smaller to keep tight ROIs on small features."
        )
        size_form.addRow("Max ROI half-size (px):", max_size_spin)
        layout.addLayout(size_form)

        # Escape hatch to the deprecated clustering-based suggester. When checked,
        # the VCA controls are irrelevant, so they are grayed out and OK simply
        # hands off to the existing "Suggest ROIs" flow (its own dialog).
        legacy_checkbox = QtWidgets.QCheckBox(
            "Use legacy clustering-based ROI suggestion instead (deprecated)"
        )
        legacy_checkbox.setChecked(False)
        legacy_checkbox.setToolTip(
            "Switch to the older spatial-clustering 'Suggest ROIs' method, which "
            "groups bright image regions instead of estimating spectra. VCA is "
            "generally more reliable; this is kept for purely spatial blob "
            "detection. Pressing OK with this checked opens the clustering dialog."
        )
        layout.addWidget(legacy_checkbox)

        # The grow measure and max size only matter when VCA actually places ROIs,
        # and none of the VCA controls matter when the legacy method is selected.
        def _sync_place_enabled():
            use_legacy = legacy_checkbox.isChecked()
            spin.setEnabled(not use_legacy)
            place_checkbox.setEnabled(not use_legacy)
            place_on = place_checkbox.isChecked() and not use_legacy
            score_combo.setEnabled(place_on)
            max_size_spin.setEnabled(place_on)
        place_checkbox.toggled.connect(_sync_place_enabled)
        legacy_checkbox.toggled.connect(_sync_place_enabled)
        _sync_place_enabled()

        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)

        if dialog.exec_() != QtWidgets.QDialog.Accepted:
            return None
        return (int(spin.value()), bool(place_checkbox.isChecked()),
                str(score_combo.currentData()), int(max_size_spin.value()),
                bool(legacy_checkbox.isChecked()))

    def suggest_spectra_vca(self):
        """Estimate pure component spectra (H seeds) from the data with Vertex
        Component Analysis.

        VCA returns endmember spectra only. By default, ("Place ROIs" checked) each
        endmember's spatial region is located by growing a box around the VCA pixel
        and a real rectangular ROI is placed there, so the ROI's own mean spectrum
        becomes the seed. If "Place ROIs" is unchecked, the endmember spectra are
        instead added directly as dummy ROI rows.
        """
        if self.raw_data is None or np.ndim(self.raw_data) < 3:
            QtWidgets.QMessageBox.information(None, "Suggest spectra (VCA)", "Load an image stack first.")
            return

        prompt = self._prompt_vca_settings()
        if prompt is None:
            return
        n_endmembers, place_rois, grow_mode, max_radius, use_legacy = prompt

        # The dialog can hand off to the deprecated clustering-based suggester,
        # which runs its own dialog and flow.
        if use_legacy:
            self.suggest_rois_from_image()
            return

        try:
            spectra, indices = extract_endmember_spectra(
                self.raw_data, int(n_endmembers), seed=0, clip_negative=True,
            )
        except Exception as exc:
            logger.exception("VCA endmember extraction failed.")
            QtWidgets.QMessageBox.warning(None, "Suggest spectra (VCA)", f"VCA failed:\n{exc}")
            return

        if not place_rois:
            # add only the spectra without actually locating them for the user in the data set
            for i in range(spectra.shape[0]):
                self.add_dummy_roi(
                    spectrum_data=spectra[i],
                    component_number=i + 1,
                    spectrum_name=f"VCA endmember {i + 1}",
                )
            logger.info("Added %d VCA endmember spectra as dummy ROI seeds.", spectra.shape[0])
            QtWidgets.QMessageBox.information(
                None,
                "Suggest spectra (VCA)",
                f"Added {spectra.shape[0]} VCA endmember spectra as dummy ROI rows "
                f"(components 1-{spectra.shape[0]}).\n\n"
                "Set the analysis component count to match, then run seeded NNMF or "
                "fixed-H NNLS. Inspect and remove any noisy endmember first.",
            )
            return

        n_roi, n_dummy = self._place_rois_from_vca_spectra(spectra, indices, grow_mode, max_radius)
        logger.info("VCA: placed %d image ROIs and %d dummy fallback seeds (grow=%s, max_radius=%d).",
                    n_roi, n_dummy, grow_mode, max_radius)
        message = (
            f"Extracted {spectra.shape[0]} endmember spectra and grew {n_roi} "
            f"ROI(s) around their VCA pixels (components 1-{spectra.shape[0]})."
        )
        if n_dummy:
            message += (
                f"\n\n{n_dummy} endmember(s) had a degenerate region, so a dummy "
                "spectrum row was added for them instead."
            )
        message += (
            "\n\nSet the analysis component count to match, check the ROI "
            "placements, then run seeded NNMF or fixed-H NNLS."
        )
        QtWidgets.QMessageBox.information(None, "Suggest spectra (VCA)", message)

    def _vca_abundance_maps(self, spectra: np.ndarray, score_mode: str) -> np.ndarray:
        """Build a per-endmember abundance/score map stack (k, Y, X) used to
        locate ROIs. Computed on ``raw_data`` so the coordinates match the
        displayed image exactly.

        score_mode:
          - ``least_squares``: unconstrained LS abundances ``pinv(E) @ X`` (fast).
          - ``selective_score``: target projection down-weighted by competitors.
          - ``nnls``: per-pixel non-negative least squares via the analysis
            backend (most selective); falls back to least squares if unavailable.
        """
        eps = 1e-8
        bands, height, width = self.raw_data.shape
        X = np.nan_to_num(self.raw_data.reshape(bands, -1).astype(np.float64),
                          nan=0.0, posinf=0.0, neginf=0.0)  # (bands, n_pixels)
        E = spectra.T.astype(np.float64)                    # (bands, k)
        k = spectra.shape[0]

        if score_mode == "selective_score":
            Xc = np.maximum(X, 0.0)                     # (bands, n_pixels), clip negatives to zero
            proj = np.maximum(E.T @ Xc, 0.0)               # (k, n_pixels)
            maps = np.empty_like(proj)
            # score each endmember by its projection down-weighted by the sum of the
            # other endmembers' projections, with an epsilon to prevent divide-by-zero.
            # pixels which are unique will winn
            for i in range(k):
                target = proj[i]
                competitor = (np.max(np.delete(proj, i, axis=0), axis=0)
                              if k > 1 else np.zeros_like(target))
                selectivity = target / (target + competitor + eps)
                maps[i] = target * selectivity
            maps = np.maximum(maps, 0.0)
        elif score_mode == "nnls":
            solver = getattr(self, "vca_nnls_solver", None)
            if solver is not None:
                try:
                    abundance = solver(X.T, E)             # (n_pixels, k)
                    maps = np.maximum(np.asarray(abundance).T, 0.0)
                except Exception:
                    logger.exception("VCA NNLS solver failed; using least squares.")
                    maps = np.maximum(np.linalg.pinv(E) @ X, 0.0)
            else:
                logger.info("No NNLS solver wired for VCA; using least squares.")
                # least_squares
                maps = np.maximum(np.linalg.pinv(E) @ X, 0.0)
        else:  # least_squares with non-negativity clip
            maps = np.maximum(np.linalg.pinv(E) @ X, 0.0)

        return maps.reshape(k, height, width)

    def _cosine_similarity_map(self, endmember: np.ndarray, X_norm: np.ndarray, shape: tuple[int, int]) -> np.ndarray:
        """Per-pixel cosine similarity between each pixel spectrum and one
        endmember. ``X_norm`` is the (bands, n_pixels) data with unit-norm
        columns; ``endmember`` is (bands,). Returns a (Y, X) map in [0, 1]."""
        eps = 1e-12
        e = np.asarray(endmember, dtype=np.float64)
        e = e / (np.linalg.norm(e) + eps)   # normalize the endmember to unit length
        sim = np.maximum(e @ X_norm, 0.0)
        return sim.reshape(shape)

    def _grow_region_around_pixel(self, sim_map: np.ndarray, seed_yx: tuple[int, int],
                                  threshold: float, max_radius: int) -> tuple[int, int, int, int] | None:
        """Grow the connected region of ``sim_map >= threshold`` that contains the
        seed pixel, then return its bounding box ``(y0, x0, height, width)`` capped
        to a ``±max_radius`` window centered on the seed.

        ``max_radius == 0`` returns just the single endmember pixel (1x1). The cap
        guarantees the box never exceeds ``(2*max_radius + 1)`` px per side, so
        broadly-similar spectra cannot grow it across the whole frame. Returns
        None for a degenerate seed (non-positive value)."""
        height, width = sim_map.shape
        sy, sx = int(seed_yx[0]), int(seed_yx[1])
        if not (0 <= sy < height and 0 <= sx < width):
            return None
        if float(sim_map[sy, sx]) <= 0.0:
            return None

        r = int(max_radius)
        if r <= 0:
            return (sy, sx, 1, 1)  # only the endmember pixel

        # Symmetric window around the seed: the box may not extend beyond it.
        wy0, wy1 = max(0, sy - r), min(height, sy + r + 1)
        wx0, wx1 = max(0, sx - r), min(width, sx + r + 1)

        mask = sim_map >= threshold
        if not mask[sy, sx]:
            mask = np.zeros_like(mask, dtype=bool)
            mask[sy, sx] = True

        # Keep only the connected blob that actually contains the seed pixel (so the
        # ROI stays anchored on the VCA vertex), then restrict it to the window.
        labels, _ = label(mask)
        component = labels == int(labels[sy, sx])
        component_in_window = np.zeros_like(component, dtype=bool)
        component_in_window[wy0:wy1, wx0:wx1] = component[wy0:wy1, wx0:wx1]

        ys, xs = np.where(component_in_window)
        if ys.size == 0:
            return (sy, sx, 1, 1)
        y0, y1 = int(ys.min()), int(ys.max()) + 1
        x0, x1 = int(xs.min()), int(xs.max()) + 1
        return (y0, x0, y1 - y0, x1 - x0)

    def _place_rois_from_vca_spectra(self, spectra: np.ndarray, indices: np.ndarray,
                                     grow_mode: str = "cosine", max_radius: int = 15) -> tuple[int, int]:
        """Anchor on each VCA endmember pixel and grow a rectangular ROI around it,
        expanding to the connected region that stays similar by ``grow_mode``
        (``cosine`` similarity to the endmember, or an ``least_squares`` /
        ``selective_score`` / ``nnls`` abundance map), capped to ``max_radius``
        pixels from the seed (``max_radius=0`` keeps only the endmember pixel).
        Falls back to a dummy spectrum row for a degenerate region.
        Returns (n_rois, n_dummies)."""
        bands, height, width = self.raw_data.shape

        # Precompute what each grow measure needs.
        score_maps = None
        X_norm = None
        if grow_mode == "cosine":
            X = np.nan_to_num(self.raw_data.reshape(bands, -1).astype(np.float64),
                              nan=0.0, posinf=0.0, neginf=0.0)
            X_norm = X / (np.linalg.norm(X, axis=0, keepdims=True) + 1e-12)
        else:
            score_maps = self._vca_abundance_maps(spectra, grow_mode)  # (k, Y, X)

        n_roi = 0
        n_dummy = 0
        for i in range(spectra.shape[0]):
            # Component numbering conventions differ between the two helpers:
            # add_rect_roi_from_bounds / _next_auto_roi_label take a 0-based index;
            # add_dummy_roi takes a 1-based number (it subtracts 1 internally).
            comp_idx = i           # 0-based
            comp_no = i + 1        # 1-based

            # The VCA pixel index is a flat row-major index over (Y, X).
            # we need the actual xy coordinates...
            seed_y, seed_x = divmod(int(indices[i]), width)

            if grow_mode == "cosine":
                sim_map = self._cosine_similarity_map(spectra[i], X_norm, (height, width))
                # Cosine is bounded and comparable across pixels: grow while the
                # spectral shape stays within a small angular margin of the seed.
                threshold = max(0.5, float(sim_map[seed_y, seed_x]) - 0.03)
            else:
                sim_map = score_maps[i]
                # Abundance magnitude varies, so grow relative to the seed value.
                threshold = float(sim_map[seed_y, seed_x]) * 0.85

            box = self._grow_region_around_pixel(sim_map, (seed_y, seed_x), threshold, max_radius)
            if box is not None:
                y0, x0, h, w = box
                self.add_rect_roi_from_bounds(
                    component_number=comp_idx,
                    pos=(x0, y0),
                    size=(w, h),
                    label_text=self._next_auto_roi_label(comp_idx),
                    auto_suggested=True,
                    score=float(sim_map[seed_y, seed_x]),
                )
                n_roi += 1
            else:
                # Degenerate region (seed value <= 0): keep the seed as a dummy row.
                self.add_dummy_roi(
                    spectrum_data=spectra[i],
                    component_number=comp_no,
                    spectrum_name=f"VCA endmember {comp_no}",
                )
                n_dummy += 1
        return n_roi, n_dummy

    def suggest_rois_from_image(self):
        if self.raw_data is None:
            QtWidgets.QMessageBox.information(None, "Suggest ROIs", "Load an image stack first.")
            return

        settings = self._prompt_auto_roi_settings()
        if settings is None:
            return

        removed = 0
        if settings.replace_previous_auto:
            removed = self.clear_auto_suggested_rois()

        occupied_mask = self._spatial_roi_mask(include_auto=True)

        # Stage 1 + 2: build response map(s) and extract spatial candidates.
        if settings.projection_mode.lower() == "multi-band scan":
            n_bands = max(2, int(settings.max_groups_per_component))
            raw_suggestions = self._extract_suggestions_multiband(settings, occupied_mask, n_bands)
        else:
            response_map = self._build_spatial_response_map(settings)
            if response_map is None or response_map.size == 0 or float(np.max(response_map)) <= 0:
                QtWidgets.QMessageBox.information(
                    None,
                    "Suggest ROIs",
                    "No usable image projection could be built from the current stack.",
                )
                return
            if occupied_mask.any():
                response_map = response_map.copy()
                response_map[occupied_mask] = 0.0
            raw_suggestions = self._extract_suggestions_from_response_map(response_map, settings)

        if not raw_suggestions:
            QtWidgets.QMessageBox.information(
                None,
                "Suggest ROIs",
                "No peak groups were found. Try lowering the threshold or the local-background sigma.",
            )
            return

        available_components = self._available_component_numbers()
        if not available_components:
            QtWidgets.QMessageBox.information(
                None,
                "Suggest ROIs",
                f"All {self.max_component_slots} component slots are already used. Remove or reassign ROIs first.",
            )
            return

        requested_groups = max(1, int(settings.max_groups_per_component))
        target_group_count = min(requested_groups, len(available_components))
        # Stage 3: merge spatial candidates whose mean spectra suggest the same
        # underlying component, then assign the surviving groups to free component
        # slots in descending score order.
        grouped_suggestions = self._group_suggestions_by_spectrum(
            raw_suggestions,
            settings,
            target_group_count=target_group_count,
            max_members_per_group=int(settings.max_rois_per_group),
        )

        # put the final ROIS in the ImageView
        created = []
        for component, grouped in zip(available_components[:len(grouped_suggestions)], grouped_suggestions):
            for suggestion in grouped:
                suggestion_out = AutoROISuggestion(
                    component=component,
                    y=suggestion.y,
                    x=suggestion.x,
                    height=suggestion.height,
                    width=suggestion.width,
                    score=suggestion.score,
                )
                created.append(suggestion_out)
                self.add_rect_roi_from_bounds(
                    component_number=component,
                    pos=(suggestion_out.x, suggestion_out.y),
                    size=(suggestion_out.width, suggestion_out.height),
                    label_text=self._next_auto_roi_label(component),
                    auto_suggested=True,
                    score=suggestion_out.score,
                )

        message_lines = [
            f"Detected {len(raw_suggestions)} candidate regions.",
            f"Merged them into {len(grouped_suggestions)} spectral groups.",
            f"Created {len(created)} ROI suggestions across {len(grouped_suggestions)} suggested components.",
        ]
        accepted_suggestions = sum(len(group) for group in grouped_suggestions)
        skipped_within_group = max(0, len(raw_suggestions) - accepted_suggestions)
        if skipped_within_group:
            message_lines.append(
                f"Left {skipped_within_group} extra candidate regions unused after spectral grouping and limit application."
            )
        if removed:
            message_lines.append(f"Removed {removed} previous auto ROI suggestions.")
        if requested_groups > len(grouped_suggestions):
            message_lines.append(
                f"Requested {requested_groups} spectral groups, but only {len(grouped_suggestions)} distinct populated groups were found."
            )
        if requested_groups > len(available_components):
            message_lines.append(
                f"{requested_groups - len(available_components)} requested spectral groups could not be assigned because only {len(available_components)} component slots were free."
            )
        QtWidgets.QMessageBox.information(None, "ROI suggestions created", "\n".join(message_lines))

    def _prompt_auto_roi_settings(self) -> AutoROISuggestionSettings | None:
        dialog = QtWidgets.QDialog()
        dialog.setWindowTitle("Suggest ROIs")
        dialog.setModal(True)

        layout = QtWidgets.QVBoxLayout(dialog)
        layout.setSpacing(10)

        hint = QtWidgets.QLabel(
            "Scans the image stack without any resonance input. "
            "It builds a 2D projection, enhances local peaks, groups bright regions, and adds one ROI per suggestion. "
            "Balanced stack scan normalizes each frame first so one dominant resonance does not hide weaker groups."
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)

        form = QtWidgets.QFormLayout()
        form.setLabelAlignment(QtCore.Qt.AlignRight)
        form.setHorizontalSpacing(10)
        form.setVerticalSpacing(8)

        def add_tooltip_row(label_text: str, widget: QtWidgets.QWidget, tooltip: str):
            label = QtWidgets.QLabel(label_text)
            label.setToolTip(tooltip)
            widget.setToolTip(tooltip)
            form.addRow(label, widget)

        projection_combo = QtWidgets.QComboBox()
        projection_combo.addItems(["Balanced stack scan", "Multi-band scan", "Average image", "Maximum projection", "Current frame"])
        projection_combo.setCurrentText(self.auto_roi_settings.projection_mode)
        projection_tooltip = (
            "Chooses how the image stack is collapsed into one 2D scan image. "
            "Balanced stack scan rescales each frame first so one dominant resonance does not hide weaker groups."
        )

        processed_check = QtWidgets.QCheckBox("Use processed image when available")
        processed_check.setChecked(bool(self.auto_roi_settings.use_processed_data and self.subtracted_data is not None))
        processed_check.setEnabled(self.subtracted_data is not None)
        processed_tooltip = (
            "Uses the processed or background-subtracted stack instead of the raw stack, if that processed data exists."
        )

        background_sigma_spin = QtWidgets.QDoubleSpinBox()
        background_sigma_spin.setRange(0.0, 100.0)
        background_sigma_spin.setDecimals(1)
        background_sigma_spin.setSingleStep(0.5)
        background_sigma_spin.setValue(float(self.auto_roi_settings.local_background_sigma))
        background_sigma_tooltip = (
            "Subtracts a blurred copy of the projection to emphasize local bright structures. "
            "Higher values remove broader background variation."
        )

        binning_combo = QtWidgets.QComboBox()
        for factor in (1, 2, 4, 8):
            binning_combo.addItem(str(factor), factor)
        binning_index = binning_combo.findData(int(self.auto_roi_settings.spatial_bin_factor))
        if binning_index >= 0:
            binning_combo.setCurrentIndex(binning_index)
        binning_tooltip = (
            "Downsamples the scan image before peak finding. "
            "Higher binning is faster and more robust to noise, but can miss very small regions."
        )

        smoothing_spin = QtWidgets.QDoubleSpinBox()
        smoothing_spin.setRange(0.0, 10.0)
        smoothing_spin.setDecimals(1)
        smoothing_spin.setSingleStep(0.2)
        smoothing_spin.setValue(float(self.auto_roi_settings.smoothing_sigma))
        smoothing_tooltip = (
            "Applies spatial smoothing before peak detection. "
            "Increase this to suppress pixel noise; decrease it to preserve sharper structures."
        )

        threshold_spin = QtWidgets.QDoubleSpinBox()
        threshold_spin.setRange(10.0, 95.0)
        threshold_spin.setDecimals(0)
        threshold_spin.setSingleStep(5.0)
        threshold_spin.setSuffix(" %")
        threshold_spin.setValue(float(self.auto_roi_settings.threshold_ratio * 100.0))
        threshold_tooltip = (
            "Controls how bright a candidate region must be relative to the response map. "
            "Lower values find more regions, including weaker ones."
        )

        min_area_spin = QtWidgets.QSpinBox()
        min_area_spin.setRange(1, 500)
        min_area_spin.setValue(int(self.auto_roi_settings.min_group_area))
        min_area_tooltip = (
            "Smallest connected bright region that is allowed to become a suggestion. "
            "Increase this to ignore tiny speckles."
        )

        min_diagonal_spin = QtWidgets.QSpinBox()
        min_diagonal_spin.setRange(0, 5000)
        min_diagonal_spin.setSingleStep(2)
        min_diagonal_spin.setSuffix(" px")
        min_diagonal_spin.setValue(int(self.auto_roi_settings.min_roi_diagonal_px))
        min_diagonal_tooltip = (
            "Minimum diagonal length of the final suggested ROI box in image pixels. "
            "Use this when you want the suggester to prefer larger structures and ignore small localized objects."
        )

        max_rois_spin = QtWidgets.QSpinBox()
        max_rois_spin.setRange(1, self.max_component_slots)
        max_rois_spin.setValue(int(self.auto_roi_settings.max_groups_per_component))

        max_per_group_spin = QtWidgets.QSpinBox()
        max_per_group_spin.setRange(1, 25)
        max_per_group_spin.setValue(int(self.auto_roi_settings.max_rois_per_group))
        max_per_group_tooltip = (
            "Limits how many separate spatial ROIs can be created inside one spectral group/component."
        )

        merge_spectra_check = QtWidgets.QCheckBox("Merge spectrally similar regions")
        merge_spectra_check.setChecked(bool(self.auto_roi_settings.merge_similar_spectra))
        merge_duplicates_tooltip = (
            "Keeps detection image-based, but merges regions whose mean spectra are nearly identical so they share one component."
        )

        # hierarchical_check is created here (before spectral_threshold_spin) so the threshold
        # enabled logic and the max-groups label can reference it immediately.
        hierarchical_check = QtWidgets.QCheckBox("Hierarchical clustering (recommended)")
        hierarchical_check.setChecked(bool(self.auto_roi_settings.use_hierarchical_grouping))
        hierarchical_check.setEnabled(merge_spectra_check.isChecked())
        merge_spectra_check.toggled.connect(hierarchical_check.setEnabled)
        hierarchical_tooltip = (
            "Uses Ward hierarchical clustering to force exactly the requested number of spectral groups. "
            "Strongly recommended when components share a dominant peak (e.g. lipid variants). "
            "Disable to use the original greedy cosine-threshold assignment instead."
        )

        spectral_threshold_spin = QtWidgets.QDoubleSpinBox()
        spectral_threshold_spin.setRange(70.0, 100.0)
        spectral_threshold_spin.setDecimals(0)
        spectral_threshold_spin.setSingleStep(1.0)
        spectral_threshold_spin.setSuffix(" %")
        spectral_threshold_spin.setValue(float(self.auto_roi_settings.spectral_similarity_threshold * 100.0))
        # Threshold is only active in greedy mode (hierarchical off) with merging on.
        def _update_threshold_enabled():
            spectral_threshold_spin.setEnabled(
                merge_spectra_check.isChecked() and not hierarchical_check.isChecked()
            )
        _update_threshold_enabled()
        merge_spectra_check.toggled.connect(lambda _: _update_threshold_enabled())
        hierarchical_check.toggled.connect(lambda _: _update_threshold_enabled())
        similarity_tooltip = (
            "Cosine similarity cutoff used only in greedy grouping mode (hierarchical off). "
            "Higher values merge fewer regions; lower values merge more aggressively. "
            "Has no effect when hierarchical clustering is enabled."
        )

        gradient_check = QtWidgets.QCheckBox("Use gradient fingerprint")
        gradient_check.setChecked(bool(self.auto_roi_settings.use_gradient_fingerprint))
        gradient_check.setEnabled(merge_spectra_check.isChecked())
        merge_spectra_check.toggled.connect(gradient_check.setEnabled)
        gradient_tooltip = (
            "Augments each spectrum with its derivative before comparing. "
            "This separates components that share a dominant peak but differ in secondary features or tails, "
            "at the cost of being more sensitive to noise."
        )

        replace_auto_check = QtWidgets.QCheckBox("Replace previous auto ROI suggestions")
        replace_auto_check.setChecked(bool(self.auto_roi_settings.replace_previous_auto))
        replace_auto_tooltip = (
            "If enabled, previously auto-generated ROI suggestions are removed before creating new ones."
        )

        add_tooltip_row("Projection:", projection_combo, projection_tooltip)
        add_tooltip_row("Processed data:", processed_check, processed_tooltip)
        add_tooltip_row("Local background sigma:", background_sigma_spin, background_sigma_tooltip)
        add_tooltip_row("Spatial binning:", binning_combo, binning_tooltip)
        add_tooltip_row("Peak smoothing:", smoothing_spin, smoothing_tooltip)
        add_tooltip_row("Peak threshold:", threshold_spin, threshold_tooltip)
        add_tooltip_row("Min group area:", min_area_spin, min_area_tooltip)
        add_tooltip_row("Min ROI diagonal:", min_diagonal_spin, min_diagonal_tooltip)

        # Max-groups label changes dynamically: "Exact groups (k):" in hierarchical mode,
        # "Max suggested groups:" in greedy mode.
        max_groups_tooltip = (
            "In hierarchical mode: the exact number of spectral clusters (k) to force from the candidate pool. "
            "In greedy mode: the maximum number of groups the algorithm may create."
        )
        max_groups_label = QtWidgets.QLabel(
            "Exact groups (k):" if hierarchical_check.isChecked() else "Max suggested groups:"
        )
        max_groups_label.setToolTip(max_groups_tooltip)
        max_rois_spin.setToolTip(max_groups_tooltip)
        hierarchical_check.toggled.connect(
            lambda checked: max_groups_label.setText("Exact groups (k):" if checked else "Max suggested groups:")
        )
        form.addRow(max_groups_label, max_rois_spin)

        add_tooltip_row("Max ROIs per group:", max_per_group_spin, max_per_group_tooltip)
        add_tooltip_row("Merge duplicates:", merge_spectra_check, merge_duplicates_tooltip)
        add_tooltip_row("Similarity threshold:", spectral_threshold_spin, similarity_tooltip)
        add_tooltip_row("Gradient fingerprint:", gradient_check, gradient_tooltip)
        add_tooltip_row("Grouping method:", hierarchical_check, hierarchical_tooltip)
        replace_auto_check.setToolTip(replace_auto_tooltip)
        layout.addLayout(form)
        layout.addWidget(replace_auto_check)

        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)

        if dialog.exec_() != QtWidgets.QDialog.Accepted:
            return None

        self.auto_roi_settings = AutoROISuggestionSettings(
            projection_mode=str(projection_combo.currentText()),
            use_processed_data=bool(processed_check.isChecked()),
            local_background_sigma=float(background_sigma_spin.value()),
            spatial_bin_factor=int(binning_combo.currentData()),
            smoothing_sigma=float(smoothing_spin.value()),
            threshold_ratio=float(threshold_spin.value()) / 100.0,
            peak_region_ratio=float(self.auto_roi_settings.peak_region_ratio),
            peak_window=int(self.auto_roi_settings.peak_window),
            min_group_area=int(min_area_spin.value()),
            min_roi_diagonal_px=int(min_diagonal_spin.value()),
            max_groups_per_component=int(max_rois_spin.value()),
            max_rois_per_group=int(max_per_group_spin.value()),
            candidate_pool_factor=int(self.auto_roi_settings.candidate_pool_factor),
            padding_px=int(self.auto_roi_settings.padding_px),
            merge_similar_spectra=bool(merge_spectra_check.isChecked()),
            spectral_similarity_threshold=float(spectral_threshold_spin.value()) / 100.0,
            spectral_smoothing_sigma=float(self.auto_roi_settings.spectral_smoothing_sigma),
            use_gradient_fingerprint=bool(gradient_check.isChecked()),
            use_hierarchical_grouping=bool(hierarchical_check.isChecked()),
            replace_previous_auto=bool(replace_auto_check.isChecked()),
        )
        return self.auto_roi_settings

    @staticmethod
    def _normalize_projection_response(
        projection: np.ndarray,
        background_sigma: float,
    ) -> np.ndarray:
        """
        Convert a 2D image into a dimensionless "response map" for ROI finding.

        The physical picture is: first remove the slow, broad background so only
        local contrast remains, then scale the result into a comparable 0..1 range.
        Downstream thresholds are therefore applied to "how unusually bright is this
        spot locally?" rather than to raw detector counts.
        """
        projection = np.asarray(projection, dtype=float)
        projection = np.nan_to_num(projection, nan=0.0, posinf=0.0, neginf=0.0)

        if background_sigma > 0:
            local_background = gaussian_filter(projection, sigma=float(background_sigma))
            projection = projection - local_background

        projection[projection < 0] = 0.0
        positive_values = projection[projection > 0]
        if positive_values.size == 0:
            return np.zeros_like(projection, dtype=np.float32)

        scale = float(np.percentile(positive_values, 99.5))
        if not np.isfinite(scale) or scale <= 0:
            scale = float(np.max(positive_values))
        if scale > 0:
            projection = np.clip(projection / scale, 0.0, 1.0)

        return projection.astype(np.float32, copy=False)

    @classmethod
    def _build_balanced_stack_projection(
        cls,
        stack: np.ndarray,
        background_sigma: float,
    ) -> np.ndarray:
        """
        Build a projection in which strong and weak spectral slices contribute more
        equally.

        In practical terms, each frame is normalized on its own before the strongest
        few responses are averaged per pixel.  This helps weak slice-specific
        structure survive when a plain average image would be dominated by only a
        few very bright resonances.
        """
        if stack.ndim == 2:
            return cls._normalize_projection_response(stack, background_sigma)

        frame_responses = [
            cls._normalize_projection_response(frame, background_sigma)
            for frame in stack
        ]
        if not frame_responses:
            return np.zeros(stack.shape[1:], dtype=np.float32)

        normalized_stack = np.stack(frame_responses, axis=0)
        # Weight each frame by its spatial variance: channels where certain pixels
        # are much brighter than the mean (bead resonances) contribute more than
        # flat background frames. This prevents one dominant resonance from hiding
        # weaker bead types that only appear in narrow spectral channels.
        spatial_vars = np.array([float(np.var(frame)) for frame in frame_responses])
        total_var = spatial_vars.sum()
        if total_var > 0:
            weights = (spatial_vars / total_var).astype(np.float32)
            projection = np.average(normalized_stack, axis=0, weights=weights)
        else:
            top_k = min(3, normalized_stack.shape[0])
            kth_index = max(0, normalized_stack.shape[0] - top_k)
            top_responses = np.partition(normalized_stack, kth_index, axis=0)[kth_index:, ...]
            projection = np.mean(top_responses, axis=0)
        return projection.astype(np.float32, copy=False)

    def _build_spatial_response_map(self, settings: AutoROISuggestionSettings) -> np.ndarray | None:
        """
        Collapse the full spectral stack into one 2D map that answers:
        "where in the field of view is there likely a localized object worth drawing
        an ROI around?"

        Different projection modes encode different physical assumptions.  Average
        image favors structures that stay bright across many slices, whereas
        balanced stack scan tries harder to rescue features that are prominent only
        in a smaller subset of slices.
        """
        stack = self.subtracted_data if settings.use_processed_data and self.subtracted_data is not None else self.raw_data
        if stack is None or not np.size(stack):
            return None

        stack = np.asarray(stack, dtype=float)
        if stack.ndim == 2:
            return self._normalize_projection_response(stack, background_sigma=float(settings.local_background_sigma))

        projection_mode = settings.projection_mode.lower()
        if projection_mode == "balanced stack scan":
            return self._build_balanced_stack_projection(
                stack,
                background_sigma=float(settings.local_background_sigma),
            )
        if projection_mode == "maximum projection":
            projection = np.max(stack, axis=0)
        elif projection_mode == "current frame":
            frame_index = int(np.clip(self.image_view.currentIndex, 0, stack.shape[0] - 1))
            projection = stack[frame_index, ...]
        else:
            projection = np.mean(stack, axis=0)

        return self._normalize_projection_response(
            projection,
            background_sigma=float(settings.local_background_sigma),
        )

    def _spatial_roi_mask(self, include_auto: bool = True) -> np.ndarray:
        """
        Return a boolean mask of the same height and width as the image, where pixels covered by any existing ROI are True.
        """
        if self.raw_data is None:
            return np.zeros((0, 0), dtype=bool)

        mask = np.zeros(self.raw_data.shape[1:], dtype=bool)
        for roi in self.rois:
            if isinstance(roi, DummyROI):
                continue
            if getattr(roi, "is_gaussian_model", False):
                continue
            if not include_auto and getattr(roi, "is_auto_suggested", False):
                continue
            pixels = self.get_pixels_in_roi(roi)
            mask[pixels[1].astype(int), pixels[0].astype(int)] = True
        return mask

    def _available_component_numbers(self) -> list[int]:
        """
        Return all 0-based indices that have an underlying ROI.
        """
        used_components = set()
        for row in range(self.roi_table.rowCount()):
            component = self.component_number_from_table_index(row)
            if component is not None:
                used_components.add(component)
        return [component for component in range(self.max_component_slots) if component not in used_components]

    def _suggest_component_number(self) -> int:
        available_components = self._available_component_numbers()
        if available_components:
            return available_components[0] + 1
        return self.max_component_slots

    def _group_suggestions_by_spectrum(
        self,
        suggestions: list[AutoROISuggestion],
        settings: AutoROISuggestionSettings,
        target_group_count: int | None = None,
        max_members_per_group: int | None = None,
    ) -> list[list[AutoROISuggestion]]:
        """
        Group spatially separate candidate boxes by spectral similarity.

        When use_hierarchical_grouping is enabled (default), Ward hierarchical
        clustering on gradient-augmented fingerprints is used to force exactly
        target_group_count clusters — this separates closely related components
        (e.g. mutant spectral variants sharing a dominant peak) that greedy
        cosine-threshold assignment would merge into one group.

        When disabled, falls back to the original greedy cosine-similarity approach.
        """
        if not suggestions:
            return []
        target_group_count = max(
            1,
            int(settings.max_groups_per_component if target_group_count is None else target_group_count),
        )
        max_members_per_group = max(
            1,
            int(settings.max_rois_per_group if max_members_per_group is None else max_members_per_group),
        )
        ranked_suggestions = sorted(suggestions, key=lambda suggestion: suggestion.score, reverse=True)

        if self.raw_data is None or not settings.merge_similar_spectra:
            return [[suggestion] for suggestion in ranked_suggestions[:target_group_count]]

        if settings.use_hierarchical_grouping:
            return self._group_suggestions_hierarchical(
                ranked_suggestions, settings, target_group_count, max_members_per_group
            )
        return self._group_suggestions_greedy(
            ranked_suggestions, settings, target_group_count, max_members_per_group
        )

    def _group_suggestions_hierarchical(
        self,
        ranked_suggestions: list[AutoROISuggestion],
        settings: AutoROISuggestionSettings,
        target_group_count: int,
        max_members_per_group: int,
    ) -> list[list[AutoROISuggestion]]:
        """
        Ward hierarchical clustering on spectral fingerprints.
        Forces exactly target_group_count clusters so that closely related
        components that share a dominant peak are still separated.
        """
        fingerprints, valid_suggestions = [], []
        orphans = []
        for suggestion in ranked_suggestions:
            spectrum = self._spectrum_for_bounds(suggestion)
            vector = self._normalize_spectrum_for_similarity(
                spectrum,
                sigma=float(settings.spectral_smoothing_sigma),
                use_gradient=bool(settings.use_gradient_fingerprint),
            )
            if vector is not None:
                fingerprints.append(vector)
                valid_suggestions.append(suggestion)
            else:
                orphans.append(suggestion)

        if not fingerprints:
            return [[s] for s in ranked_suggestions[:target_group_count]]

        k = min(target_group_count, len(fingerprints))
        fp_matrix = np.vstack(fingerprints)
        # Cosine distance matrix; clip to avoid tiny negative values from float arithmetic
        cos_sim = np.clip(fp_matrix @ fp_matrix.T, -1.0, 1.0)
        dist_matrix = np.clip(1.0 - cos_sim, 0.0, 2.0)
        # Symmetrise and extract condensed form for linkage
        dist_sym = (dist_matrix + dist_matrix.T) / 2.0
        n = len(fingerprints)
        condensed = dist_sym[np.triu_indices(n, k=1)]
        Z = linkage(condensed, method="ward")
        cluster_labels = fcluster(Z, k, criterion="maxclust")

        cluster_map: dict[int, list[AutoROISuggestion]] = {}
        for suggestion, label_id in zip(valid_suggestions, cluster_labels):
            cluster_map.setdefault(int(label_id), []).append(suggestion)

        # Assign orphans (no valid spectrum) to largest existing cluster
        if orphans and cluster_map:
            largest_key = max(cluster_map, key=lambda cid: len(cluster_map[cid]))
            cluster_map[largest_key].extend(orphans)

        # Sort clusters by best member score descending; cap members per group
        groups = sorted(cluster_map.values(), key=lambda g: max(s.score for s in g), reverse=True)
        return [
            sorted(g, key=lambda s: s.score, reverse=True)[:max_members_per_group]
            for g in groups
        ]

    def _group_suggestions_greedy(
        self,
        ranked_suggestions: list[AutoROISuggestion],
        settings: AutoROISuggestionSettings,
        target_group_count: int,
        max_members_per_group: int,
    ) -> list[list[AutoROISuggestion]]:
        """
        cosine-threshold grouping.

        All spectra that have cosine similarity above the threshold will be treated identically.
        """
        threshold = float(np.clip(settings.spectral_similarity_threshold, 0.0, 1.0))
        grouped: list[dict[str, object]] = []

        for suggestion in ranked_suggestions:
            spectrum = self._spectrum_for_bounds(suggestion)
            vector = self._normalize_spectrum_for_similarity(
                spectrum,
                sigma=float(settings.spectral_smoothing_sigma),
                use_gradient=bool(settings.use_gradient_fingerprint),
            )

            if vector is None:
                if len(grouped) < target_group_count:
                    grouped.append({"prototype": None, "vectors": [], "members": [suggestion]})
                continue

            best_index, best_similarity = None, -1.0
            for group_index, group in enumerate(grouped):
                prototype = group["prototype"]
                if prototype is None:
                    continue
                sim = float(np.dot(vector, prototype))
                if sim > best_similarity:
                    best_similarity, best_index = sim, group_index

            if best_index is not None and best_similarity >= threshold:
                group = grouped[best_index]
                if len(group["members"]) < max_members_per_group:
                    group["members"].append(suggestion)
                    group["vectors"].append(vector)
                    stacked = np.vstack(group["vectors"])
                    proto = np.mean(stacked, axis=0)
                    norm = np.linalg.norm(proto)
                    group["prototype"] = proto / norm if norm > 0 else proto
            elif len(grouped) < target_group_count:
                grouped.append({"prototype": vector, "vectors": [vector], "members": [suggestion]})

            if len(grouped) >= target_group_count and all(
                len(g["members"]) >= max_members_per_group for g in grouped
            ):
                break

        grouped.sort(key=lambda g: max(m.score for m in g["members"]), reverse=True)
        return [
            sorted(g["members"], key=lambda m: m.score, reverse=True)
            for g in grouped
        ]

    def _spectrum_for_bounds(self, suggestion: AutoROISuggestion) -> np.ndarray | None:
        if self.raw_data is None:
            return None

        y0 = max(0, int(np.floor(suggestion.y)))
        x0 = max(0, int(np.floor(suggestion.x)))
        y1 = min(self.raw_data.shape[1], int(np.ceil(suggestion.y + suggestion.height)))
        x1 = min(self.raw_data.shape[2], int(np.ceil(suggestion.x + suggestion.width)))
        if y1 <= y0 or x1 <= x0:
            return None

        block = self.raw_data[:, y0:y1, x0:x1]
        if block.size == 0:
            return None
        # Averaging over the candidate footprint suppresses single-pixel noise and
        # gives a representative spectrum of that spatial island.
        return np.mean(block, axis=(1, 2))

    @staticmethod
    def _normalize_spectrum_for_similarity(
        spectrum: np.ndarray | None,
        sigma: float = 0.0,
        use_gradient: bool = False,
    ) -> np.ndarray | None:
        if spectrum is None:
            return None

        vector = np.asarray(spectrum, dtype=float)
        if vector.ndim != 1 or vector.size == 0:
            return None

        vector = np.nan_to_num(vector, nan=0.0, posinf=0.0, neginf=0.0)
        if sigma > 0:
            vector = gaussian_filter1d(vector, sigma=float(sigma))

        # Remove a weak baseline before normalization so the comparison is driven by
        # spectral shape, not by a constant offset.
        baseline = float(np.percentile(vector, 10))
        vector = vector - baseline
        vector[vector < 0] = 0.0

        if use_gradient and vector.size >= 3:
            # Augment with the spectral gradient so that spectra sharing a dominant
            # peak (e.g. all beads at 2850 cm⁻¹) can still be separated by
            # secondary features and tail shapes. Each half is unit-normalised
            # independently so both contribute equally to the similarity score.
            grad = np.gradient(vector)
            norm_v = float(np.linalg.norm(vector))
            norm_g = float(np.linalg.norm(grad))
            v_part = vector / norm_v if norm_v > 0 else vector
            g_part = grad / norm_g if norm_g > 0 else grad
            combined = np.concatenate([v_part, g_part])
            norm = float(np.linalg.norm(combined))
            return combined / norm if norm > 0 else None

        norm = float(np.linalg.norm(vector))
        if norm <= 0:
            return None
        return vector / norm

    def _next_auto_roi_label(self, component: int) -> str:
        count = 0
        for row in range(self.roi_table.rowCount()):
            if self.component_number_from_table_index(row) != component:
                continue
            if getattr(self.rois[row], "is_auto_suggested", False):
                count += 1
        return f"Auto ROI C{component + 1}.{count + 1}"

    @staticmethod
    def _coarsen_image(image: np.ndarray, factor: int) -> np.ndarray:
        factor = max(1, int(factor))
        if factor == 1:
            return image.copy()

        height, width = image.shape
        coarse_height = height // factor
        coarse_width = width // factor
        if coarse_height == 0 or coarse_width == 0:
            return image.copy()

        cropped = image[: coarse_height * factor, : coarse_width * factor]
        return cropped.reshape(coarse_height, factor, coarse_width, factor).mean(axis=(1, 3))

    @staticmethod
    def _bbox_iou(first_box: tuple[int, int, int, int], second_box: tuple[int, int, int, int]) -> float:
        y0 = max(first_box[0], second_box[0])
        x0 = max(first_box[1], second_box[1])
        y1 = min(first_box[2], second_box[2])
        x1 = min(first_box[3], second_box[3])

        if y1 <= y0 or x1 <= x0:
            return 0.0

        intersection = float((y1 - y0) * (x1 - x0))
        first_area = float(max(0, first_box[2] - first_box[0]) * max(0, first_box[3] - first_box[1]))
        second_area = float(max(0, second_box[2] - second_box[0]) * max(0, second_box[3] - second_box[1]))
        union = first_area + second_area - intersection
        if union <= 0:
            return 0.0
        return intersection / union

    def _extract_suggestions_multiband(
        self,
        settings: AutoROISuggestionSettings,
        occupied_mask: np.ndarray,
        n_bands: int,
    ) -> list[AutoROISuggestion]:
        """
        Run spatial detection independently on N equal spectral sub-bands so that
        bead types whose resonance falls in a narrow wavenumber range cannot be
        suppressed by a brighter resonance elsewhere in the stack.

        Each band produces its own balanced projection and candidate list; the
        results are merged across bands with IoU deduplication so spatially
        overlapping boxes from different bands are collapsed to one suggestion.
        """
        stack = self.subtracted_data if settings.use_processed_data and self.subtracted_data is not None else self.raw_data
        if stack is None or stack.ndim < 3 or stack.shape[0] == 0:
            return []

        n_frames = stack.shape[0]
        band_size = max(1, n_frames // n_bands)
        # Each band is expected to contain at most ~2 distinct bead types
        band_settings = dc_replace(settings, max_groups_per_component=2)

        all_suggestions: list[AutoROISuggestion] = []
        seen_coarse_boxes: list[tuple[int, int, int, int]] = []
        factor = max(1, int(settings.spatial_bin_factor))

        for band_idx in range(n_bands):
            start = band_idx * band_size
            end = n_frames if band_idx == n_bands - 1 else start + band_size
            band_stack = stack[start:end].astype(float)
            if band_stack.shape[0] == 0:
                continue

            band_projection = self._build_balanced_stack_projection(
                band_stack,
                background_sigma=float(settings.local_background_sigma),
            )
            if band_projection is None or band_projection.size == 0 or float(np.max(band_projection)) <= 0:
                continue

            if occupied_mask.shape == band_projection.shape and occupied_mask.any():
                band_projection = band_projection.copy()
                band_projection[occupied_mask] = 0.0

            band_suggestions = self._extract_suggestions_from_response_map(band_projection, band_settings)

            for suggestion in band_suggestions:
                coarse_box = (
                    int(suggestion.y // factor),
                    int(suggestion.x // factor),
                    int((suggestion.y + suggestion.height) // factor),
                    int((suggestion.x + suggestion.width) // factor),
                )
                if not any(self._bbox_iou(coarse_box, seen) >= 0.45 for seen in seen_coarse_boxes):
                    seen_coarse_boxes.append(coarse_box)
                    all_suggestions.append(suggestion)

        all_suggestions.sort(key=lambda s: s.score, reverse=True)
        return all_suggestions

    @classmethod
    def _extract_suggestions_from_response_map(
        cls,
        response_map: np.ndarray,
        settings: AutoROISuggestionSettings,
    ) -> list[AutoROISuggestion]:
        """
        Turn the 2D response map into concrete ROI box proposals.

        The logic is intentionally multi-stage: coarsen and smooth the map, sweep
        through several thresholds, label connected bright regions, then place boxes
        around local maxima inside those regions.  Using several thresholds makes
        the method less brittle: strong compact peaks and weaker broader objects can
        both survive the first pass.
        """
        response_map = np.asarray(response_map, dtype=float)
        if response_map.size == 0:
            return []

        factor = max(1, int(settings.spatial_bin_factor))
        coarse_map = cls._coarsen_image(response_map, factor)   # apply binning if desired
        if coarse_map.size == 0:
            return []

        if settings.smoothing_sigma > 0:
            # Smooth on the coarse map because this is the scale on which candidate
            # boxes are proposed.  It reduces pixel noise without pretending to know
            # sub-pixel structure.
            coarse_map = gaussian_filter(coarse_map, sigma=float(settings.smoothing_sigma))
        coarse_map = np.nan_to_num(coarse_map, nan=0.0, posinf=0.0, neginf=0.0)
        coarse_map[coarse_map < 0] = 0.0

        positive_values = coarse_map[coarse_map > 0]
        if positive_values.size == 0:
            return []

        max_value = float(np.max(positive_values))
        if max_value <= 0:
            return []

        peak_window = max(3, int(settings.peak_window))
        if peak_window % 2 == 0:
            peak_window += 1
        local_maxima = coarse_map == maximum_filter(coarse_map, size=peak_window, mode="nearest")

        suggestions: list[AutoROISuggestion] = []
        seen_boxes: list[tuple[int, int, int, int]] = []
        min_group_area = max(1, int(settings.min_group_area))
        # define the upper limit of ROIs to look out for
        target_candidates = (
            max(1, int(settings.max_groups_per_component))
            * max(1, int(settings.max_rois_per_group))
            * max(2, int(settings.candidate_pool_factor))
        )
        # try to scale actual number by pool factor since later candidates may merge to the same group

        # define search levels relative to the global max to find also weaker resonances;
        # sweep down to 5 % of the max so bead types that are 4-5x dimmer than the dominant
        # one are still detected; the percentile floor drops in parallel so it does not
        # clamp the threshold above weak-signal regions.
        high_ratio = float(np.clip(settings.threshold_ratio, 0.05, 0.99))
        low_ratio = max(0.05, high_ratio * 0.12)
        threshold_ratios = np.linspace(high_ratio, low_ratio, num=8)
        percentile_levels = np.linspace(75.0, 15.0, num=8)

        for threshold_ratio, percentile_level in zip(threshold_ratios, percentile_levels):
            robust_floor = float(np.percentile(positive_values, percentile_level))
            threshold = max(max_value * float(threshold_ratio), robust_floor)
            candidate_mask = coarse_map >= threshold
            if not candidate_mask.any():
                continue

            # Connected-component labeling turns the thresholded response map into
            # separate candidate objects that can each host one or several peaks.
            labeled_regions, n_regions = label(candidate_mask)
            for region_index in range(1, n_regions + 1):
                # find bright blobs instead of just bright pixels
                region_mask = labeled_regions == region_index
                if int(region_mask.sum()) < min_group_area:
                    # skip regions where the is not enough pixels above threshold to even draw a box
                    continue

                peak_coords = np.argwhere(local_maxima & region_mask)
                if peak_coords.size == 0:
                    coords = np.argwhere(region_mask)
                    if coords.size == 0:
                        continue
                    peak_coords = np.array([coords[np.argmax(coarse_map[coords[:, 0], coords[:, 1]])]])

                peak_coords = sorted(
                    peak_coords.tolist(),
                    key=lambda coord: coarse_map[coord[0], coord[1]],
                    reverse=True,
                )

                local_boxes: list[tuple[int, int, int, int]] = []
                for peak_y, peak_x in peak_coords:
                    peak_value = float(coarse_map[peak_y, peak_x])
                    if peak_value <= 0:
                        continue

                    # Try to draw islands based on peaks with the scipy label method
                    # connect continuous regions to form a candidate
                    local_threshold = max(threshold, peak_value * float(settings.peak_region_ratio))
                    local_mask = region_mask & (coarse_map >= local_threshold)
                    local_labels, _ = label(local_mask)
                    label_value = int(local_labels[peak_y, peak_x]) if local_labels.size else 0
                    coords = np.argwhere(local_labels == label_value) if label_value > 0 else np.argwhere(region_mask)
                    if coords.size == 0:
                        # ignore
                        continue

                    y0, x0 = coords.min(axis=0)
                    y1, x1 = coords.max(axis=0) + 1
                    coarse_box = (int(y0), int(x0), int(y1), int(x1))
                    if any(cls._bbox_iou(coarse_box, other_box) >= 0.60 for other_box in local_boxes):
                        continue
                    if any(cls._bbox_iou(coarse_box, other_box) >= 0.45 for other_box in seen_boxes):
                        continue

                    # At this point the suggestion is purely spatial: "there is a
                    # localized bright object here."  The later spectral grouping
                    # step decides whether several such boxes should share one
                    # component label.
                    scaled_suggestion = cls._scale_suggestion_to_full_resolution(
                        AutoROISuggestion(
                            component=-1,
                            y=int(y0),
                            x=int(x0),
                            height=int(y1 - y0),
                            width=int(x1 - x0),
                            score=peak_value,
                        ),
                        full_shape=response_map.shape,
                        factor=factor,
                        padding_px=int(settings.padding_px),
                    )

                    # final check: is the ROI smaller than desired? If yes, continue searching
                    min_diagonal_px = max(0.0, float(settings.min_roi_diagonal_px))
                    if min_diagonal_px > 0:
                        diagonal_px = float(np.hypot(scaled_suggestion.width, scaled_suggestion.height))
                        if diagonal_px < min_diagonal_px:
                            continue

                    local_boxes.append(coarse_box)
                    seen_boxes.append(coarse_box)
                    suggestions.append(scaled_suggestion)

                    if len(suggestions) >= target_candidates:
                        break

                if len(suggestions) >= target_candidates:
                    break

            if len(suggestions) >= target_candidates:
                break

        suggestions.sort(key=lambda suggestion: suggestion.score, reverse=True)
        return suggestions[:target_candidates]

    @staticmethod
    def _scale_suggestion_to_full_resolution(
        suggestion: AutoROISuggestion,
        full_shape: tuple[int, int],
        factor: int,
        padding_px: int,
    ) -> AutoROISuggestion:
        factor = max(1, int(factor))
        padding_px = max(0, int(padding_px))

        y0 = max(0, suggestion.y * factor - padding_px)
        x0 = max(0, suggestion.x * factor - padding_px)
        y1 = min(full_shape[0], (suggestion.y + suggestion.height) * factor + padding_px)
        x1 = min(full_shape[1], (suggestion.x + suggestion.width) * factor + padding_px)

        return AutoROISuggestion(
            component=suggestion.component,
            y=int(y0),
            x=int(x0),
            height=max(1, int(y1 - y0)),
            width=max(1, int(x1 - x0)),
            score=float(suggestion.score),
        )


    def add_last_roi_to_table(self, new_roi_id=None, component_number=None, dummy: bool = False,
                              roi_name: str or None = None,
                              is_background: bool = False) -> int:
        """
        Loads the last added ROI from self.rois list and adds it to the table.
        Args:
            new_roi_id:

        Returns:

        """
        # Clear and update the table view with current ROI information
        new_row_idx = self.roi_table.rowCount()
        roi = self.rois[-1]
        self.roi_table.insertRow(new_row_idx)

        if roi_name is not None:
            roi.label = roi_name
            self.set_roi_properties(roi, self._get_roi_base_color(roi), roi_name)
        label_item = QtWidgets.QLineEdit(roi.label)
        base_name_style = (
            "QLineEdit {"
            " border: 2px solid transparent;"
            " background-color: transparent;"
            " padding: 0px 2px;"
            " }"
        )
        label_item.setStyleSheet(base_name_style)
        label_item.setProperty("roi_base_style", base_name_style)
        label_item.textChanged.connect(lambda text, widget=label_item: self._handle_name_changed(widget, text))
        # check for label item text changes
        # label_item.cellChanged.connect(lambda text, roi_item=roi: self.update_roi_plot(roi_item))
        color_button = ColorButton(self._get_roi_base_color(roi))
        color_button.color_changed.connect(lambda col, button=color_button: self._handle_color_button_changed(button, col))

        max_cmp_number = self.max_component_slots
        resonance_combobox = QtWidgets.QComboBox()
        resonance_combobox.addItems(self.component_display_text(i) for i in range(max_cmp_number))
        index = new_row_idx
        if component_number is not None:
            index = component_number
        resonance_combobox.setCurrentIndex(index % max_cmp_number)
        resonance_combobox.setProperty("last_component_number", index % max_cmp_number)
        resonance_combobox.currentIndexChanged.connect(lambda idx, combo=resonance_combobox: self._handle_component_changed(combo))
        remove_button = QtWidgets.QPushButton("Remove")
        remove_button.clicked.connect(lambda state, button=remove_button: self._handle_remove_button_clicked(button))

        show_button = QtWidgets.QToolButton()
        show_button.setIcon(theme.icon('mdi.crosshairs-gps'))
        show_button.setToolTip("Center the image view on this ROI.")
        show_button.clicked.connect(lambda state, button=show_button: self._show_roi_for_table_widget(button))

        smooth_spinbox = QtWidgets.QDoubleSpinBox()
        smooth_spinbox.setValue(0)
        smooth_spinbox.setRange(0, 100)
        smooth_spinbox.setSingleStep(.5)
        smooth_spinbox.valueChanged.connect(lambda value, widget=smooth_spinbox: self._handle_roi_update_widget_changed(widget))

        export_button = QtWidgets.QPushButton("Export")
        export_button.clicked.connect(lambda state, button=export_button: self._handle_export_button_clicked(button))

        type_item = QtWidgets.QComboBox()
        type_item.addItems(["LineROI", "RectROI", "EllipseROI", "RotatableRectROI"])
        type_item.setCurrentText("LineROI" if isinstance(roi, pg.LineROI) else "RectROI")
        type_item.setMinimumContentsLength(len("RotatableRectROI"))
        type_item.setSizeAdjustPolicy(QtWidgets.QComboBox.AdjustToMinimumContentsLengthWithIcon)
        type_item.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Preferred)

        subtract_button = QtWidgets.QCheckBox()
        subtract_button.setChecked(False)
        subtract_button.clicked.connect(lambda state, widget=subtract_button: self._handle_subtract_toggled(widget, state))

        # Create a checkbox for the "Plot" column
        plot_checkbox = QtWidgets.QCheckBox()
        plot_checkbox.setChecked(True)
        plot_checkbox.stateChanged.connect(lambda state, widget=plot_checkbox: self._handle_plot_toggled(widget, state))

        update_checkbox = QtWidgets.QCheckBox()
        update_checkbox.setChecked(True)
        # only emit the roi_changed signal on region change finish or on region change depending on the checkbox state
        update_checkbox.stateChanged.connect(lambda state, widget=update_checkbox: self._handle_live_update_toggled(widget, state))

        background_checkbox = QtWidgets.QCheckBox()
        background_checkbox.stateChanged.connect(lambda state, widget=background_checkbox: self._handle_background_toggled(widget, state))
        background_checkbox.setChecked(is_background)

        scale_spinbox = QtWidgets.QDoubleSpinBox()
        scale_spinbox.setValue(1)
        scale_spinbox.setRange(1e-2, 1e6)
        scale_spinbox.setSingleStep(1)
        scale_spinbox.valueChanged.connect(lambda value, widget=scale_spinbox: self._handle_roi_update_widget_changed(widget))

        offset_spinbox = QtWidgets.QDoubleSpinBox()
        offset_spinbox.setValue(0)
        offset_spinbox.setRange(-max_dtype_val, max_dtype_val)
        offset_spinbox.setSingleStep(500)
        offset_spinbox.valueChanged.connect(lambda value, widget=offset_spinbox: self._handle_roi_update_widget_changed(widget))

        row_roi_id = new_roi_id if new_roi_id is not None else str(roi)
        self.roi_table.setCellWidget(new_row_idx, 0, label_item)
        self._register_table_selection_widget(label_item, roi_id=row_roi_id)
        roi_table_items = [color_button, resonance_combobox, background_checkbox, subtract_button, scale_spinbox, offset_spinbox,
                           smooth_spinbox, export_button, type_item, update_checkbox, plot_checkbox, show_button, remove_button]
        for col, item in enumerate(roi_table_items):
            self.roi_table.setCellWidget(new_row_idx, col + 1, item)
            self._register_table_selection_widget(item, roi_id=row_roi_id)
        # adjust cell widths to contents
        logger.debug(roi)
        type_item.currentTextChanged.connect(lambda shape, combo=type_item: self._handle_shape_changed(combo, shape))
        type_item.setEnabled(not dummy)
        has_fixed_w = hasattr(roi, "fixed_W")
        show_button.setEnabled((not dummy) or has_fixed_w)
        # Modify show button icon depending on ROI type (dummys from other results have special treatment)
        if has_fixed_w:
            show_button.setIcon(theme.icon('mdi.image-outline'))
            show_button.setToolTip("Show the stored W seed image for this row.")
        if not getattr(roi, "seed_H_enabled", True):
            plot_checkbox.setChecked(False)
            plot_checkbox.setEnabled(False)
            plot_checkbox.setToolTip("This row carries only a W seed and does not plot an H spectrum.")

        state = False
        # set checked state based on the component number
        _, idx = self.is_component_defined(component_number, return_index=True)
        if idx is not None:
            state = self.roi_table.cellWidget(idx, self.widget_columns['Background']).isChecked()
        background_checkbox.setChecked(state)

        self._refresh_roi_table_layout()
        if component_number is not None:
            self._emit_label_for_component(int(component_number), preferred_row=new_row_idx)
        return new_row_idx

    from hs_mosaic.widgets.spectrum_loader import SpectrumLoader
    # make sure DummyROI is imported as well
    # from contents.some_module import DummyROI

    def _build_gaussian_model_spectrum(
        self,
        peaks: list[tuple[float, float, float]],
    ) -> np.ndarray:
        """
        Sum of all Gaussian peaks in 'peaks' on self.wavenumbers.
        peaks: list of (center, hwhm, amp).
        """
        if self.wavenumbers is None:
            return np.zeros(1, dtype=float)

        model = np.zeros_like(self.wavenumbers, dtype=float)
        for center, hwhm, amp in peaks:
            model += self._gaussian_curve(center, hwhm, amp)
        return model

    def _gaussian_curve(self, center: float, hwhm: float, amp: float, remove_zeros=True) -> np.ndarray:
        """
        Half-width-at-half-max Gaussian.
        """
        sigma = hwhm / np.sqrt(2 * np.log(2.0))
        g = np.exp(-((self.wavenumbers - center) ** 2) / (2.0 * sigma ** 2))
        curve = amp * g
        if remove_zeros:
            curve[curve == 0] += np.finfo(float).eps
        return amp * g

    def update_gaussian_models_from_spectral_info(
            self, gaussian_specs: dict[int, list[tuple[float, float, float]]]
    ):
        """
        Main entry point called by AnalysisManager.

        - Parses spectral_info_list from the resonance table.
        - Extracts Gaussian settings (Use Gaussian == True).
        - For each component:
            * computes the model spectrum (sum of Gaussians),
            * creates/updates a Gaussian dummy ROI row,
            * makes sure the curves are plotted.

        Parameters
        ----------
        gaussian_specs : dict[int, list[tuple[float, float, float]]]
            Pre-parsed Gaussian specs by component.
        """
        self.gaussian_specs_by_component = gaussian_specs

        comps_updated = set(gaussian_specs.keys())
        # 2) For each component: compute model spectrum & create/update dummy ROI
        for comp_idx, peaks in gaussian_specs.items():
            logger.info(f"Building Gaussian model for component {comp_idx} with {len(peaks)} peaks")
            model_spectrum = self._build_gaussian_model_spectrum(peaks)
            self._create_or_update_gaussian_dummy_roi(comp_idx, model_spectrum)

        # 3) Remove any Gaussian dummy ROIs for components no longer using Gaussian models
        existing_dummy_comps = self._existing_dummy_gaussian_rois()
        for comp_idx in existing_dummy_comps:
            if comp_idx not in comps_updated:
                self._remove_gaussian_dummy_roi(comp_idx)

    def _remove_gaussian_dummy_roi(self, component: int):
        """
        Remove the Gaussian dummy ROI for 'component', if it exists.
        """
        row = self.find_gaussian_dummy_row_for_component(component)
        if row is not None:
            logger.info(f"Removing Gaussian dummy ROI for component {component}")
            roi = self.rois[row]
            self.remove_roi(roi)

    def _existing_dummy_gaussian_rois(self) -> list[int]:
        """
        Return a list of component indices that have Gaussian dummy ROIs.
        """
        components = []
        for row in range(self.roi_table.rowCount()):
            if self.is_gaussian_dummy_row(row):
                comp_idx = self.component_number_from_table_index(row)
                if comp_idx is not None:
                    components.append(comp_idx)
        return components

    def _create_or_update_gaussian_dummy_roi(self, component: int, spectrum: np.ndarray):
        """
        Ensure there is exactly one Gaussian dummy ROI for 'component'.

        - If it already exists, update its spectrum.
        - If not, create it, add full table row + widgets (like other ROIs),
          but only name and color remain editable.
        """
        # 1) Update existing Gaussian dummy ROI if present
        row = self.find_gaussian_dummy_row_for_component(component)
        if row is not None:
            logger.info(f"Dummy ROI for component {component} exists, updating spectrum")
            roi: DummyROI = self.rois[row]
            # get the roi
            roi.update_spectrum(spectrum)
            self.update_roi_plot(roi)
            logger.info(f"Updated Gaussian dummy ROI for component {component} with new spectrum length {len(spectrum)}")
            return

        logger.info(f"Creating new Gaussian dummy ROI for component {component}")
        # 2) Create a new DummyROI, similar to prepare_roi_from_external_spectrum
        roi = DummyROI('', spectrum)
        roi.pen = pg.mkPen(self.color_manager.get_color_rgb(component) if self.color_manager else self.default_colors[
                           component % len(self.default_colors)])
        roi.is_gaussian_model = True

        self.rois.append(roi)
        roi_id = str(roi)
        self.roi_id_idx[roi_id] = len(self.rois) - 1

        row = self.add_last_roi_to_table(new_roi_id=roi_id, component_number=component, dummy=True,
                                         roi_name=f"Component {component + 1} (Gaussian model)")

        self.request_plot_avg_intensity(roi_id)
        self.new_roi_signal.emit(self.component_number_from_table_index(row))

        # 3) Lock everything except name + color
        self._lock_gaussian_row_widgets(row)

    def is_gaussian_dummy_row(self, row: int) -> bool:
        """
        Returns True if this row corresponds to a Gaussian dummy ROI.
        """
        if row >= len(self.rois):
            return False
        roi = self.rois[row]
        return getattr(roi, "is_gaussian_model", False)

    def find_gaussian_dummy_row_for_component(self, component: int) -> int | None:
        """
        Return the row index of the Gaussian dummy ROI for this component,
        or None if none exists. Ignores normal/user ROIs.
        """
        for row in range(self.roi_table.rowCount()):
            comp_idx = self.component_number_from_table_index(row)
            if comp_idx != component:
                continue
            if self.is_gaussian_dummy_row(row):
                return row
        return None

    def _lock_gaussian_row_widgets(self, row: int):
        """
        For the Gaussian dummy row:
        - Only allow editing the name and color.
        - Disable all other widgets (component selector, background, etc.).
        """
        name_col = self.widget_columns.get('Name', None)
        color_col = self.widget_columns.get('Color', None)
        plot_col = self.widget_columns.get('Plot', None)

        for col in range(self.roi_table.columnCount()):
            keep_editable = (col == name_col or col == color_col or col == plot_col)
            if keep_editable:
                continue

            w = self.roi_table.cellWidget(row, col)
            if w is not None:
                w.setEnabled(False)

            item = self.roi_table.item(row, col)
            if item is not None:
                item.setFlags(QtCore.Qt.ItemIsEnabled | QtCore.Qt.ItemIsSelectable)

    def load_spectra(self):
        file_name, _ = QtWidgets.QFileDialog.getOpenFileName(None, "Load spectrum", "",
                                                             "Spectrum Files (*.txt *.asc *.csv)")
        if not file_name:
            return  # Cancelled
        self.import_spectrum_file(file_name)

    def import_spectrum_file(self, file_name: str) -> bool:
        """Add the spectra in a .csv / .txt / .asc file as seed rows.

        Used by Import > Spectra from file and by spectrum files dropped on the
        ROI manager. The spectra are put on the image's spectral axis (see
        ``SpectrumLoader``): matched to the channels on an axis of channel
        labels or indices, interpolated on an axis of spectral positions
        (calculated, or custom numbers). When the channels can only be
        taken in file order, the user is warned. Each spectrum becomes one
        row, after asking for its component. Returns True if a row was added.
        """
        spec_loader = SpectrumLoader(target_wavenumbers=self.wavenumbers, target_labels=self.axis_labels,
                                     discrete_axis=self.spectral_axis_is_discrete)
        try:
            spec_loader.load_spectrum(file_name)
        except Exception as exc:
            if isinstance(exc, (OSError, ValueError)):
                logger.warning("Failed to load spectrum file %s: %s", file_name, exc)
            else:
                logger.exception("Failed to load spectrum file %s", file_name)
            QtWidgets.QMessageBox.warning(
                None,
                "Spectrum Load Failed",
                f"Could not load spectrum file:\n{os.path.normpath(file_name)}\n\n{exc}",
            )
            return False

        # check if more than one spectrum is loaded
        if len(spec_loader.target_spectra) == 0:
            logger.warning("No spectra loaded from file.")
            return False
        self._warn_if_matched_by_channel_order(spec_loader, os.path.basename(file_name))
        if len(spec_loader.target_spectra) > 1:
            # inform user in dialog
            QtWidgets.QMessageBox.information(None, "Multiple Spectra Loaded",
                                                f"{len(spec_loader.target_spectra)} spectra loaded from file.\n"
                                                f"Please define the component number for each spectrum.")

        # Iterate over the loaded spectra and create an ROI for each one
        added = False
        for i in range(len(spec_loader.target_spectra)):
            component_number = self.component_prompt()
            if component_number is None:
                break

            # Call the preparation function, passing the specific index 'i'
            self.prepare_roi_from_external_spectrum(spec_loader, component_number, index=i)
            added = True
        return added

    def _warn_if_matched_by_channel_order(self, spec_loader: SpectrumLoader, source_name: str) -> None:
        """Warn when nothing in the file confirmed which channel each value belongs to.

        That is the case when the rows were placed by channel number on a
        labels-only axis ("by_index") or in file order ("by_position").
        """
        if spec_loader.mapping not in UNCONFIRMED_MAPPINGS:
            return
        n_channels = len(spec_loader.target_spectra[0])
        first = self.axis_labels[0] if self.axis_labels and len(self.axis_labels) == n_channels else "channel 1"
        logger.warning("%s matched to the image channels without labels or values (%s): %s",
                       source_name, spec_loader.mapping, spec_loader.position_note)
        if spec_loader.mapping == "by_index":
            title = "Spectrum Matched by Channel Number"
            how = (f"Each row went to the image channel with its number: 0 to the first channel ({first}), "
                   f"1 to the second, and so on for all {n_channels} channels.")
            check = "Check that the file's channel numbers count the channels in the same order as the image."
        else:
            title = "Spectrum Matched by Channel Order"
            how = (f"The file's first row went to the image's first channel ({first}), the second row to "
                   f"the second channel, and so on for all {n_channels} channels.")
            check = "Check that the file lists the channels in the same order as the image."
        QtWidgets.QMessageBox.warning(
            None,
            title,
            f"{source_name}: {spec_loader.position_note}.\n\nThe values were not interpolated. {how}\n\n{check}",
        )

    def prepare_roi_from_external_spectrum(self, spec_loader: SpectrumLoader, component_number: int, index: int):
        spectrum_data = spec_loader.target_spectra[index]
        spectrum_name = spec_loader.names[index]

        roi_id = self.add_dummy_roi(spectrum_data, component_number, spectrum_name)
        # This line stores the loader object. Since the loader now contains ALL spectra,
        # this mapping is technically complex, but follows your original intent to store the loader object.
        self.spectrum_loaders[roi_id] = (spec_loader, index)

    def add_dummy_roi(self, spectrum_data: np.ndarray, component_number: int, spectrum_name: str = "",
                      is_background:bool = False,
                      fixed_W: np.ndarray = None,
                      seed_H_enabled: bool = True,
                      result_seed_dummy: bool = False) -> str:
        """
        Add a DummyROI with the given spectrum data and properties. Pretends to be a loaded ROI with a spectrum.
        Parameters
        ----------
        spectrum_data: np.ndarray
            The spectrum data to associate with the DummyROI.
        component_number: int
            The component number in 1-based indexing for color selection and table entry.
        spectrum_name: str
            The name to assign to the DummyROI.
        is_background:
            Whether this ROI is marked as background in the table.
        fixed_W: np.ndarray, optional
            If provided, assigns fixed W values to the DummyROI. These will be passed with the ROI.
        seed_H_enabled: bool
            Whether this DummyROI should be considered as an H seed for reconstruction.
        result_seed_dummy: bool
            Whether this DummyROI is created from promoted NNMF results. This flag is used to identify
            and remove these rows later when new results are promoted.
        Returns
        -------
        str
            The unique ID of the created DummyROI object.
        """
        roi = DummyROI(spectrum_name, spectrum_data)
        roi.seed_H_enabled = bool(seed_H_enabled)
        roi.is_result_seed_dummy = bool(result_seed_dummy)

        # Calculate pen color (component_number - 1 converts 1-based index to 0-based for color list)
        comp_idx = component_number - 1
        roi.pen = pg.mkPen(self.color_manager.get_color_rgb(comp_idx) if self.color_manager else self.default_colors[
                           comp_idx % len(self.default_colors)])

        self.rois.append(roi)
        # Generate a unique ID to identify the ROI
        roi_id = str(roi)
        self.roi_id_idx[roi_id] = len(self.rois) - 1

        if fixed_W is not None:
            # W components directly assigned to the DummyROI, will be removed when the ROI is deleted
            self.add_W_to_roi(roi, fixed_W)

        cur_index = self.add_last_roi_to_table(new_roi_id=roi_id, component_number=comp_idx, dummy=True,
                                               roi_name=spectrum_name,
                                               is_background=is_background)  # Use the loaded name
        if not seed_H_enabled:
            # Rows created disabled (preset restore, result-import W rows) must
            # look disabled, same as rows disabled later.
            self._style_row_seed_state(cur_index, False)
        self.request_plot_avg_intensity(roi_id)
        self.new_roi_signal.emit(self.component_number_from_table_index(cur_index))
        return roi_id

    def import_dropped_files(self, paths: list[str]) -> None:
        """Import files dropped on the ROI manager, in drop order.

        Spectrum files go through ``import_spectrum_file`` and .preset files
        through ``import_lut_preset_file``, as with the Import menu. Runs
        deferred (after the drop returned), so it checks the busy state again.
        """
        for path in paths:
            if self.file_drop_blocked():
                logger.warning("Dropped file %s not imported: seed building or analysis in progress.", path)
                return
            if os.path.splitext(path)[1].lower() in LUT_PRESET_EXTENSIONS:
                self.import_lut_preset_file(path)
            else:
                self.import_spectrum_file(path)

    def load_presets(self):
        fpath, _ = QtWidgets.QFileDialog.getOpenFileName(None, "Load presets", "", "Preset Files (*.preset)")
        if not fpath:
            return
        self.import_lut_preset_file(fpath)

    def import_lut_preset_file(self, fpath: str) -> None:
        """Apply a result-viewer .preset file (LUTs, optionally its spectra as rows)."""
        try:
            colormap_colors, histogram_states, wavenumbers, seeds = ci.load_from_presets(fpath)
            if colormap_colors is None:
                raise ValueError("The file has no colormap_colors entry.")
        except Exception as exc:
            logger.warning("Failed to read LUT preset %s: %s", fpath, exc)
            QtWidgets.QMessageBox.warning(
                None,
                "Preset Load Failed",
                f"Could not read the preset file:\n{os.path.normpath(fpath)}\n\n{exc}",
            )
            return

        fname = os.path.splitext(os.path.basename(fpath))[0]

        mode_box = QtWidgets.QMessageBox()
        mode_box.setWindowTitle("Load LUT Preset")
        mode_box.setText("How should the preset be applied?")
        mode_box.setInformativeText(
            "You can import the saved spectra as dummy ROIs or only apply the LUT/histogram settings "
            "to the existing components."
        )
        load_lut_only_button = mode_box.addButton("LUTs Only", QtWidgets.QMessageBox.ActionRole)
        load_lut_and_rois_button = mode_box.addButton("LUTs + ROIs", QtWidgets.QMessageBox.ActionRole)
        cancel_button = mode_box.addButton(QtWidgets.QMessageBox.Cancel)
        mode_box.setDefaultButton(load_lut_only_button)
        mode_box.exec_()

        clicked = mode_box.clickedButton()
        if clicked == cancel_button or clicked is None:
            return

        # load_from_presets returns np.array(None) when the file has no seeds line
        seeds = [] if seeds is None or np.ndim(seeds) == 0 else seeds
        spectrum_loader = None
        if clicked == load_lut_and_rois_button and len(seeds) > 0:
            # Put the spectra on this image's axis before anything changes, so a
            # preset from another axis/unit can't delete the existing ROIs and
            # then fail.
            try:
                # 1. Initialize the SpectrumLoader ONCE
                spectrum_loader = SpectrumLoader(self.wavenumbers, target_labels=self.axis_labels,
                                                 discrete_axis=self.spectral_axis_is_discrete)
                spectrum_loader.wavenumbers = np.array(wavenumbers, dtype=float)

                # 2. Populate the SpectrumLoader's internal lists (spectra and names)
                for idx, seed in enumerate(seeds):
                    spectrum_loader.spectra.append(np.array(seed, dtype=float))
                    spectrum_loader.names.append(f"{fname} H{idx}")

                # 3. Process all spectra (interpolation/cutting) simultaneously.
                spectrum_loader.prepare_spectrum()
                # before the delete-ROIs question, so the user knows before deciding
                self._warn_if_matched_by_channel_order(spectrum_loader, os.path.basename(fpath))
            except Exception as exc:
                logger.warning("Spectra of preset %s not imported: %s", fpath, exc)
                QtWidgets.QMessageBox.warning(
                    None,
                    "Preset Spectra Not Imported",
                    f"The spectra in {os.path.basename(fpath)} could not be put on this image's "
                    f"spectral axis:\n\n{exc}\n\nOnly the LUTs are applied.",
                )
                spectrum_loader = None

        preset_components = list(range(len(colormap_colors)))
        for idx, color in enumerate(colormap_colors):
            self._set_component_color(idx, QColor(*color), emit_signal=False)

        if spectrum_loader is not None:
            # Check if ROIs exist and ask user to delete them before importing new spectra.
            if len(self.rois) > 0:
                reply = QtWidgets.QMessageBox.question(
                    None,
                    'Delete all ROIs?',
                    'Do you want to delete all previous ROIs before importing the preset spectra?',
                    QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
                    QtWidgets.QMessageBox.No,
                )
                if reply == QtWidgets.QMessageBox.Yes:
                    # We must iterate over a copy of the list because remove_roi modifies self.rois
                    for roi in self.rois.copy():
                        self.remove_roi(roi)

            # 4. Create ROI rows from the imported spectra.
            for idx in range(len(spectrum_loader.target_spectra)):
                component_number = idx + 1
                self.prepare_roi_from_external_spectrum(spectrum_loader, component_number, index=idx)

        self.reload_colors()
        self._emit_component_color_updates(preset_components)

        self.preset_load_signal.emit(len(seeds), histogram_states, colormap_colors)

    def get_component_label(self, component_number) -> str:
        """Return the user-facing name for a component (from the ROI table),
        or a ``Component N`` fallback when no named row exists yet."""
        for idx in range(self.roi_table.rowCount()):
            if self.component_number_from_table_index(idx) == component_number:
                text = self._component_label_text_from_row(idx)
                if text:
                    return text
        return f"Component {component_number + 1}"

    def get_color_rgba(self, component_number):
        # find the desired row of the component in the table
        for idx in range(self.roi_table.rowCount()):
            # extract the number of the component from the combobox
            component = self.component_number_from_table_index(idx)
            # if the component number is the same as the desired component, return the color
            if component == component_number:
                return self.roi_table.cellWidget(idx, self.widget_columns['Color']).color.getRgb()
        # if not found, return the default color
        return self.color_manager.get_color_rgb(component_number) + (255,) if self.color_manager else self.default_colors[
            component_number % len(self.default_colors)] + (255,)

    def set_diagnostics_provider(self, open_callback, dirty_callback=None) -> None:
        """Wire the separability badge to the shared diagnostics dialog.

        The ROI manager does not own the dialog; the AnalysisManager does,
        because it also holds the data and the fitted spectra. This keeps the
        dependency pointing one way. ``dirty_callback`` is invoked for seed
        changes that no ROI signal covers (e.g. toggling a row's H seed).
        """
        self._diagnostics_open_callback = open_callback
        self._diagnostics_dirty_callback = dirty_callback
        if self._diagnostics_button is not None:
            self._diagnostics_button.setEnabled(open_callback is not None)

    def _notify_diagnostics_dirty(self) -> None:
        if self._diagnostics_dirty_callback is not None:
            try:
                self._diagnostics_dirty_callback()
            except Exception:  # pragma: no cover - callback is app code
                logger.debug("Diagnostics dirty callback failed", exc_info=True)

    def set_row_seed_enabled(self, row: int, enabled: bool, by_axis: bool = False) -> None:
        """Toggle whether a row's spectrum participates as an H seed.

        A disabled row stays in the table (its ROI, plots, and subtraction
        role keep working) but the seed assembly skips it. The Name cell is
        grayed out so the state is visible; the row's context menu toggles it
        back.

        ``by_axis`` marks a toggle made because an imported spectrum stopped
        (or started) fitting the spectral axis; only those are undone
        automatically. Any other toggle is the user's and is left alone.
        """
        if not (0 <= row < len(self.rois)):
            return
        self.rois[row].seed_off_for_axis = bool(by_axis and not enabled)
        self.rois[row].seed_H_enabled = bool(enabled)
        self._style_row_seed_state(row, enabled)
        logger.info("Row %d H seed %s", row + 1, "enabled" if enabled else "disabled")
        self._notify_diagnostics_dirty()

    def _style_row_seed_state(self, row: int, enabled: bool) -> None:
        """Gray out the Name cell of rows whose H seed is disabled.

        Kept separate from ``set_row_seed_enabled`` because rows can also
        be *created* disabled (preset restore, result-import W rows), and those
        must look disabled too.

        The gray style is written as the row's *base* style, because the
        selection highlight (``_apply_table_row_highlight``) layers a
        border on top of a cached ``roi_base_style`` and restores that cache on
        deselect; writing the stylesheet directly would be wiped by the next
        select/deselect cycle.
        """
        name_widget = self.roi_table.cellWidget(row, self.widget_columns["Name"])
        if name_widget is None:
            return
        if enabled:
            base_style = ""
            name_widget.setToolTip("")
        else:
            base_style = "QLineEdit { color: #909090; font-style: italic; }"
            name_widget.setToolTip(
                "H seed disabled: this row does not contribute a seed spectrum.\n"
                "Right-click the row to re-enable it."
            )
        name_widget.setProperty("roi_base_style", base_style)
        if self._highlighted_table_row == row:
            # Rebuild the highlight on top of the new base so a selected row
            # shows gray text and the selection border at the same time.
            self._apply_table_row_highlight(row, highlighted=True)
        else:
            name_widget.setStyleSheet(base_style)

    def _show_roi_table_context_menu(self, pos) -> None:
        row = self.roi_table.rowAt(pos.y())
        if not (0 <= row < len(self.rois)):
            return
        roi = self.rois[row]
        is_dummy = isinstance(roi, DummyROI)
        menu = QtWidgets.QMenu(self.roi_table)

        locate = menu.addAction(theme.icon('mdi.crosshairs-gps'), "Show in image")
        locate.setEnabled((not is_dummy) or hasattr(roi, "fixed_W"))
        locate.triggered.connect(lambda: self._show_roi_by_row(row) if not hasattr(roi, "fixed_W")
                                 else self._show_fixed_w_seed(roi))

        export = menu.addAction(theme.icon('mdi.export-variant'), "Export spectrum as CSV…")
        export.triggered.connect(lambda: self.export_roi(roi))

        menu.addSeparator()

        subtract_widget = self.roi_table.cellWidget(row, self.widget_columns['Subtract'])
        subtract_action = menu.addAction("Use as background subtraction")
        subtract_action.setCheckable(True)
        subtract_action.setChecked(bool(subtract_widget is not None and subtract_widget.isChecked()))
        subtract_action.setToolTip("Subtract this ROI's mean spectrum from every pixel of the stack")

        def _toggle_subtract(checked):
            if subtract_widget is None:
                return
            with QtCore.QSignalBlocker(subtract_widget):
                subtract_widget.setChecked(checked)
            self._handle_subtract_toggled(subtract_widget, checked)
            self._sync_inspector(self._selected_inspector_row())

        subtract_action.toggled.connect(_toggle_subtract)

        background_widget = self.roi_table.cellWidget(row, self.widget_columns['Background'])
        background_action = menu.addAction("Background component")
        background_action.setCheckable(True)
        background_action.setChecked(bool(background_widget is not None and background_widget.isChecked()))
        background_action.setToolTip("Mark this row's component as a background component")

        def _toggle_background(checked):
            if background_widget is None:
                return
            background_widget.setChecked(checked)  # stateChanged runs the component logic
            # the cell is hidden; the inspector checkbox is the visible copy
            self._sync_inspector(self._selected_inspector_row())

        background_action.toggled.connect(_toggle_background)

        seed_enabled = getattr(roi, "seed_H_enabled", True)
        toggle = menu.addAction("Disable H seed" if seed_enabled else "Re-enable H seed")
        toggle.setToolTip("A disabled row keeps its ROI and plots but does not contribute a seed spectrum")
        toggle.triggered.connect(lambda: self.set_row_seed_enabled(row, not seed_enabled))

        if not is_dummy:
            shape_widget = self.roi_table.cellWidget(row, self.widget_columns['ROI Shape'])
            if shape_widget is not None:
                shape_menu = menu.addMenu(theme.icon('mdi.shape-outline'), "ROI shape")
                current_shape = shape_widget.currentText()
                for shape_name in ("LineROI", "RectROI", "EllipseROI", "RotatableRectROI"):
                    shape_action = shape_menu.addAction(shape_name)
                    shape_action.setCheckable(True)
                    shape_action.setChecked(shape_name == current_shape)
                    shape_action.triggered.connect(
                        lambda _checked, s=shape_name, w=shape_widget: w.setCurrentText(s))

        menu.addSeparator()
        remove = menu.addAction(theme.icon('mdi.trash-can-outline'), "Remove ROI")
        remove.triggered.connect(lambda: self.remove_roi(roi))

        menu.exec_(self.roi_table.viewport().mapToGlobal(pos))

    def _open_diagnostics(self) -> None:
        if self._diagnostics_open_callback is not None:
            self._diagnostics_open_callback()

    def update_diagnostics_badge(self, sep=None) -> None:
        """Show how separable the current component spectra are.

        ``sep`` is a ``Separability`` result from ``unmixing_diagnostics``
        or ``None`` when no spectra are defined yet.
        """
        if self._diagnostics_badge is None:
            return
        apply_badge(self._diagnostics_badge, separability_badge(sep))

    # ------------------------------------------------------------------
    # Seed purification
    # ------------------------------------------------------------------

    def _seed_row_label(self, row: int) -> str:
        name_widget = self.roi_table.cellWidget(row, self.widget_columns["Name"])
        text = name_widget.text().strip() if name_widget is not None else ""
        return text or f"row {row + 1}"

    def _enabled_seed_rows(self) -> list[tuple[int, str, int]]:
        """Rows usable as purification inputs: ``(row, label, component0)``.

        A row qualifies when its H seed is enabled, it maps to a component,
        and its mean spectrum is currently computable (spatial ROIs need
        loaded data; dummy rows always work).
        """
        rows = []
        for row, roi in enumerate(self.rois):
            if not getattr(roi, "seed_H_enabled", True):
                continue
            comp = self.component_number_from_table_index(row)
            if comp is None or comp < 0:
                continue
            try:
                self.get_roi_average(roi)
            except Exception:
                continue
            rows.append((row, self._seed_row_label(row), comp))
        return rows

    def _seed_matrix_from_table(self) -> tuple[np.ndarray | None, list[str]]:
        """Component seed matrix from the ROI table, rows = components.

        Mirrors the parsing the analysis uses (``'Component N'`` resonance
        strings, rows sharing a component averaged), for the eta preview in
        the purify dialog. Unseeded components stay zero rows.
        """
        try:
            curves = self.get_roi_mean_curves()
        except Exception:
            return None, []
        parsed = []
        for seed in curves:
            comp = seed.get("component")
            if comp is None:
                try:
                    comp = int(str(seed["resonance"]).strip("Component ")) - 1
                except (KeyError, ValueError):
                    continue
            spectrum = np.asarray(seed.get("H"), dtype=np.float64).ravel()
            if comp >= 0 and spectrum.size:
                parsed.append((comp, spectrum))
        if not parsed:
            return None, []
        n = max(comp for comp, _ in parsed) + 1
        n_channels = parsed[0][1].size
        H = np.zeros((n, n_channels))
        for comp, spectrum in parsed:
            if spectrum.size == n_channels:
                H[comp] = spectrum
        labels = [self.get_component_label(i) for i in range(n)]
        return H, labels

    def add_purified_seed_row(
        self,
        target_row: int,
        reference_row: int,
        fraction: float = 1.0,
        original_action: str = "disable",
    ) -> str | None:
        """Subtract the reference row's spectrum from the target row's and add
        the result as a new dummy seed row on the target's component.

        ``original_action`` decides what happens to the target row, because
        rows sharing a component are averaged and would re-mix the purified
        spectrum with the mixture it came from:

        - ``"disable"``: the row stays (region, plots, subtraction keep
          working) but stops contributing its H seed; shown grayed out.
        - ``"delete"``: the row is removed from the table entirely.
        - ``"keep"``: nothing happens -- only sensible when the user intends
          the averaging.
        """
        if not (0 <= target_row < len(self.rois) and 0 <= reference_row < len(self.rois)):
            logger.error("Purify: row out of range (%s, %s)", target_row, reference_row)
            return None
        if target_row == reference_row:
            logger.error("Purify: target and reference are the same row")
            return None
        target_roi = self.rois[target_row]
        try:
            mixed = self.get_roi_average(target_roi)
            reference = self.get_roi_average(self.rois[reference_row])
            result = purify_spectrum(mixed, reference, fraction=fraction)
        except Exception as exc:
            logger.error("Purify failed: %s", exc)
            return None
        comp0 = self.component_number_from_table_index(target_row)
        if comp0 is None or comp0 < 0:
            logger.error("Purify: target row %d has no component", target_row)
            return None
        # Labels before any table mutation: deleting the target shifts indices.
        target_label = self._seed_row_label(target_row)
        reference_label = self._seed_row_label(reference_row)
        roi_id = self.add_dummy_roi(
            result.spectrum,
            component_number=comp0 + 1,
            spectrum_name=f"{target_label} purified",
        )
        if original_action == "disable":
            self.set_row_seed_enabled(target_row, False)
        elif original_action == "delete":
            self.remove_roi(target_roi)
        logger.info(
            "Purified seed for component %d: subtracted %.4g x '%s' "
            "(b* = %.4g, anchor channel %d, residual %.0f%%)",
            comp0 + 1, result.subtracted, reference_label,
            result.b_star, result.anchor_channel, 100 * result.residual_fraction,
        )
        return roi_id

    def purify_seed(self, *, exec_dialog: bool = True):
        """Dialog: preview and apply seed purification against a reference row.

        ``exec_dialog`` is keyword-only on purpose: Qt's ``clicked`` signal
        passes its ``checked`` bool positionally, which would otherwise be
        swallowed as ``exec_dialog=False`` and silently suppress the dialog.
        """
        rows = self._enabled_seed_rows()
        if len(rows) < 2:
            QtWidgets.QMessageBox.information(
                None, "Purify seed",
                "Purification needs at least two seed rows: the mixed target "
                "and a reference for the component to remove.",
            )
            return None

        dialog = QtWidgets.QDialog()
        dialog.setWindowTitle("Purify seed")
        dialog.setModal(True)
        dialog.resize(640, 560)
        layout = QtWidgets.QVBoxLayout(dialog)

        form = QtWidgets.QFormLayout()
        target_combo = QtWidgets.QComboBox()
        reference_combo = QtWidgets.QComboBox()
        for row, label, comp in rows:
            display = f"{label} (Component {comp + 1})"
            target_combo.addItem(display, row)
            reference_combo.addItem(display, row)
        target_combo.setToolTip("The mixed seed to purify")
        reference_combo.setToolTip(
            "The component to remove. Its largest non-negativity-preserving\n"
            "multiple is subtracted from the target."
        )
        form.addRow("Target (mixed):", target_combo)
        form.addRow("Reference (remove):", reference_combo)

        slider = QtWidgets.QSlider(QtCore.Qt.Horizontal)
        slider.setRange(0, 120)
        slider.setValue(100)
        slider.setToolTip(
            "How far to extrapolate. 100% subtracts the full b* (the\n"
            "non-negativity boundary); less is conservative when the target\n"
            "has no truly reference-free channel."
        )
        slider_label = QtWidgets.QLabel("100 %")
        slider_row = QtWidgets.QHBoxLayout()
        slider_row.addWidget(slider, stretch=1)
        slider_row.addWidget(slider_label)
        form.addRow("Subtraction:", slider_row)
        layout.addLayout(form)

        plot = pg.PlotWidget()
        plot.addLegend()
        plot.setLabel("left", "Intensity")
        plot.setLabel("bottom", spectral_axis_label(self.spectral_units))
        mixed_curve = plot.plot([], [], pen=pg.mkPen((150, 150, 150), width=2), name="mixed target")
        ref_curve = plot.plot(
            [], [], pen=pg.mkPen((150, 150, 150), width=1, style=QtCore.Qt.DashLine),
            name="subtracted reference",
        )
        purified_curve = plot.plot([], [], pen=pg.mkPen((255, 0, 0), width=2), name="purified")
        layout.addWidget(plot, stretch=1)

        eta_label = QtWidgets.QLabel("")
        layout.addWidget(eta_label)
        warn_label = QtWidgets.QLabel("")
        warn_label.setWordWrap(True)
        warn_label.setStyleSheet("color: #d0a030;")
        layout.addWidget(warn_label)

        original_row_layout = QtWidgets.QHBoxLayout()
        original_row_layout.addWidget(QtWidgets.QLabel("Original row after apply:"))
        original_combo = QtWidgets.QComboBox()
        original_combo.addItem("Disable its H seed (recommended)", "disable")
        original_combo.addItem("Delete the row", "delete")
        original_combo.addItem("Keep it seeding", "keep")
        original_combo.setToolTip(
            "Rows sharing a component are averaged into one seed, so the original\n"
            "mixed row would re-mix the purified spectrum.\n"
            "Disable: the row stays (grayed out, region and plots keep working)\n"
            "but stops seeding; re-enable it via right-click on the row.\n"
            "Delete: remove the row entirely.\n"
            "Keep: leave it seeding -- only sensible if you want the average."
        )
        original_row_layout.addWidget(original_combo, stretch=1)
        layout.addLayout(original_row_layout)

        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel
        )
        ok_button = buttons.button(QtWidgets.QDialogButtonBox.Ok)
        ok_button.setText("Add purified seed")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)

        spectra_cache: dict[int, np.ndarray] = {}

        def _row_spectrum(row: int) -> np.ndarray:
            if row not in spectra_cache:
                spectra_cache[row] = np.asarray(
                    self.get_roi_average(self.rois[row]), dtype=np.float64
                )
            return spectra_cache[row]

        state: dict = {"result": None}
        dialog.purify_state = state

        def _update(*_args):
            target_row = target_combo.currentData()
            reference_row = reference_combo.currentData()
            fraction = slider.value() / 100.0
            slider_label.setText(f"{slider.value()} %")
            if target_row is None or reference_row is None:
                return
            if target_row == reference_row:
                warn_label.setText("Target and reference are the same row.")
                ok_button.setEnabled(False)
                state["result"] = None
                return
            mixed = _row_spectrum(target_row)
            try:
                result = purify_spectrum(mixed, _row_spectrum(reference_row), fraction=fraction)
            except ValueError as exc:
                warn_label.setText(str(exc))
                ok_button.setEnabled(False)
                state["result"] = None
                return
            state.update(result=result, target_row=target_row,
                         reference_row=reference_row, fraction=fraction)
            ok_button.setEnabled(True)

            x = self.wavenumbers if self.wavenumbers is not None else np.arange(mixed.size)
            x = np.asarray(x, dtype=np.float64)
            if x.size != mixed.size:
                x = np.arange(mixed.size, dtype=np.float64)
            mixed_curve.setData(x, mixed)
            ref_curve.setData(x, result.subtracted * _row_spectrum(reference_row))
            comp0 = self.component_number_from_table_index(target_row) or 0
            purified_curve.setPen(pg.mkPen(self.get_color_rgba(comp0)[:3], width=2))
            purified_curve.setData(x, result.spectrum)

            warnings = []
            if result.b_star <= 1e-9:
                warnings.append("The target already contains no measurable amount of the reference.")
            elif result.residual_fraction < 0.05:
                warnings.append("The spectra are nearly proportional: almost nothing remains "
                                "after subtraction.")
            warn_label.setText(" ".join(warnings))

            H, labels = self._seed_matrix_from_table()
            if H is not None and 0 <= comp0 < H.shape[0]:
                eta_before = separability(H, labels=labels).eta[comp0]
                H_after = H.copy()
                H_after[comp0] = result.spectrum
                eta_after = separability(H_after, labels=labels).eta[comp0]
                eta_label.setText(
                    f"Separability of this component: η = {eta_before:.3f} → {eta_after:.3f}"
                )
            else:
                eta_label.setText("")

        target_combo.currentIndexChanged.connect(_update)
        reference_combo.currentIndexChanged.connect(_update)
        slider.valueChanged.connect(_update)

        # Defaults: the selected table row as target; the most similar other
        # row as reference (that is the contamination one wants to remove).
        current = self.roi_table.currentRow()
        target_default = next((i for i, (row, _, _) in enumerate(rows) if row == current), 0)
        target_combo.setCurrentIndex(target_default)
        target_spec = _row_spectrum(rows[target_default][0])
        best_i, best_cos = None, -1.0
        for i, (row, _, _) in enumerate(rows):
            if i == target_default:
                continue
            other = _row_spectrum(row)
            denom = np.linalg.norm(target_spec) * np.linalg.norm(other)
            cos = abs(float(target_spec @ other) / denom) if denom > 0 else 0.0
            if cos > best_cos:
                best_i, best_cos = i, cos
        reference_combo.setCurrentIndex(best_i if best_i is not None else 0)
        _update()

        if not exec_dialog:
            return dialog
        if dialog.exec_() != QtWidgets.QDialog.Accepted or state["result"] is None:
            return None
        return self.add_purified_seed_row(
            state["target_row"], state["reference_row"],
            fraction=state["fraction"], original_action=original_combo.currentData(),
        )

    def component_number_from_table_index(self, idx: int) -> int | None:
        """
        Returns the 0-based index of the component, i.e. the first component "Component 1" will return 0.
        """
        col = self.widget_columns['Resonance']

        # The combos are populated in component order, so the current index is
        # the component number; item texts may carry user-defined names and
        # must not be parsed.
        widget = self.roi_table.cellWidget(idx, col)
        if isinstance(widget, QtWidgets.QComboBox):
            index = widget.currentIndex()
            return index if index >= 0 else None
        if widget is not None:
            text = widget.currentText()
        else:
            # Fallback: maybe there is a plain QTableWidgetItem
            item = self.roi_table.item(idx, col)
            if item is None:
                return None
            text = item.text()

        # Expect something like "Component 3" or just "3"
        parts = text.split()
        if not parts:
            return None
        try:
            return int(parts[-1]) - 1
        except ValueError:
            return None

    def plot_roi(self, roi: pg.ROI, signal=None, label=''):
        roi_id = str(roi)
        if signal is None:
            signal = self.get_roi_average(roi)
        display_signal = self.curve_for_roi_plot(signal)
        self.plot_roi_signal.emit(roi_id, display_signal, label)
        self.roi_plotter.plot_roi_average(roi_id, display_signal, label)

    @staticmethod
    def _scale_curve_to_unity(curve: np.ndarray, eps: float = 1e-8) -> np.ndarray:
        values = np.asarray(curve, dtype=np.float64)
        if values.size == 0:
            return np.array(values, copy=True)
        values = np.nan_to_num(values, nan=0.0, posinf=0.0, neginf=0.0)
        values = np.maximum(values, 0.0)
        max_value = float(np.max(values))
        if max_value > eps:
            return values / max_value
        return values

    def curve_for_roi_plot(self, curve: np.ndarray) -> np.ndarray:
        if not self.normalize_roi_plot_to_unity:
            return curve
        return self._scale_curve_to_unity(curve)

    def set_roi_plot_normalize_to_unity(self, enabled: bool):
        enabled = bool(enabled)
        if self.normalize_roi_plot_to_unity == enabled:
            return
        self.normalize_roi_plot_to_unity = enabled
        self.roi_plotter.set_normalize_to_unity(enabled)
        self.replot_all_rois()
        self.roi_plotter.refresh_all_component_fallbacks()

    @staticmethod
    def _get_roi_base_color(roi: pg.ROI) -> QtGui.QColor:
        base_pen = getattr(roi, "base_pen", None)
        if base_pen is not None:
            return base_pen.color()
        return roi.pen.color()

    def update_roi_plot(self, roi):
        """
        Helper function to update the plot of the ROI and send the signal to the plot
        Args:
            roi:

        Returns:

        """
        roi_idx = self.roi_id_idx.get(str(roi))
        if roi_idx is None:
            return
        if not getattr(roi, "seed_H_enabled", True):
            self.plot_roi(roi, np.array([]), '')
            return
        if self.roi_table.cellWidget(roi_idx, self.widget_columns['Plot']).isChecked():
            signal = self.get_roi_average(roi)
        else:
            signal = np.array([])
        roi_label = self.roi_table.cellWidget(roi_idx, self.widget_columns['Name']).text()
        self.plot_roi(roi, signal, roi_label)

    def update_roi(self, roi: pg.ROI):
        logger.info(f"Updating Smoothing and Scale of ROI {roi}")
        self.request_plot_avg_intensity(str(roi), smooth=True, scale=True, offset=True)
        # check if this roi is used for background subtraction
        if self.fill_roi is not None:
            if self.roi_table.cellWidget(self.roi_id_idx[str(roi)], self.widget_columns['Subtract']).isChecked():
                self.subtract_background(roi, refill=False)

    def add_W_to_roi(self, roi: pg.ROI, W: np.ndarray):
        roi.fixed_W = W

    def set_roi_properties(self, roi, color, label, replot=False):
        base_pen = pg.mkPen(color, width=2)
        base_pen.setCosmetic(True)
        base_hover_pen = pg.mkPen(color, width=3)
        base_hover_pen.setCosmetic(True)
        roi.base_pen = base_pen
        roi.base_hover_pen = base_hover_pen
        if not hasattr(roi, "base_z_value"):
            roi.base_z_value = roi.zValue()
        roi.label = label
        self.set_roi_highlight(roi, highlighted=roi == self.active_roi)
        if replot:
            self.update_roi_plot(roi)

    def export_roi(self, roi: pg.ROI):
        roi_idx = self.roi_id_idx.get(str(roi))
        signal = self.get_roi_average(roi).T
        header = 'rel. Intensity (a.u.)'
        fmt = '%.18e'
        # add the wavenumbers to the signal column 0 are the wavenumbers, column 1 the intensity values
        axis_labels = getattr(self, "axis_labels", None)
        if axis_labels is not None and len(axis_labels) == len(signal):
            signal = np.column_stack((np.asarray(axis_labels, dtype=object), signal))
            header = f"{spectral_csv_header(self.spectral_units, labels=True)}, {header}"
            fmt = '%s'
        elif self.wavenumbers is not None:
            signal = np.vstack((self.wavenumbers, signal)).T
            header = f"{spectral_csv_header(getattr(self, 'spectral_units', 'cm⁻¹'))}, {header}"

        # open user prompt to enter name of the file, default is the label of the ROI
        file_name, _ = QtWidgets.QFileDialog.getSaveFileName(None, "Export ROI", f"{roi.label}", "CSV Files (*.csv)")
        if not file_name:
            return # Cancelled
        # UTF-8 with BOM: channel labels may hold characters the locale code page
        # (np.savetxt's default, e.g. cp1252) can't encode; the BOM lets Excel detect it
        np.savetxt(f"{file_name}", signal, delimiter=",", header=header, comments='', fmt=fmt,
                   encoding="utf-8-sig")
        logger.info(f"Exported ROI {roi_idx} to {file_name}")

    def remove_roi(self, roi: pg.ROI):
        roi_id = str(roi)
        index = self.roi_id_idx.get(roi_id)
        if index is None:
            logger.error("ROI %s not found in roi_id_idx mapping, cannot remove."%roi_id)
            return
        if 0 <= index < len(self.rois):
            was_active = roi == self.active_roi
            # check if the roi has been subtracted from the image
            if self.fill_roi is not None:
                # check if the table index has the subtract checkbox checked
                if self.roi_table.cellWidget(index, self.widget_columns['Subtract']).isChecked():
                    self.remove_subtraction(roi_id)

            roi = self.rois.pop(index)
            self.image_view.getView().removeItem(roi)
            # update the roi_id_idx dictionary
            if roi_id is not None:
                del self.roi_id_idx[roi_id]
            # update all rois in the dictionary with the new index when their previous index is higher than the removed one
            for roi in self.rois[index:]:
                self.roi_id_idx[str(roi)] -= 1

            # remove from signal dict
            self._disconnect_region_signals(roi_id)
            timer = self._live_update_timers.pop(roi_id, None)
            if timer is not None:
                timer.stop()
                timer.deleteLater()
            if roi_id in self.roi_click_signals:
                self.disconnect(self.roi_click_signals[roi_id])
                del self.roi_click_signals[roi_id]

            if roi_id in self.spectrum_loaders:
                del self.spectrum_loaders[roi_id]
                logger.info(f"Removed loaded spectrum {roi_id}")

            self.remove_roi_plot_signal.emit(roi_id)
            self.roi_plotter.remove_plot_roi(roi_id)
            # self.update_roi_table()  # Update the table view

            cmp = self.component_number_from_table_index(index)


            self.roi_table.removeRow(index)
            self._refresh_roi_table_layout()


            # re-emit the component's label from the remaining rows (or the
            # default), keeping the combo display names in sync as well
            if cmp is not None:
                self._emit_label_for_component(cmp)
            if self.active_roi in self.rois:
                self._select_roi(self.active_roi, ensure_image_visible=False, ensure_table_visible=False)
            elif was_active:
                self.active_roi = None
                if self.rois:
                    self._select_roi_by_row(min(index, len(self.rois) - 1), ensure_image_visible=False, ensure_table_visible=True)
                else:
                    self._set_table_row_highlight(None)
            logger.info(f"Removed ROI {index}")

    def remove_all_rois(self):
        if not self.rois:
            return
        for roi in reversed(self.rois.copy()):  # make a hard copy to not reverse the initial list
            self.remove_roi(roi)


    def hide_roi(self, roi: pg.ROI, state: bool):
        self.update_roi_plot(roi)

    def update_roi_color_component(self, component_number, color: QtGui.QColor):
        """
        Updates the color of a given component in the table and the corresponding ROI. Is called externally.
        """
        logger.debug(f'Updating color of component {component_number} to {color}')
        # finding the component in the table
        for idx in range(self.roi_table.rowCount()):
            if self.component_number_from_table_index(idx) == component_number:
                self._set_component_color(component_number, color, emit_signal=False)
                logger.debug(f'Updating color of component {component_number} at index {idx} to {color.getRgb()}')
                self.update_roi_color(idx, color, emit_signal=False)  # do not emit the signal to avoid infinite loop

    def update_roi_color(self, roi_idx, qcolor: QtGui.QColor, emit_signal=True):
        logger.debug('Color update', qcolor)
        self._apply_row_color(roi_idx, qcolor, update_widget=True)
        if emit_signal:
            self.color_change_signal.emit(roi_idx, qcolor.getRgb()[:-1])

    def reload_colors(self):
        for idx in range(self.roi_table.rowCount()):
            component_number = self.component_number_from_table_index(idx)
            qcolor = self._component_qcolor(component_number)
            if qcolor is not None:
                self.update_roi_color(idx, qcolor, emit_signal=False)
        self.roi_plotter.refresh_all_component_fallbacks()
        self.refresh_seed_overlay_colors()

    def update_selected_roi(self, *_):
        if self._selection_sync_in_progress:
            return
        selected_row = self.roi_table.currentRow()
        if selected_row < 0:
            self._select_roi(None)
            return
        logger.debug('New ROI selected in Table')
        self._select_roi_by_row(
            selected_row,
            ensure_image_visible=False,
            ensure_table_visible=False,
            sync_table_selection=False,
        )

    def change_roi_type(self, roi_shape, row_idx):
        old_roi = self.rois[row_idx]
        old_roi_id = str(old_roi)
        was_active = old_roi == self.active_roi
        new_roi = None

        if roi_shape == 'RectROI':
            new_roi = pg.RectROI(old_roi.pos(), old_roi.size(), pen=old_roi.pen, movable=True)
        elif roi_shape == 'LineROI':
            new_roi = pg.LineSegmentROI(old_roi.pos(), old_roi.size(), pen=old_roi.pen, movable=True)
        elif roi_shape == 'EllipseROI':
            new_roi = pg.EllipseROI(old_roi.pos(), old_roi.size(), pen=old_roi.pen, movable=True)
        elif roi_shape == 'CircleROI':
            new_roi = pg.CircleROI(old_roi.pos(), old_roi.size(), pen=old_roi.pen, movable=True)
        elif roi_shape == 'RotatableRectROI':
            new_roi = pg.RectROI(old_roi.pos(), old_roi.size(), pen=old_roi.pen, movable=True)
            new_roi.addRotateHandle([0, 0], [0.5, 0.5])
        else:
            return
        if new_roi:
            new_roi.label = old_roi.label
            new_roi.setZValue(old_roi.zValue())
            for attr_name in ("is_auto_suggested", "auto_suggestion_score", "base_z_value"):
                if hasattr(old_roi, attr_name):
                    setattr(new_roi, attr_name, getattr(old_roi, attr_name))
            if hasattr(old_roi, "base_pen"):
                new_roi.base_pen = pg.mkPen(old_roi.base_pen)
            if hasattr(old_roi, "base_hover_pen"):
                new_roi.base_hover_pen = pg.mkPen(old_roi.base_hover_pen)
            self.image_view.removeItem(old_roi)
            self.remove_roi_plot_signal.emit(str(old_roi))
            self.roi_plotter.remove_plot_roi(str(old_roi))
            self.image_view.addItem(new_roi)
        row_idx = self.rois.index(old_roi)
        self.rois[row_idx] = new_roi
        if old_roi_id in self.roi_id_idx:
            del self.roi_id_idx[old_roi_id]
        self.roi_id_idx[str(new_roi)] = row_idx
        self._disconnect_region_signals(old_roi_id)
        old_timer = self._live_update_timers.pop(old_roi_id, None)
        if old_timer is not None:
            old_timer.stop()
            old_timer.deleteLater()
        if old_roi_id in self.roi_click_signals:
            self.disconnect(self.roi_click_signals[old_roi_id])
            del self.roi_click_signals[old_roi_id]
        self.connect_signals_to_roi(
            new_roi,
        )
        # the row's widgets must resolve to the new ROI object from now on
        self._retag_row_widgets(row_idx, str(new_roi))
        self.request_plot_avg_intensity(str(new_roi))
        if was_active:
            self._select_roi(new_roi, ensure_image_visible=False, ensure_table_visible=True)
        else:
            self.set_roi_highlight(new_roi, highlighted=False)

    def _throttled_plot_request(self, roi_id: str):
        """Coalesce live-drag updates: at most one ROI-mean recompute per interval."""
        timer = self._live_update_timers.get(roi_id)
        if timer is None:
            timer = QtCore.QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(40)
            timer.timeout.connect(lambda rid=roi_id: self.request_plot_avg_intensity(rid))
            self._live_update_timers[roi_id] = timer
        if not timer.isActive():
            timer.start()

    def _disconnect_region_signals(self, roi_id: str):
        connections = self.roi_region_change_signals.pop(roi_id, None)
        if connections is None:
            return
        if not isinstance(connections, (list, tuple)):
            connections = [connections]
        for connection in connections:
            try:
                self.disconnect(connection)
            except TypeError:
                pass

    def connect_signals_to_roi(self, roi: pg.ROI, on_region_change=True):
        roi_id = str(roi)
        self._disconnect_region_signals(roi_id)
        connections = []
        if on_region_change:
            # throttle live drags, then deliver one exact update at drag end
            connections.append(roi.sigRegionChanged.connect(
                lambda *_a, rid=roi_id: self._throttled_plot_request(rid)))
            connections.append(roi.sigRegionChangeFinished.connect(
                lambda *_a, rid=roi_id: self.request_plot_avg_intensity(rid)))
        else:
            connections.append(roi.sigRegionChangeFinished.connect(
                lambda *_a, rid=roi_id: self.request_plot_avg_intensity(rid)))
            logger.info(f'Switched to region change finished for {roi_id}')
        self.roi_region_change_signals[roi_id] = connections
        if not isinstance(roi, DummyROI) and hasattr(roi, "sigClicked"):
            roi.setAcceptedMouseButtons(QtCore.Qt.LeftButton)
            if roi_id in self.roi_click_signals:
                self.disconnect(self.roi_click_signals[roi_id])
            self.roi_click_signals[roi_id] = roi.sigClicked.connect(
                lambda clicked_roi, event, roi_item=roi: self._on_roi_clicked(roi_item, event)
            )

    def sync_components(self, roi: pg.ROI, state: bool):
        """
        Function to synchronize the background state of the components
        Args:
            roi (pg.ROI): The ROI object
            state (bool): The state of the checkbox
        Returns:

        """
        roi_idx = self.roi_id_idx.get(str(roi))
        # get the component number of the current ROI
        component = self.component_number_from_table_index(roi_idx)

        # find all rows with the same component number and check the background checkbox
        for idx in range(self.roi_table.rowCount()):
            if self.component_number_from_table_index(idx) == component:
                self.roi_table.cellWidget(idx, self.widget_columns['Background']).setChecked(state)
        # the propagation may have flipped the selected row's hidden cell
        self._sync_inspector(self._selected_inspector_row())
        # replot is needed as the background selection requires unsubtracted data for the roi
        self.replot_all_rois()

    def is_component_defined(self, component, return_index=False):
        for idx in range(self.roi_table.rowCount()):
            if self.component_number_from_table_index(idx) == component:
                roi = self.rois[idx] if idx < len(self.rois) else None
                if roi is not None and not getattr(roi, "seed_H_enabled", True):
                    continue
                if return_index:
                    return True, idx
                return True
        if return_index:
            return False, None
        return False

    def component_has_plotted_roi(self, component: int) -> bool:
        """
        Returns True if there is at least one ROI assigned to *component*
        whose 'Plot' checkbox is currently checked.
        """
        for idx in range(self.roi_table.rowCount()):
            if self.component_number_from_table_index(idx) == component:
                plot_chk = self.roi_table.cellWidget(idx, self.widget_columns['Plot'])
                if plot_chk is not None and plot_chk.isChecked():
                    return True
        return False

    def component_has_fixed_W(self, component: int) -> bool:
        """
        Returns True if there is at least one ROI assigned to *component*
        that has fixed_W defined.
        """
        for idx in range(self.roi_table.rowCount()):
            if self.component_number_from_table_index(idx) == component:
                roi = self.rois[idx]
                if hasattr(roi, 'fixed_W'):
                    return True
        return False

    def curve_pen_for_roi(self, roi) -> QtGui.QPen:
        """Selection-aware pen for a row's spectrum curve.

        The selected row's curve keeps its component color at full strength and
        gains weight; while something is selected, every other curve fades so
        selection reads as figure/ground contrast instead of a special color
        (a highlight color would collide with the component palette).
        """
        color = QtGui.QColor(self._get_roi_base_color(roi))
        if roi is self.active_roi:
            return pg.mkPen(color, width=3)
        if self.active_roi is not None:
            color.setAlpha(90)
            return pg.mkPen(color, width=1.2)
        return pg.mkPen(color, width=2)

    def set_roi_highlight(self, roi, highlighted=True):
        """
        Emphasize the selected ROI and de-emphasize the rest.

        The selected ROI keeps its own component color (slightly brightened)
        at double stroke width; unselected ROIs drop to reduced opacity while
        a selection exists. No dedicated highlight color is used, so the
        selection can never be confused with a component color.
        Args:
            roi: (pg.ROI) The ROI object to be highlighted
            highlighted: (bool) If True, the ROI will be highlighted, otherwise it will be unhighlighted
        """
        if roi is None:
            return

        # the curve emphasis applies to every row type, including
        # spectrum-only rows that have no visible ROI in the image
        self.roi_plotter.update_curve_pen(str(roi), self.curve_pen_for_roi(roi))
        if isinstance(roi, DummyROI):
            return

        roi_idx = self.roi_id_idx.get(str(roi))
        if not hasattr(roi, "base_pen"):
            # load the color from the widget if no base pen has been assigned yet
            if roi_idx is not None:
                color_widget = self.roi_table.cellWidget(roi_idx, self.widget_columns['Color'])
                color = color_widget.color if color_widget is not None else roi.pen.color()
            else:
                color = roi.pen.color()
            roi.base_pen = pg.mkPen(color, width=2)
            roi.base_pen.setCosmetic(True)
            roi.base_hover_pen = pg.mkPen(color, width=3)
            roi.base_hover_pen.setCosmetic(True)
        if not hasattr(roi, "base_z_value"):
            roi.base_z_value = roi.zValue()

        base_color = QtGui.QColor(roi.base_pen.color())
        if highlighted:
            pen = pg.mkPen(base_color.lighter(125), width=4)
            pen.setCosmetic(True)
            roi.hoverPen = pg.mkPen((255, 255, 255), width=5)
            roi.hoverPen.setCosmetic(True)
            roi.setZValue(float(roi.base_z_value) + 1000.0)
        elif self.active_roi is not None:
            # another ROI is selected: recede, but recover full color on hover
            base_color.setAlpha(90)
            pen = pg.mkPen(base_color, width=2)
            pen.setCosmetic(True)
            roi.hoverPen = pg.mkPen(getattr(roi, "base_hover_pen", roi.base_pen))
            roi.setZValue(float(roi.base_z_value))
        else:
            pen = pg.mkPen(roi.base_pen)
            roi.hoverPen = pg.mkPen(getattr(roi, "base_hover_pen", roi.base_pen))
            roi.setZValue(float(roi.base_z_value))

        roi.setPen(pen)

    def get_roi_mean_curves(self) -> list[dict]:
        # iterate over all entries in the table, group them by their component and average rows sharing a component
        components = []
        for idx in range(self.roi_table.rowCount()):
            roi = self.rois[idx]
            if not getattr(roi, "seed_H_enabled", True):
                continue
            component = self.component_number_from_table_index(idx)
            if component is not None and component not in components:
                components.append(component)
        # create a list of lists with the mean curves for each component
        mean_curves = []
        for component in components:
            curves = []
            res_index = None
            for idx in range(self.roi_table.rowCount()):
                roi = self.rois[idx]
                if not getattr(roi, "seed_H_enabled", True):
                    continue
                if self.component_number_from_table_index(idx) == component:
                    xy_avg = self.get_roi_average(roi)
                    curves.append(xy_avg)
                    res_index = idx
            if not curves or res_index is None:
                continue
            # average the curves; 'component' is the stable 0-based index, the
            # legacy 'resonance' string stays parseable for older consumers
            # (combo item TEXTS may carry user-facing names and must not be parsed)
            logger.info(f"Averaging {len(curves)} curves for  H[Component {component + 1}]")
            mean_curves.append({
                'H': np.mean(curves, axis=0),
                'component': int(component),
                'resonance': f"Component {component + 1}",
                'label': self.roi_table.cellWidget(res_index, self.widget_columns['Name']).text(),
                'is_background': bool(self.roi_table.cellWidget(res_index, self.widget_columns['Background']).isChecked()),
            })
        return mean_curves

    def subtract_background(self, roi: pg.ROI , refill=True):
        """
        Function to subtract the background level from each image slice in the stack
        Args:
            roi_idx:

        Returns:

        """
        logger.info('Subtracting background')
        roi_idx = self.roi_id_idx.get(str(roi))
        if self.fill_roi is not None:
            # check if the fill_roi.roi is the same as the current roi
            if self.fill_roi.roi != roi:
                self.remove_subtraction()
                # uncheck all subtract checkboxes except for the current roi
                for idx in range(self.roi_table.rowCount()):
                    if idx != roi_idx:
                        self.roi_table.cellWidget(idx, self.widget_columns['Subtract']).setChecked(False)

        # set the background checkbox to checked
        self.roi_table.cellWidget(roi_idx, self.widget_columns['Background']).setChecked(True)
        if refill:            # Create a semi-transparent rectangle inside the ROI
            self.fill_roi = FillROI(roi)
            self.fill_roi.fill()
        if self.subtract_signal is None:
            # pass the index always from the dictionary as it might have changed upon deletion of other ROIs
            self.subtract_signal = roi.sigRegionChangeFinished.connect(lambda: self.subtract_background(roi,
                                                                                                        refill=False))
        # Subtract the background from the ROI
        spectral_background = self.get_roi_average(roi)
        tiled_background = spectral_background[:, np.newaxis, np.newaxis]
        # subtract the average background for each Raman shift from the image stack
        self.subtracted_data = self.raw_data - tiled_background
        self.subtracted_data[self.subtracted_data <= 0] = sys.float_info.epsilon
        """
        # debug: show the subtracted data in a pg imageview
        self.debug_image_view = pg.ImageView()
        self.debug_image_view.setImage(self.subtracted_data, axes={'t': 0, 'x': 2, 'y': 1})
        self.debug_image_view.show()
        # compare with the initial data to see the difference
        """
        # request to replot all rois
        try:
            self.replot_all_rois()
        except Exception as e:
            logger.error(f'Error replotting ROIs after background subtraction: {e}. Data not fully updated.')
            logger.error(f"Raw data shape: {self.raw_data.shape}, Subtracted data shape: {self.subtracted_data.shape}")
        self.processed_data_signal.emit(self.subtracted_data)

    def get_background_components(self) -> list:
        # find all checkboxes where the background is checked
        background_components = []
        for idx in range(self.roi_table.rowCount()):
            if self.roi_table.cellWidget(idx, self.widget_columns['Background']).isChecked():
                background_components.append(self.component_number_from_table_index(idx))
        return list(set(background_components))

    def remove_subtraction(self, roi: pg.ROI=None):
        if self.fill_roi is not None:
            self.fill_roi.restore_original_roi()
            self.fill_roi = None
            self.subtracted_data = None
            logger.info('Removed ROI subtraction')
            self.processed_data_signal.emit(np.array([]))
            self.replot_all_rois()
            self.disconnect(self.subtract_signal)
            self.subtract_signal = None

    def move_and_scale_all_rois(self, scale_factor):
        for roi in self.rois:
            self.move_and_scale_roi(roi, scale_factor)
        self.replot_all_rois()

    def move_and_scale_roi(self, roi, scale_factor):
        roi.setSize(roi.size() * scale_factor)
        roi.setPos(roi.pos() * scale_factor)

    def replot_all_rois(self):
        # convenience function to replot all rois
        for roi in self.rois:
            self.request_plot_avg_intensity(str(roi))

    def request_plot_avg_intensity(self, roi_id: str, smooth=True, scale=True, offset=True):
        # Convert ROI ID to table index
        idx = self.roi_id_idx.get(roi_id)
        logger.debug(roi_id, self.roi_id_idx.keys())
        logger.debug('Plot request', idx)
        if idx is not None and 0 <= idx < len(self.rois):
            roi = self.rois[idx]
            if roi is not None:
                if not getattr(roi, "seed_H_enabled", True):
                    self.plot_roi(roi, np.array([]), '')
                    return
                xy_avg = self.get_roi_average(roi, apply_scale=scale, apply_smoothing=smooth, apply_offset=offset,
                                              clip_negative=True)
                # Check if the checkbox is checked before emitting the signal
                if self.roi_table.cellWidget(idx, self.widget_columns['Plot']).isChecked():
                    self.plot_roi(roi, xy_avg, self.roi_table.cellWidget(idx, self.widget_columns['Name']).text())

    def _rect_roi_mean(self, roi: pg.ROI, stack: np.ndarray) -> np.ndarray | None:
        """Fast mean spectrum for an axis-aligned rectangle ROI.

        pyqtgraph's getArrayRegion affine-slices (interpolates) the full band
        stack, which takes seconds on large mosaics — this integer-bounds slice
        is equivalent up to sub-pixel edge coverage and orders of magnitude
        faster. Bounds are rounded to whole pixels (the same convention the
        seed-pixel machinery uses in get_pixels_in_roi). Returns None when the
        ROI is not a plain unrotated RectROI, so callers fall back to
        getArrayRegion for ellipses, lines and rotated rectangles.
        """
        if type(roi) is not pg.RectROI or stack is None or stack.ndim != 3:
            return None
        try:
            if float(roi.angle()) % 360.0 != 0.0:
                return None
        except Exception:
            return None
        x0, y0 = float(roi.pos().x()), float(roi.pos().y())
        w, h = float(roi.size().x()), float(roi.size().y())
        if w <= 0 or h <= 0:
            return None
        height, width = stack.shape[1], stack.shape[2]
        xi0 = int(np.clip(np.round(x0), 0, width - 1))
        yi0 = int(np.clip(np.round(y0), 0, height - 1))
        xi1 = int(np.clip(np.round(x0 + w), xi0 + 1, width))
        yi1 = int(np.clip(np.round(y0 + h), yi0 + 1, height))
        return stack[:, yi0:yi1, xi0:xi1].mean(axis=(1, 2), dtype=np.float64)

    def get_roi_average(self, roi: pg.ROI, apply_smoothing=True, apply_scale=True, apply_offset=True,
                        clip_negative=True) -> np.array:
        # check if the roi is flagged as background via the checkbox
        processed_im = self.raw_data
        background_checK = self.roi_table.cellWidget(self.roi_id_idx[str(roi)], self.widget_columns['Background']).isChecked()
        if not background_checK and self.subtracted_data is not None:
            processed_im = self.subtracted_data
        xy_avg = self._rect_roi_mean(roi, processed_im)
        if xy_avg is None:
            z_stack = roi.getArrayRegion(processed_im, self.image_view.imageItem, axes=(2, 1),
                                         returnMappedCoords=False)
            logger.debug('Shape of ROI selection', z_stack.shape)
            xy_avg = np.mean(z_stack, axis=(1, 2))
        # check if the roi should be smoothed
        idx = self.roi_id_idx[str(roi)]
        smooth = self.roi_table.cellWidget(idx, self.widget_columns['Gaussian σ']).value()
        if apply_offset:
            offset = self.roi_table.cellWidget(idx, self.widget_columns['Offset']).value()
            xy_avg += offset
            if clip_negative:
                xy_avg[xy_avg < 0] = 0
        if apply_scale:
            scale = self.roi_table.cellWidget(idx, self.widget_columns['Scale']).value()
            xy_avg *= scale
        if smooth > 0 and apply_smoothing:
            logger.warning(f'Smoothing ROI {idx} with sigma {smooth}')
            xy_avg = gaussian_filter1d(xy_avg, smooth)
        return  xy_avg

    def plot_roi_changed(self, state, roi_id):
        # Emit the signal only if the checkbox is checked
        if state == QtCore.Qt.Checked:
            self.request_plot_avg_intensity(roi_id)
        else:
            # Inform other classes if the checkbox is unchecked
            # pass empty array to plot nothing
            self.plot_roi(self.rois[self.roi_id_idx.get(roi_id)], np.array([]), '')

    def highlight_component_region(self, spectral_range, component_number: int):
        rois = self.get_rois_from_component_indices(component_number)
        for roi in rois:
            self.roi_plotter.highlight_region(spectral_range, str(roi), overwrite=False)

    def get_roi_idx(self, roi_id):
        for key, value in self.roi_id_idx.items():
            if value == str(roi_id):
                return key
        return None  # Return None if the target value is not found in the dictionary

    def get_component_seed(self, component: int) -> np.ndarray | None:
        """
        Priority:
        1) If a spatial ROI exists for this component -> mean spectrum of ROI.
        2) Else if Gaussian specs exist for this component -> summed Gaussian model.
        3) Else -> None.
        """
        # 1) real ROIs
        for idx in range(self.roi_table.rowCount()):
            if self.component_number_from_table_index(idx) != component:
                continue
            roi = self.rois[idx] if idx < len(self.rois) else None
            if roi is not None and not getattr(roi, "seed_H_enabled", True):
                continue
            if roi is not None and not getattr(roi, "is_gaussian_model", False):
                return self.get_roi_average(roi)

        # 2) Gaussian dummy ROI
        row = self.find_gaussian_dummy_row_for_component(component)
        if row is not None:
            roi = self.rois[row]
            return self.get_roi_average(roi)

        # 3) nothing
        return None

    def get_roi_from_component_index(self, component_number: int) -> pg.ROI or None:
        for idx in range(self.roi_table.rowCount()):
            if self.component_number_from_table_index(idx) == component_number:
                return self.rois[idx]
        return None

    def get_rois_from_component_indices(self, component_number: int) -> list[pg.ROI]:
        """
        Returns all ROIs assigned to the given component number.

        Parameters
        ----------
        component_number: int
            The component number to search for (in 0-based indexing).
        Returns
        -------

        """
        rois = []
        for idx in range(self.roi_table.rowCount()):
            if self.component_number_from_table_index(idx) == component_number:
                rois.append(self.rois[idx])
        return rois

    def get_components_pixels(self, components: list) -> np.ndarray or None:
        # pixels is a 2xnpixels array with the x and y coordinates of the pixels
        pixels = np.empty((2, 0), dtype=int)
        for component in components:
            component_pixels = self.get_component_pixels(component)
            pixels = np.append(pixels, component_pixels, axis=1)
            # add to pixel array
        return pixels


    def get_component_pixels(self, component) -> np.ndarray:
        """
        Returns the pixel indices inside the ROIs of a given component in the format (y, x) -> usable for indexing
        """
        rois = self.get_rois_from_component_indices(component)
        if not rois:
            return None
        y_indices = np.array([])
        x_indices = np.array([])
        for roi in rois:
            x, y = self.get_pixels_in_roi(roi)
            # add the values of the flattened arrays to the pixel array
            x_indices = np.append(x_indices, x.flatten())
            y_indices = np.append(y_indices, y.flatten())
        x_indices = x_indices.flatten()
        y_indices = y_indices.flatten()
        pixels = np.array([y_indices, x_indices], dtype=int)
        return pixels

    def get_pixels_in_roi(self, roi) -> np.ndarray:
        """Returns pixel indices inside the ROI."""
        # Get the ROI bounds in image coordinates
        x0, y0 = roi.pos()
        w, h = roi.size()

        # Generate a grid of pixel coordinates
        x_pixels = np.arange(int(x0), int(x0 + w))
        y_pixels = np.arange(int(y0), int(y0 + h))

        # Create meshgrid of (x, y) coordinates
        xx, yy = np.meshgrid(x_pixels, y_pixels)

        # Clip to ensure indices are inside image bounds
        xx = np.clip(xx, 0, self.raw_data.shape[2] - 1)  # Width dimension
        yy = np.clip(yy, 0, self.raw_data.shape[1] - 1)  # Height dimension

        return np.array([xx, yy])  # These are the pixel coordinates inside the ROI


    # ------------
    # import and export of ROIs

    # --- ROI preset I/O ---------------------------------------------------------

    def clear_all_rois(self):
        # remove from end to avoid index shifts
        for roi in list(self.rois)[::-1]:
            try:
                self.remove_roi(roi)
            except Exception:
                pass

    def export_state(self) -> dict:
        rois_out = []
        for row, roi in enumerate(self.rois):
            # skip gaussian model dummy rows (they are regenerated from resonance table)
            if getattr(roi, "is_gaussian_model", False):
                continue

            row_state = {
                "name": self.roi_table.cellWidget(row, self.widget_columns["Name"]).text(),
                "color": list(getattr(roi, "base_pen", roi.pen).color().getRgb()),  # [r,g,b,a]
                "component": int(self.component_number_from_table_index(row) or 0),
                "resonance_index": int(self.roi_table.cellWidget(row, self.widget_columns["Resonance"]).currentIndex()),
                "background": bool(self.roi_table.cellWidget(row, self.widget_columns["Background"]).isChecked()),
                "subtract": bool(self.roi_table.cellWidget(row, self.widget_columns["Subtract"]).isChecked()),
                "scale": float(self.roi_table.cellWidget(row, self.widget_columns["Scale"]).value()),
                "offset": float(self.roi_table.cellWidget(row, self.widget_columns["Offset"]).value()),
                "smooth_sigma": float(self.roi_table.cellWidget(row, self.widget_columns["Gaussian σ"]).value()),
                "roi_shape": str(self.roi_table.cellWidget(row, self.widget_columns["ROI Shape"]).currentText()),
                "live_update": bool(self.roi_table.cellWidget(row, self.widget_columns["Live Update"]).isChecked()),
                "plot": bool(self.roi_table.cellWidget(row, self.widget_columns["Plot"]).isChecked()),
            }

            is_dummy = isinstance(roi, DummyROI)
            row_state["dummy"] = bool(is_dummy)
            # For every row type: a row disabled by Purify seed must stay
            # disabled after a preset round-trip, or the reloaded original
            # re-mixes with its purified replacement. Legacy presets lack the
            # key and default to enabled on import, matching their old behavior.
            row_state["seed_H_enabled"] = bool(getattr(roi, "seed_H_enabled", True))

            if is_dummy:
                row_state["spectrum_name"] = getattr(roi, "spectrum_name", row_state["name"])
                row_state["spectrum_data"] = roi.spectrum_data.tolist()
                row_state["result_seed_dummy"] = bool(getattr(roi, "is_result_seed_dummy", False))
            else:
                row_state["pos"] = [float(roi.pos()[0]), float(roi.pos()[1])]
                row_state["size"] = [float(roi.size()[0]), float(roi.size()[1])]
                if hasattr(roi, "angle"):
                    try:
                        row_state["angle"] = float(roi.angle())
                    except Exception:
                        pass

            if hasattr(roi, "fixed_W"):
                row_state["fixed_W"] = roi.fixed_W.tolist()

            rois_out.append(row_state)

        return {"rois": rois_out}

    def import_state(self, state: dict):
        """
        Rebuild ROIs + table entries so the GUI looks identical after load.
        Assumes image + binning are already applied.
        """
        self.clear_all_rois()

        rois = state.get("rois", []) if isinstance(state, dict) else []
        subtract_row_to_apply = None
        imported_component_colors: dict[int, QtGui.QColor] = {}

        for entry in rois:
            dummy = bool(entry.get("dummy", False))
            roi_obj = None

            if dummy:
                # component_number is 1-based for add_dummy_roi()
                comp_1based = int(entry.get("resonance_index", 0)) + 1
                roi_id = self.add_dummy_roi(
                    spectrum_data=np.asarray(entry["spectrum_data"], dtype=float),
                    component_number=comp_1based,
                    spectrum_name=str(entry.get("spectrum_name", "")),
                    is_background=bool(entry.get("background", False)),
                    fixed_W=np.asarray(entry["fixed_W"], dtype=float) if entry.get("fixed_W") is not None else None,
                    seed_H_enabled=bool(entry.get("seed_H_enabled", True)),
                    result_seed_dummy=bool(entry.get("result_seed_dummy", False)),
                )
                roi_obj = self.rois[self.roi_id_idx[roi_id]]
                row = self.roi_id_idx[roi_id]
            else:
                # create a base RectROI; the shape combobox below converts it via change_roi_type()
                pos = entry.get("pos", [0, 0])
                size = entry.get("size", [10, 10])
                roi_obj = pg.RectROI(pos, size, pen=(0, 9))
                self.image_view.getView().addItem(roi_obj)
                self.rois.append(roi_obj)
                roi_id = str(roi_obj)
                self.roi_id_idx[roi_id] = len(self.rois) - 1

                comp0 = int(entry.get("resonance_index", 0))
                row = self.add_last_roi_to_table(new_roi_id=roi_id, component_number=comp0, dummy=False,
                                                 roi_name=entry.get("name", None))
                self.connect_signals_to_roi(roi_obj, on_region_change=True)
                self.request_plot_avg_intensity(roi_id)

            # Restore the H-seed flag for every row type (legacy presets lack
            # the key and default to enabled). Dummy rows already got the flag
            # via add_dummy_roi; spatial rows only here. Styling included, so a
            # disabled row also looks disabled after the reload.
            seed_enabled = bool(entry.get("seed_H_enabled", True))
            if roi_obj is not None:
                roi_obj.seed_H_enabled = seed_enabled
            self._style_row_seed_state(row, seed_enabled)

            # --- Apply table/widget states (block signals to avoid cascades) ---
            name_w = self.roi_table.cellWidget(row, self.widget_columns["Name"])
            color_w = self.roi_table.cellWidget(row, self.widget_columns["Color"])
            res_cb = self.roi_table.cellWidget(row, self.widget_columns["Resonance"])
            bg_cb = self.roi_table.cellWidget(row, self.widget_columns["Background"])
            sub_cb = self.roi_table.cellWidget(row, self.widget_columns["Subtract"])
            sc_sb = self.roi_table.cellWidget(row, self.widget_columns["Scale"])
            off_sb = self.roi_table.cellWidget(row, self.widget_columns["Offset"])
            sm_sb = self.roi_table.cellWidget(row, self.widget_columns["Gaussian σ"])
            shape_cb = self.roi_table.cellWidget(row, self.widget_columns["ROI Shape"])
            live_cb = self.roi_table.cellWidget(row, self.widget_columns["Live Update"])
            plot_cb = self.roi_table.cellWidget(row, self.widget_columns["Plot"])

            # add signal blockers for all widgets to prevent signals from firing while we set their values
            blockers = [QtCore.QSignalBlocker(w) for w in
                        [name_w, color_w, res_cb, bg_cb, sub_cb, sc_sb, off_sb, sm_sb, shape_cb, live_cb, plot_cb] if
                        w is not None]

            if name_w is not None:
                name_w.setText(str(entry.get("name", "")))

            entry_qcolor = None
            if color_w is not None:
                color = entry.get("color", [255, 0, 0, 255])
                entry_qcolor = QtGui.QColor(color[0], color[1], color[2], color[3])
                color_w.setColor(entry_qcolor)

            if res_cb is not None:
                res_cb.setCurrentIndex(int(entry.get("resonance_index", 0)))

            if bg_cb is not None:
                bg_cb.setChecked(bool(entry.get("background", False)))

            if sc_sb is not None:
                sc_sb.setValue(float(entry.get("scale", 1.0)))

            if off_sb is not None:
                off_sb.setValue(float(entry.get("offset", 0.0)))

            if sm_sb is not None:
                sm_sb.setValue(float(entry.get("smooth_sigma", 0.0)))

            if live_cb is not None:
                live_cb.setChecked(bool(entry.get("live_update", True)))
                # rewire ROI signals according to live_update
                try:
                    self.connect_signals_to_roi(self.rois[row], on_region_change=live_cb.isChecked())
                except Exception:
                    pass

            if plot_cb is not None:
                plot_cb.setChecked(bool(entry.get("plot", True)))

            if shape_cb is not None:
                shape_cb.setCurrentText(str(entry.get("roi_shape", "RectROI")))
                # setCurrentText triggers change_roi_type through the combo's signal

            # store subtract to apply AFTER everything exists
            if sub_cb is not None and bool(entry.get("subtract", False)):
                sub_cb.setChecked(True)
                subtract_row_to_apply = row

            del blockers  # release blockers

            # angle (only if the ROI supports it)
            ang = entry.get("angle", None)
            if ang is not None:
                try:
                    self.rois[row].setAngle(float(ang))
                except Exception:
                    pass

            if entry_qcolor is not None:
                component_number = self.component_number_from_table_index(row)
                if component_number is not None:
                    imported_component_colors[component_number] = QtGui.QColor(entry_qcolor)
                self._apply_row_color(row, entry_qcolor, update_widget=True)

            # ensure plots reflect imported settings
            try:
                self.update_roi(self.rois[row])
                self.update_roi_plot(self.rois[row])
            except Exception:
                pass

        # Apply subtraction once at the end (avoids repeated re-subtractions while building)
        if subtract_row_to_apply is not None:
            try:
                self.subtract_background(self.rois[subtract_row_to_apply], refill=True)
            except Exception:
                pass

        for component_number, qcolor in imported_component_colors.items():
            self._set_component_color(component_number, qcolor, emit_signal=False)

        if imported_component_colors:
            self.reload_colors()
            self._emit_component_color_updates(imported_component_colors.keys())

        self._emit_all_component_labels()

        try:
            self.replot_all_rois()
        except Exception:
            pass


class FillROI(QtCore.QObject):
    def __init__(self, roi: pg.ROI):
        super().__init__()
        self.roi: pg.ROI = roi
        self.fill_item = None  # Overlay fill item
        self._original_translate = roi.translate  # Save original translate method
        self._original_setSize = roi.setSize if hasattr(roi, "setSize") else None  # Save resizing method
        # Connect signals to update fill dynamically
        self.roi.sigRegionChanged.connect(self.reapply_fill)

    def fill(self):
        """Fill the ROI with the same color as its pen color."""
        self.clear_fill()  # Ensure previous fill is removed

        # Create a new fill item based on the ROI's shape
        path = self.roi.shape()  # Get the exact shape
        self.fill_item = QtWidgets.QGraphicsPathItem(path)

        color = self.roi.pen.color()  # Get the ROI's pen color
        color.setAlpha(100)  # Set fill color to 100/255 transparency
        self.fill_item.setBrush(pg.mkBrush(color.lighter(150)))  # Lighter shade of ROI color
        self.fill_item.setPen(pg.mkPen(None))  # No border

        # Attach fill item to ROI so it moves/resizes together
        self.fill_item.setParentItem(self.roi)
        # Optional: lock features of the ROI
        # self.lock_resizing()
        # self.lock_movement()

    def clear_fill(self):
        """Remove the existing fill item."""
        if self.fill_item is not None:
            self.fill_item.setParentItem(None)  # Detach from ROI
            self.fill_item.setPen(pg.mkPen(None))  # Ensure no border
            self.fill_item.setBrush(pg.mkBrush(None))  # Ensure no fill
            self.fill_item = None  # Reset reference


    def reapply_fill(self):
        """Reapply fill dynamically when ROI is resized or moved."""
        if self.fill_item is None:
            return  # No fill to update
        self.fill()  # Automatically clears old fill and applies new one

    def lock_movement(self):
        """Disable movement."""
        self.roi.translate = lambda *args, **kwargs: None

    def unlock_movement(self):
        """Enable movement."""
        if hasattr(self, "_original_translate"):
            self.roi.translate = self._original_translate

    def lock_resizing(self):
        """Disable resizing if the ROI supports setSize()."""
        if self._original_setSize is not None:
            self.roi.setSize = lambda *args, **kwargs: None

    def unlock_resizing(self):
        """Enable resizing."""
        if self._original_setSize is not None:
            self.roi.setSize = self._original_setSize

    def restore_original_roi(self):
        """Restore original translate and setSize methods of the ROI."""
        self.unlock_movement()
        self.unlock_resizing()  # Unlock resizing if supported
        self.clear_fill()


class ROIPlotter(pg.PlotWidget):
    def __init__(self, roi_manager: ROIManager):
        super().__init__()
        self.roi_manager = roi_manager
        self.spectral_units = "cm⁻¹"
        self.axis_labels = None
        self.set_spectral_units(self.spectral_units)
        self.setLabel('left', text='Intensity [a.u.]')
        self.curves = {}
        # add a legend to the plot
        self.legend = self.addLegend()
        self.roi_plot_dock = None
        # Add labels to the PlotWidget
        self.setLabel('bottom', spectral_axis_label(self.spectral_units))
        self.setLabel('left', text='Intensity [a.u.]')
        self.roi_avg_lines = dict()
        self.roi_highlights = dict()
        self.spectral_range = dict()
        # Fallback model spectra (e.g. Gaussian fits or seed spectra)
        # keyed by component index (0, 1, 2, ...)
        self.component_gaussians: dict[int, dict] = {}
        self.component_gaussian_lines: dict[int, pg.PlotDataItem] = {}
        # Live spectrum under the image cursor (dashed, no legend churn)
        self._cursor_curve: pg.PlotDataItem | None = None

    def update_curve_pen(self, roi_id: str, pen):
        """Restyle an existing ROI curve without recomputing its data."""
        line = self.roi_avg_lines.get(roi_id)
        if line is not None:
            line.setPen(pen)

    def set_cursor_spectrum(self, spectrum):
        """Show/clear the live spectrum under the image cursor."""
        if spectrum is None or (hasattr(spectrum, "__len__") and len(spectrum) == 0):
            if self._cursor_curve is not None:
                self._cursor_curve.setData([], [])
            return
        if self._cursor_curve is None:
            pen = pg.mkPen(theme.INK, width=1, style=QtCore.Qt.DashLine)
            self._cursor_curve = self.plot([], [], pen=pen, name="cursor")
            self._cursor_curve.setZValue(30)
        values = self.roi_manager.curve_for_roi_plot(np.asarray(spectrum, dtype=np.float64))
        x_values = self.roi_manager.wavenumbers
        if x_values is None or len(x_values) != len(values):
            x_values = np.arange(len(values))
        self._cursor_curve.setData(x_values, values)

    def set_normalize_to_unity(self, enabled: bool):
        self.setLabel('left', text='Normalized intensity' if enabled else 'Intensity [a.u.]')

    def plot_roi_average(self, roi_id, z_data, label):
        roi_index = self.roi_manager.roi_id_idx.get(roi_id)
        if roi_index is None or not 0 <= roi_index < len(self.roi_manager.rois):
            return
        roi_pen = self.roi_manager.curve_pen_for_roi(self.roi_manager.rois[roi_index])

        # Plot against the spectral axis only if it matches the ROI signal length.
        x_values = self.roi_manager.wavenumbers
        if x_values is None or len(x_values) != len(z_data):
            logger.debug(
                "ROI manager plot axis length mismatch (%s vs %s). Falling back to channel indices.",
                None if x_values is None else len(x_values),
                len(z_data),
            )
            x_values = np.arange(len(z_data))

        # One persistent curve per ROI, updated via setData: creating a new
        # item (or drawing per-point symbols) is too slow for live drags.
        line = self.roi_avg_lines.get(roi_id)
        if line is None:
            line = self.plot(x_values, z_data, pen=roi_pen)
            line._hs_legend_name = None
            self.roi_avg_lines[roi_id] = line
        else:
            line.setData(x_values, z_data)
            line.setPen(roi_pen)

        # keep the legend entry in sync with the (renamable) row label
        legend_name = label if len(z_data) else None
        if getattr(line, "_hs_legend_name", None) != legend_name:
            try:
                self.legend.removeItem(line)
            except Exception:
                pass
            if legend_name:
                self.legend.addItem(line, legend_name)
            line._hs_legend_name = legend_name

        self.update_highight(roi_id)

    # ------------------------------------------------------------------
    #  Fallback model curves (Gaussian / seed spectra per component)
    # ------------------------------------------------------------------

    def update_component_gaussians(
        self,
        wavenumbers: np.ndarray,
        gaussian_specs: dict[int, list[tuple[float, float, float]]],
    ):
        """
        Rebuild all model Gaussian curves from per-component peak definitions.

        Parameters
        ----------
        wavenumbers : 1D array
            Spectral axis in cm^-1.
        gaussian_specs : dict
            {component_index: [(center, hwhm, amp), ...], ...}
        """
        # Remove old model curves from the plot
        self.clear_component_gaussians()

        # Build and add new curves
        for comp_idx, peaks in gaussian_specs.items():
            if not peaks:
                continue

            logger.info(f"Building Gaussian model for component {comp_idx} with peaks: {peaks}")
            # Either sum up all peaks into one curve per component...
            curve = np.zeros_like(wavenumbers, dtype=float)
            for center, hwhm, amp in peaks:
                curve += self._generate_gaussian(wavenumbers, center, hwhm, amp)

            label = f"Component {comp_idx + 1} (model)"
            self.request_gaussian_component_plot(comp_idx, curve, label)

            # (per-peak curves would instead call request_gaussian_component_plot
            # once per (center, hwhm, amp))

    def set_component_gaussian(self, component_number: int, z_data: np.ndarray, label: str | None = None):
        """
        Register / update the model spectrum (e.g. Gaussian fit) for one
        component. The curve is only shown if no ROI for this component
        is currently being plotted.

        component_number: 0-based component index
        z_data: 1D array matching roi_manager.wavenumbers
        """
        if label is None:
            label = f"Component {component_number + 1} (model)"

        # Keep room for a future 'seed' spectrum
        old = self.component_gaussians.get(component_number, {})
        self.component_gaussians[component_number] = {
            "gaussian": z_data,
            "seed": old.get("seed"),  # future WIP: you can fill this later
            "label": label,
        }
        logger.info(f"Set Gaussian/model spectrum for component {component_number}")
        self.update_component_fallback(component_number)

    def clear_component_gaussians(self):
        """Remove all stored model spectra and their plot items."""
        for comp in list(self.component_gaussian_lines.keys()):
            self.remove_component_fallback(comp)
        self.component_gaussians.clear()

    def plot_component_gaussian(self, component_number: int, z_data: np.ndarray, label: str,
                                dashed: bool = False):
        """
        Draw or update the fallback curve for one component.
        """
        if self.roi_manager.wavenumbers is None or z_data is None:
            return
        z_plot = self.roi_manager.curve_for_roi_plot(z_data)
        x_values = self.roi_manager.wavenumbers
        if len(x_values) != len(z_plot):
            x_values = np.arange(len(z_plot))
        pen = pg.mkPen(self.roi_manager.get_color_rgba(component_number),
                       style=QtCore.Qt.DashLine if dashed else QtCore.Qt.SolidLine)

        # Update existing line
        if component_number in self.component_gaussian_lines:
            line = self.component_gaussian_lines[component_number]
            line.setData(x_values, z_plot)
            line.setPen(pen)
            # PlotDataItem has no setName in pyqtgraph 0.13: rename via the legend
            if line.name() != label:
                try:
                    self.legend.removeItem(line)
                except Exception:
                    pass
                line.opts['name'] = label
                self.legend.addItem(line, label)
            return

        # New line
        line = self.plot(x_values, z_plot, pen=pen, name=label)
        self.component_gaussian_lines[component_number] = line
        logger.info(f"Plotted fallback model for component {component_number}")

    def remove_component_fallback(self, component_number: int):
        """
        Remove the fallback curve for one component from the plot
        (if present).
        """
        line = self.component_gaussian_lines.pop(component_number, None)
        if line is not None:
            self.removeItem(line)

    def set_component_seed_spectrum(self, component_number: int, z_data, label: str | None = None):
        """Live seed-pixel preview spectrum for a component (drawn dashed).

        Uses the same fallback slot as the Gaussian models, so it is shown
        only while no ROI of that component is plotted. Passing ``None``
        clears the preview; an entry that also carries a Gaussian model
        keeps the model.
        """
        entry = self.component_gaussians.get(component_number)
        if z_data is None:
            if entry is None:
                return
            entry["seed"] = None
            if entry.get("gaussian") is None:
                self.component_gaussians.pop(component_number, None)
                self.remove_component_fallback(component_number)
            else:
                self.update_component_fallback(component_number)
            return
        if entry is None:
            entry = {"gaussian": None, "seed": None, "label": ""}
            self.component_gaussians[component_number] = entry
        entry["seed"] = np.asarray(z_data, dtype=float)
        if label:
            entry["label"] = label
        self.update_component_fallback(component_number)

    def update_component_fallback(self, component_number: int):
        """
        Ensure that for this component either an ROI-based mean curve
        (if any ROI is plotted) **or** the Gaussian / seed model curve
        is shown – but never both.
        """
        # ROI present & plotted? → hide fallback
        if self.roi_manager.component_has_plotted_roi(component_number):
            self.remove_component_fallback(component_number)
            logger.info(f"Hiding fallback model for component {component_number} due to plotted ROI")
            return

        info = self.component_gaussians.get(component_number)
        if info is None:
            # no model available
            logger.info(f"No fallback model defined for component {component_number}")
            self.remove_component_fallback(component_number)
            return

        # Prefer the live seed-pixel preview if available, otherwise Gaussian
        z_data = info.get("seed")
        dashed = z_data is not None
        if z_data is None:
            z_data = info.get("gaussian")

        if z_data is None:
            self.remove_component_fallback(component_number)
            return

        logger.info(f"Showing fallback model for component {component_number}")
        self.plot_component_gaussian(component_number, z_data, info["label"], dashed=dashed)

    def refresh_all_component_fallbacks(self):
        """
        Re-evaluate all components: for each one, either show the ROI
        curve or the Gaussian / seed model curve.
        """
        for comp in list(self.component_gaussians.keys()):
            self.update_component_fallback(comp)

    def request_gaussian_component_plot(
            self,
            component_number: int,
            z_data: np.ndarray | None = None,
            label: str | None = None,
    ):
        """
        Public entry point to be called.

        - If `z_data` is given, it is stored as the Gaussian / model
          spectrum for this component.
        - In any case, the plot is updated such that **either**
          ROI mean curves (if present & plotted) **or** this model
          curve is visible.
        """
        if z_data is not None:
            self.set_component_gaussian(component_number, z_data, label)
        else:
            self.update_component_fallback(component_number)

    def roi_component_changed(self, roi_id, component_number):
        # remove the old highlight
        self.remove_highlight(roi_id)

        # find the new spectral range
        spectral_range: list[np.array] = self.spectral_range.get(component_number)
        logger.info(f"Component {component_number} has spectral range {spectral_range}")

        if spectral_range is not None:
            for area in spectral_range:
                self.highlight_region(area, roi_id, overwrite=False, append_to_spectral_dict=False)

        # NEW: ROI → component mapping changed; recompute fallbacks
        self.refresh_all_component_fallbacks()

    def highlight_region(self, spectral_range: np.array, roi_id, overwrite=True, append_to_spectral_dict=True):
        if roi_id in self.roi_highlights:
            if overwrite:
                self.remove_highlight(roi_id)
        else:
            self.roi_highlights[roi_id] = []
        # find the associated roi plot
        curve_of_interest = self.roi_avg_lines.get(roi_id)
        if curve_of_interest is None or curve_of_interest.yData is None:
            return
        y = curve_of_interest.yData
        x_min, x_max = np.amin(spectral_range), np.amax(spectral_range)
        logger.debug('Highlighting ROI %s over spectral range [%s, %s].', roi_id, x_min, x_max)
        x_mask = (self.roi_manager.wavenumbers >= x_min) & (self.roi_manager.wavenumbers <= x_max)

        # filter data for filling
        x_fill = self.roi_manager.wavenumbers[x_mask]
        y_fill = y[x_mask]

        # make sure to avoid issue when there is only one point in the range
        if not len(y_fill):
            logger.warning(f'No y data found for ROI {roi_id} in the spectral range {spectral_range}. Highlight skipped.')
            return
        elif len(x_fill) < 2:
            # stretch the range a bit
            delta = .1
            x_fill = np.array([x_fill[0]-delta, x_fill[0]+delta])
            # calc the correct y points on the linear connections to the neighbor points
            y_fill = [y_fill[0], y_fill[0]]




        curve_zero = pg.PlotDataItem(x_fill, np.zeros_like(y_fill), pen=pg.mkPen('w', width=0))
        curve_masked = pg.PlotDataItem(x_fill, y_fill, pen=pg.mkPen('w', width=0))

        self.addItem(curve_zero)
        self.addItem(curve_masked)
        # Fill between the ROI plot and 0
        fill_between = pg.FillBetweenItem(curve_masked, curve_zero, brush=pg.mkBrush((100, 100, 250, 100)))
        self.addItem(fill_between)

        # Store the items in a list
        self.roi_highlights[roi_id].append(fill_between)
        component_number = self.roi_manager.component_number_from_table_index(self.roi_manager.roi_id_idx[roi_id])
        # add the spectral range to the dictionary to a list of spectral ranges
        if append_to_spectral_dict:
            if component_number in self.spectral_range:
                self.spectral_range[component_number].append(spectral_range)
            else:
                self.spectral_range[component_number] = [spectral_range]

    def update_highight(self, roi_id):
        # Callback function when ROI is moved, updating y-values of the masked curve
        if roi_id in self.roi_highlights:
            curve_of_interest = self.roi_avg_lines.get(roi_id)  # Get the main ROI curve
            if curve_of_interest is None:
                return
            y = curve_of_interest.yData  # Get the new y-values
            if y is None:
                return

            for fill in self.roi_highlights[roi_id]:
                curve_masked, curve_zero = fill.curves  # Get the highlight curves
                # Retrieve the x data from curve_masked
                x_range = curve_masked.xData
                if x_range is None:
                    logger.warning('Curve {roi_id} has no x data for highlight update and seems not to be highlighted anymore.')
                    continue
                # Extract updated y-values based on x_range
                x_mask = np.isin(self.roi_manager.wavenumbers, x_range)
                y_fill = y[x_mask]

                # Update the data of the masked curve
                curve_masked.setData(x_range, y_fill)
                # set the new curve on top of the y data curve
                curve_masked.setZValue(curve_of_interest.zValue() + 1)

    def remove_highlight(self, roi_id, delete_from_dict=True):
        if roi_id in self.roi_highlights:
            for fill_between in self.roi_highlights[roi_id]:
                self.removeItem(fill_between)
                self.removeItem(fill_between.curves[0])
                self.removeItem(fill_between.curves[1])
            self.roi_highlights[roi_id] = []  # Clear the list

    def remove_all_highlights(self, delete_spectral_info = False):
        logger.info('Removing all resonance highlights')
        for roi_id in list(self.roi_highlights.keys()):  # Use list() to avoid dict size changes
            self.remove_highlight(roi_id)
        self.roi_highlights.clear()
        if delete_spectral_info:
            self.spectral_range.clear()

    def remove_plot_roi(self, roi_id):
        line_item = self.roi_avg_lines.pop(roi_id, None)
        if line_item is not None:
            try:
                self.legend.removeItem(line_item)
            except Exception:
                pass
            self.removeItem(line_item)
        if roi_id in self.roi_highlights:
            self.remove_highlight(roi_id)

    def set_axis_labels(self, labels):
        self.axis_labels = None if labels is None else [str(label) for label in labels]
        self.set_spectral_units(self.spectral_units)

    def set_spectral_units(self, unit: str):
        unit = normalize_spectral_unit(unit)
        self.spectral_units = unit
        axis_labels = getattr(self, "axis_labels", None)
        self.setLabel('bottom', 'Channel' if axis_labels is not None else spectral_axis_label(unit))

    @staticmethod
    def _generate_gaussian(wavenumbers: np.ndarray, center_wavenumber: float, hwhm: float, amp: float = 1.0, eliminate_zeros=True) -> np.ndarray:
        """
        Generates a Gaussian curve centered at center_wavenumber with the specified FWHM.

        Args:
            wavenumbers (np.ndarray): The array of wavenumber values.
            center_wavenumber (float): The center of the Gaussian curve.
            hwhm (float): The Half Width at Half Maximum of the Gaussian curve.
            amp (float): Amplitude of the Gaussian curve.
            eliminate_zeros (bool): If True, lifts exact zeros to machine eps. This is only useful when the spectrum will seed multiplicative-update NMF (MU cannot escape exact zeros at initialization); NMF itself only requires entries >= 0.
        Returns:
            np.ndarray: A numpy array representing the Gaussian curve.
        """

        # FWHM = 2 * sqrt(2 * ln(2)) * sigma
        # sigma = FWHM / (2 * sqrt(2 * ln(2)))
        sigma = hwhm / (np.sqrt(2 * np.log(2)))

        # Gaussian formula: exp(- (x - mu)^2 / (2 * sigma^2))
        gaussian = np.exp(-((wavenumbers - center_wavenumber) ** 2) / (2 * sigma ** 2))
        gaussian *= amp

        if eliminate_zeros:
            # MU NMF init-time lift; NMF only requires entries >= 0.
            gaussian[gaussian == 0] += np.finfo(float).eps
        return gaussian


class DummyROI(pg.ROI):
    """ Dummy class to store spectral data in the ROI object """
    def __init__(self, spectrum_name, spectrum_data):
        super().__init__((0, 0), size=(1, 1))  # Position & size are arbitrary
        # make roi invisible
        self.setPen(pg.mkPen(None))
        self.spectrum_name = spectrum_name
        self.spectrum_data = np.asarray(spectrum_data).copy()  # Store the spectral data
        self.label = spectrum_name

    def getArrayRegion(self, *args, **kwargs):
        spectrum_3d = self.spectrum_data[:, np.newaxis, np.newaxis]
        return spectrum_3d # Return the stored spectral data as 3d image data to immiate the behavior of the pg.ROI class

    def update_spectrum(self, new_spectrum_data: list or np.ndarray):
        self.spectrum_data = np.asarray(new_spectrum_data).copy()

if __name__ == '__main__':
    print('Please run `hs-mosaic` (or `python -m hs_mosaic`) to start the application.')
