import logging
import sys
import time
import traceback
from datetime import datetime
from typing import Tuple, Callable

import matplotlib.pyplot as plt
import numpy as np
import pyqtgraph as pg
import tifffile
from PyQt5 import QtGui, QtCore  # Import the necessary modules
from PyQt5 import QtWidgets
from PyQt5.QtWidgets import QLabel
from skimage.filters.rank import minimum

from hs_mosaic.composite_image import CompositeImageViewWidget
from hs_mosaic.widgets.custom_pyqt_objects import ImageViewYX, ImageViewYXC
from hs_mosaic.widgets import torch_devices, torch_nmf
from hs_mosaic.widgets.multivariate_analyzer import HSeedScaleState, MultivariateAnalyzer
from hs_mosaic.widgets.roi_manager_pg import ROIManager
from hs_mosaic.widgets.spectral_axis import (
    is_index_unit,
    normalize_spectral_unit,
    spectral_axis_label,
    spectral_csv_header,
    spectral_unit_suffix,
)
from hs_mosaic.widgets import theme
from hs_mosaic.widgets.color_manager import ComponentColorManager
from hs_mosaic.widgets.hs_image_view import ColorButton
from hs_mosaic.widgets.unmixing_diagnostics import noise_sigma_from_pixels, separability
from hs_mosaic.widgets.unmixing_diagnostics_dialog import (
    UnmixingDiagnosticsDialog,
    apply_badge,
    rank_badge,
    separability_badge,
)

# Seed-free NNMF starts: key (scikit-learn init name) -> (dropdown text, tooltip).
# Order is the dropdown order; keys must match multivariate_analyzer.SEED_FREE_INIT_METHODS.
SEED_FREE_INIT_DESCRIPTIONS: dict[str, tuple[str, str]] = {
    "random": (
        "Random",
        "Random: W and H start from non-negative random numbers (fixed random seed,\n"
        "so repeated runs give the same result). Makes no assumption about the data;\n"
        "a different seed can end in a different local optimum. A good default:\n"
        "on the synthetic test data it recovered the true spectra most closely.",
    ),
    "nndsvd": (
        "NNDSVD",
        "NNDSVD (Nonnegative Double SVD): deterministic start from the leading singular\n"
        "vectors of the data, keeping only their positive parts, so about half of the\n"
        "entries start at exactly zero. The mu solver releases those zeros only slowly,\n"
        "so the result stays close to its start: crisp, sparse maps on dark backgrounds.\n"
        "Crisp is not the same as correct: on test data its spectra matched the true\n"
        "ones less well than Random. Check spectra against references, or raise the\n"
        "iteration limit. The cd solver releases the zeros within a few iterations.",
    ),
    "nndsvda": (
        "NNDSVDa",
        "NNDSVDa: NNDSVD with its zeros replaced by the mean of the data (scikit-learn's\n"
        "definition). On raw intensities that mean is far larger than the SVD values,\n"
        "so the fill swamps the start (see Preview start…): with the cd solver, or mu\n"
        "on the CPU-only backend, the fit can stop after a few iterations at a poor\n"
        "result; the PyTorch mu solver needs thousands of iterations to recover.\n"
        "Meant for data scaled to about 1; not recommended on raw counts.",
    ),
    "nndsvdar": (
        "NNDSVDar",
        "NNDSVDar: NNDSVD with its zeros replaced by small random values (on the order\n"
        "of 1/100 of the data mean, fixed random seed). On raw intensities even this\n"
        "fill is large next to the SVD values, so the start is a strongly randomised\n"
        "NNDSVD. How well it does depends on the intensity scale of the data.",
    ),
}

# How components without a seed are filled in seeded NNMF (and when Fixed-H NNLS
# completes missing spectra): key -> (dropdown text, tooltip). Order is the
# dropdown order; keys must match multivariate_analyzer.UNSEEDED_FILL_METHODS.
UNSEEDED_FILL_DESCRIPTIONS: dict[str, tuple[str, str]] = {
    "residual": (
        "Residual heuristic",
        "Residual heuristic (default, the behaviour before v0.9.11): one component\n"
        "at a time, fit the existing seeds, average the 16 pixels they explain worst\n"
        "(16 blocks of pixels while W-seed downsampling is on) and smooth the result\n"
        "(Gaussian, sigma 5 channels). If nothing is left, a smooth random spectrum\n"
        "is used. Built from few pixels, and the smoothing blurs narrow peaks.",
    ),
    "residual_svd": (
        "Residual SVD",
        "Residual SVD: fit all existing seeds at once, then take the strongest\n"
        "independent directions of what they leave unexplained (an SVD of the\n"
        "residual over the whole image; NNDSVD sign rule, no smoothing) as the\n"
        "spectra of the unseeded components. A direction the existing spectra can\n"
        "already imitate (separability eta < 0.10) is skipped for the next one.\n"
        "Deterministic. With several unseeded components each fill can be a mix of\n"
        "the missing species: seeded NNMF then separates them, but Fixed-H NNLS keeps\n"
        "the spectra as filled. W maps come from 'W map from H'.",
    ),
}


PREVIEW_SEEDS_TOOLTIP = (
    "Build the full seed set (H and the W maps, exactly as a run would)\n"
    "and open the seed inspector window.\n\n"
    "H seeds are already shown live in the Seed spectra plot: solid\n"
    "curves for ROI/spectrum rows, dashed curves for components whose\n"
    "seed is found from the resonance table's seed pixels."
)
PREVIEW_START_TOOLTIP = (
    "Custom initialization is off, so NNMF starts from the selected\n"
    "Seed-free init instead of your seeds. This opens the seed inspector\n"
    "with that start: the W maps and H spectra the run begins from,\n"
    "computed from the data (the same matrices the run will use).\n"
    "A seed-free run also opens this window automatically."
)


def _make_tolerance_combo(
    current: float,
    on_change: Callable[[float], None],
    tooltip: str,
) -> QtWidgets.QComboBox:
    """Build an editable QComboBox for a solver tolerance.

    Pre-fills the logarithmic ladder ``1e-1 ... 1e-7``, accepts any user-typed
    value through the editable line edit, and forwards parsed floats to
    ``on_change``. Unparseable input is ignored, so the active tolerance just
    stays at its previous value until valid text is entered.
    """
    combo = QtWidgets.QComboBox()
    combo.setEditable(True)
    combo.setInsertPolicy(QtWidgets.QComboBox.NoInsert)
    for value in (1e-1, 1e-2, 1e-3, 1e-4, 1e-5, 1e-6, 1e-7):
        combo.addItem(f"{value:.0e}", value)
    combo.setCurrentText(f"{float(current):.0e}")
    combo.setToolTip(tooltip)
    combo.setFixedWidth(90)

    def _emit(text: str) -> None:
        try:
            parsed = float(text.strip())
        except (TypeError, ValueError):
            return
        on_change(parsed)

    combo.currentTextChanged.connect(_emit)
    return combo


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger('Hyperspectral Analysis')
logger.setLevel(logging.INFO)

debug = False

class AnalysisWorker(QtCore.QObject):
    progress = QtCore.pyqtSignal(int)
    finished = QtCore.pyqtSignal(str)
    failed = QtCore.pyqtSignal(str)

    def __init__(self, run_callable: Callable[[], None], method_getter: Callable[[], str]):
        super().__init__()
        self._run_callable = run_callable
        self._method_getter = method_getter

    def run(self):
        try:
            self._run_callable()
        except Exception:
            error_text = traceback.format_exc()
            logger.exception("Analysis worker failed.")
            self.failed.emit(error_text)
        finally:
            self.finished.emit(self._method_getter())

"""
# Threading option 2: use thread pool in case of multiple threads
class AnalysisWorker(QtCore.QRunnable):
    analysis_complete = QtCore.pyqtSignal(str)
    def __init__(self, mv_analyzer):
        super().__init__()
        self.mv_analyzer = mv_analyzer

    def run(self):
        # Run the analysis
        self.mv_analyzer.PCA()  # Or any other analysis method you want
        # self.analysis_complete.emit('PCA')
"""

class AnalysisManager(QtCore.QObject):
    # signals are always declared at class levels!
    # to properly function, inheriting from QObject is required with signals and slots in PyQt.
    analysis_data_changed = QtCore.pyqtSignal(np.ndarray, np.ndarray)
    # A seed-free run built its start (emitted from the analysis thread; queued
    # to the GUI thread, which shows it in the seed window).
    seed_free_start_ready = QtCore.pyqtSignal(object)
    resonance_settings_changed = QtCore.pyqtSignal(np.ndarray)
    # default raman resonances
    default_resonances = [[2850, 20], [2930, 15], [3000, 15], [3060, 15], [3120, 15], [3180, 15]]
    def __init__(self, roi_manager, init_widgets=True, data=None):
        super().__init__()
        self.roi_manager: ROIManager | None = roi_manager
        self.color_manager:ComponentColorManager|None = self.roi_manager.color_manager
        if self.roi_manager is not None:
            # Seeds live in the ROI table until an analysis run copies them into
            # the analyzer, so the separability badge must follow table changes
            # directly. Debounced: extracting the mean curves walks every ROI
            # mask, which is too heavy to redo on every drag event.
            self._diagnostics_update_timer = QtCore.QTimer(self)
            self._diagnostics_update_timer.setSingleShot(True)
            self._diagnostics_update_timer.setInterval(300)
            self._diagnostics_update_timer.timeout.connect(self.update_diagnostics_badges)

            def _schedule_diagnostics(*_args):
                self._diagnostics_update_timer.start()

            self.roi_manager.set_diagnostics_provider(
                lambda: self.open_diagnostics(UnmixingDiagnosticsDialog.SEPARABILITY_TAB),
                dirty_callback=_schedule_diagnostics,
            )
            self.roi_manager.new_roi_signal.connect(_schedule_diagnostics)
            self.roi_manager.remove_roi_plot_signal.connect(_schedule_diagnostics)
            self.roi_manager.label_change_signal.connect(_schedule_diagnostics)
            self.roi_manager.preset_load_signal.connect(_schedule_diagnostics)
            # fires on every curve replot, including live ROI drags
            self.roi_manager.plot_roi_signal.connect(_schedule_diagnostics)
            # keep the resonance-table component combos showing the ROI names,
            # and link row selection between the two tables (component = link)
            self.roi_manager.label_change_signal.connect(self._refresh_component_combo_texts)
            self.roi_manager.component_selected_signal.connect(self._on_roi_component_selected)
            # Live H-seed preview: components whose seed comes from the
            # resonance table (no ROI / spectrum row) get their seed-pixel
            # mean spectrum computed on the fly and shown as a dashed curve
            # in the Seed spectra plot — no "Test seeds" run needed.
            self._seed_preview_timer = QtCore.QTimer(self)
            self._seed_preview_timer.setSingleShot(True)
            self._seed_preview_timer.setInterval(400)
            self._seed_preview_timer.timeout.connect(self._update_seed_previews)
            self.roi_manager.new_roi_signal.connect(self._schedule_seed_preview)
            self.roi_manager.remove_roi_plot_signal.connect(self._schedule_seed_preview)
            self.roi_manager.label_change_signal.connect(self._schedule_seed_preview)
        else:
            self._seed_preview_timer = None
        self._seed_preview_running = False
        self._selection_sync_guard = False
        self.seed_window: QtWidgets.QMainWindow or None = None
        self.z3D_data = None
        # add an attribute to store fixed W components for NNMF
        self._fixed_seed_W: dict[int, np.ndarray] = {}  # component -> (n_pixels,) float32
        self._fixed_seed_W_counts: dict[int, int] = {}  # component -> number of fixed W maps averaged into the stored mean
        self.rolling_ball_preview_dialog: QtWidgets.QDialog | None = None
        self._diagnostics_dialog: UnmixingDiagnosticsDialog | None = None
        self.wavenumbers = None
        self.spectral_units = "cm⁻¹"
        self.axis_labels = None
        self._analysis_series_4d: np.ndarray | None = None
        self._analysis_series_label: str = "Slice"
        self._analysis_series_index: int = 0
        self._analysis_result_spectra: np.ndarray | None = None
        self._analysis_result_images: np.ndarray | None = None
        self._analysis_fit_info: dict | list[dict | None] | None = None
        # Start H of a seed-free NNMF run: (k, bands), or (slices, k, bands)
        # for a 4D series; shown by the result viewer's 'Show Seeds'.
        self._analysis_start_spectra: np.ndarray | None = None
        self._analysis_start_init: str | None = None
        self.preview_seeds_button: QtWidgets.QToolButton | None = None
        self._last_analysis_error: str | None = None

        self.roi_manager.new_roi_signal.connect(self.highlight_resonance_component)
        # Let the ROI manager's VCA "place ROIs" option reuse the analyzer's fast
        # NNLS backend for its abundance/score maps (selective-score and
        # least-squares are computed locally in the ROI manager).
        self.roi_manager.vca_nnls_solver = self._vca_nnls_solve
        # Default the VCA endmember count to the currently selected component count.
        self.roi_manager.vca_component_count_getter = lambda: self.mv_analyzer.get_n_components()
        # Keep an open seed-preview window's colors in sync with component-color
        # (per-component picks and palette changes).
        if self.color_manager is not None:
            self.color_manager.sigColorChanged.connect(self._on_component_color_changed)
            self.color_manager.sigCustomizationChanged.connect(self._on_component_color_changed)
        # Main widget instantiated in the init_ui method
        self.analysis_widget = None
        self.mv_analyzer = MultivariateAnalyzer(data, 3, self.wavenumbers)
        # Seed-free runs show their start in the seed window: the analysis
        # thread builds it once and hands it over through a queued signal.
        # _seed_window_pending: show the next start built; _seed_window_live:
        # the window shows this run's start (refresh it if the run corrects it).
        self._seed_window_pending = False
        self._seed_window_live = False
        self.mv_analyzer.seed_free_start_callback = self._on_seed_free_start_built
        self.seed_free_start_ready.connect(self._show_seed_free_start_window)
        self._overwrite_existing_W_from_H = True
        self._normalize_H_to_unity = False
        self.w_seed_mode_dropdown: QtWidgets.QComboBox | None = None
        self.overwrite_W_from_H_check: QtWidgets.QCheckBox | None = None
        self.normalize_H_to_unity_check: QtWidgets.QCheckBox | None = None
        self.seed_pixel_mode_dropdown: QtWidgets.QComboBox | None = None
        self.nnmf_solver_dropdown: QtWidgets.QComboBox | None = None
        self.nnmf_backend_dropdown: QtWidgets.QComboBox | None = None
        self.nnmf_max_iter_spinbox: QtWidgets.QSpinBox | None = None
        self.nnls_max_iter_spinbox: QtWidgets.QSpinBox | None = None
        self.analysis_progress_widget: QtWidgets.QWidget | None = None
        self.analysis_progress_label: QtWidgets.QLabel | None = None
        self.analysis_progress_bar: QtWidgets.QProgressBar | None = None
        self._analysis_cancel_requested = False
        self._analysis_was_cancelled = False
        self._analysis_running = False
        self._seed_building = False
        self._last_seed_event_pump = 0.0
        self._analyze_run_icon: QtGui.QIcon | None = None
        self._analyze_stop_icon: QtGui.QIcon | None = None
        self._nnmf_option_widgets: list[QtWidgets.QWidget] = []
        self.custom_init_check: QtWidgets.QCheckBox | None = None
        self.seed_free_init_label: QtWidgets.QLabel | None = None
        self.seed_free_init_dropdown: QtWidgets.QComboBox | None = None
        self.unseeded_fill_label: QtWidgets.QLabel | None = None
        self.unseeded_fill_dropdown: QtWidgets.QComboBox | None = None
        self.init_option_stack: QtWidgets.QStackedWidget | None = None
        self.fixed_h_nnls_only_check: QtWidgets.QCheckBox | None = None
        self.fast_multislice_nnmf_check: QtWidgets.QCheckBox | None = None
        self.scale_w_to_16bit_check: QtWidgets.QCheckBox | None = None

        # set up thread for analysis
        self.thread_analysis = QtCore.QThread()
        self.worker = AnalysisWorker(self._run_analysis_job, lambda: self.mv_analyzer.analysis_method)
        self.worker.moveToThread(self.thread_analysis)
        # Connect pyqt signals
        self.thread_analysis.started.connect(self.worker.run)
        self.worker.finished.connect(self.thread_analysis.quit)
        self.worker.progress.connect(self._update_analysis_progress)
        self.worker.failed.connect(self._on_analysis_failed)
        # Connect the finished function to the worker
        self.worker.finished.connect(lambda: self.analysis_completed(self.mv_analyzer.analysis_method))
        self.thread_analysis.finished.connect(self._on_analysis_thread_finished)
        self.thread_analysis.finished.connect(self._finish_analysis_progress)

        self._seed_pixel_mode = "Max Intensity"  # or "Score"

        if init_widgets:
            self.init_ui()

    def _generate_gaussian(self, center_wavenumber: float, hwhm: float, amp: float = 1.0, eliminate_zeros=True) -> np.ndarray:
        """
        Generates a Gaussian curve centered at center_wavenumber with the specified FWHM.

        Args:
            center_wavenumber (float): The center of the Gaussian curve.
            hwhm (float): The Half Width at Half Maximum of the Gaussian curve.

        Returns:
            np.ndarray: A numpy array representing the Gaussian curve.
        """
        if self.wavenumbers is None:
            return np.zeros(1)

        # FWHM = 2 * sqrt(2 * ln(2)) * sigma
        # sigma = FWHM / (2 * sqrt(2 * ln(2)))
        sigma = hwhm / (np.sqrt(2 * np.log(2)))

        # Gaussian formula: exp(- (x - mu)^2 / (2 * sigma^2))
        gaussian = np.exp(-((self.wavenumbers - center_wavenumber) ** 2) / (2 * sigma ** 2))
        gaussian *= amp

        if eliminate_zeros:
            # Lift exact zeros to machine eps. This is purely an init-time
            # safeguard for multiplicative-update NMF, where rows that start at
            # zero stay zero forever. NMF itself only requires entries >= 0.
            gaussian[gaussian == 0] += np.finfo(float).eps
        return gaussian

    def init_ui(self):
        # -----------------------------
        # Helpers
        # -----------------------------
        def _icon(theme_name: str, fallback_sp):
            ico = QtGui.QIcon.fromTheme(theme_name)
            if not ico.isNull():
                return ico

            app = QtWidgets.QApplication.instance()
            if hasattr(self, "analysis_widget") and self.analysis_widget is not None:
                style = self.analysis_widget.style()  # QWidget style
            elif app is not None:
                style = app.style()  # QApplication style
            else:
                style = None

            return style.standardIcon(fallback_sp) if style is not None else QtGui.QIcon()

        def _make_btn(text, theme_icon, fallback_sp, slot=None, tooltip=None, checkable=False):
            b = QtWidgets.QPushButton(text)
            b.setIcon(_icon(theme_icon, fallback_sp))
            if tooltip:
                b.setToolTip(tooltip)
            if slot is not None:
                b.clicked.connect(slot)
            b.setCheckable(checkable)
            b.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Fixed)
            return b

        # -----------------------------
        # Root widget + global styling
        # -----------------------------
        self.analysis_widget = QtWidgets.QWidget()
        root = QtWidgets.QVBoxLayout(self.analysis_widget)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(10)

        # -----------------------------
        # Top row: Analysis settings + big Analyze button
        # -----------------------------
        top_row = QtWidgets.QHBoxLayout()
        top_row.setSpacing(10)
        root.addLayout(top_row)

        analysis_group_box = QtWidgets.QGroupBox("Analysis")
        analysis_group_box.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Preferred)
        analysis_layout = QtWidgets.QHBoxLayout(analysis_group_box)
        analysis_layout.setContentsMargins(12, 8, 12, 8)
        analysis_layout.setSpacing(12)

        def _make_section_title(text: str) -> QtWidgets.QLabel:
            label = QtWidgets.QLabel(text)
            label.setObjectName("SectionTitle")
            return label

        def _make_divider() -> QtWidgets.QFrame:
            line = QtWidgets.QFrame()
            line.setFrameShape(QtWidgets.QFrame.VLine)
            line.setFrameShadow(QtWidgets.QFrame.Sunken)
            line.setStyleSheet("color: rgba(180,180,180,0.30);")
            return line

        # Method section
        method_panel = QtWidgets.QWidget()
        method_layout = QtWidgets.QVBoxLayout(method_panel)
        method_layout.setContentsMargins(0, 0, 0, 0)
        method_layout.setSpacing(4)
        method_layout.addWidget(_make_section_title("Method"), alignment=QtCore.Qt.AlignTop)

        method_buttons = QtWidgets.QHBoxLayout()
        method_buttons.setContentsMargins(0, 0, 0, 0)
        method_buttons.setSpacing(10)
        self.pca_radio = QtWidgets.QRadioButton("PCA")
        self.nnmf_radio = QtWidgets.QRadioButton("NNMF")
        self.pca_radio.setSizePolicy(QtWidgets.QSizePolicy.Maximum, QtWidgets.QSizePolicy.Preferred)
        self.nnmf_radio.setSizePolicy(QtWidgets.QSizePolicy.Maximum, QtWidgets.QSizePolicy.Preferred)
        self.pca_radio.clicked.connect(lambda: self.update_analysis_method("PCA"))
        self.nnmf_radio.clicked.connect(lambda: self.update_analysis_method("NNMF"))
        self.nnmf_radio.setChecked(True)
        method_buttons.addWidget(self.pca_radio)
        method_buttons.addWidget(self.nnmf_radio)
        method_buttons.addStretch(1)
        method_layout.addLayout(method_buttons)

        comp_row = QtWidgets.QHBoxLayout()
        comp_row.setContentsMargins(0, 0, 0, 0)
        comp_row.setSpacing(8)
        comp_label = QtWidgets.QLabel("Components:")
        comp_label.setToolTip("Set the number of components for PCA/NNMF analysis")
        self.num_components_spinbox = QtWidgets.QSpinBox(
            minimum=1, maximum=100,
            value=self.mv_analyzer.get_n_components(),
            singleStep=1
        )
        self.num_components_spinbox.setToolTip(comp_label.toolTip())
        self.num_components_spinbox.setFixedWidth(72)
        self.num_components_spinbox.valueChanged.connect(self._handle_component_count_changed)
        comp_row.addWidget(comp_label)
        comp_row.addWidget(self.num_components_spinbox)
        comp_row.addStretch(1)
        method_layout.addLayout(comp_row)

        # Unmixing diagnostics: how many components the data can support, and
        # whether the current component spectra can actually be told apart.
        diag_row = QtWidgets.QHBoxLayout()
        diag_row.setContentsMargins(0, 0, 0, 0)
        diag_row.setSpacing(8)
        self.diagnostics_badge = QtWidgets.QLabel("")
        self.diagnostics_badge.setWordWrap(True)
        self.diagnostics_badge.setToolTip(
            "Effective number of components the dataset supports, and the separability\n"
            "(eta) of the current component spectra. Open the diagnostics for details."
        )
        self.diagnostics_button = QtWidgets.QPushButton("Diagnostics…")
        self.diagnostics_button.setToolTip(
            "Effective rank of the dataset (how many components the data can support)\n"
            "and the separability of the current component spectra."
        )
        self.diagnostics_button.clicked.connect(
            lambda: self.open_diagnostics(UnmixingDiagnosticsDialog.DATASET_TAB)
        )
        diag_row.addWidget(self.diagnostics_badge, stretch=1)
        diag_row.addWidget(self.diagnostics_button)
        method_layout.addLayout(diag_row)
        self.update_diagnostics_badges()

        custom_init_check = QtWidgets.QCheckBox("Custom initialization")
        custom_init_check.setToolTip(
            "Use custom initialization for NNMF based on spectral and spatial seed information")
        custom_init_check.setChecked(True)
        custom_init_check.stateChanged.connect(self.mv_analyzer.set_custom_nnmf_init)
        custom_init_check.stateChanged.connect(lambda _state: self._sync_seed_free_init_controls())
        self.mv_analyzer.set_custom_nnmf_init(custom_init_check.isChecked())
        self.custom_init_check = custom_init_check
        method_layout.addWidget(custom_init_check)

        # Seed-free start (scikit-learn's NMF init names), used only when
        # Custom initialization is off. Each entry has its own tooltip; the
        # combo's tooltip repeats the explanation of the current choice.
        # Seed-free init (Custom off) and Unseeded fill (Custom on) share one
        # row: a QStackedWidget shows whichever applies, so the panel does not
        # grow on small screens.
        seed_free_page = QtWidgets.QWidget()
        seed_free_row = QtWidgets.QHBoxLayout(seed_free_page)
        seed_free_row.setContentsMargins(0, 0, 0, 0)
        seed_free_row.setSpacing(8)
        self.seed_free_init_label = QtWidgets.QLabel("Seed-free init:")
        self.seed_free_init_dropdown = QtWidgets.QComboBox()
        for init_key, (init_text, init_tip) in SEED_FREE_INIT_DESCRIPTIONS.items():
            self.seed_free_init_dropdown.addItem(init_text, init_key)
            self.seed_free_init_dropdown.setItemData(
                self.seed_free_init_dropdown.count() - 1, init_tip, QtCore.Qt.ToolTipRole
            )
        self.seed_free_init_dropdown.setSizePolicy(QtWidgets.QSizePolicy.Maximum, QtWidgets.QSizePolicy.Maximum)
        self.seed_free_init_dropdown.currentIndexChanged.connect(self._on_seed_free_init_changed)
        initial_init_index = max(0, self.seed_free_init_dropdown.findData(self.mv_analyzer.seed_free_init))
        self.seed_free_init_dropdown.setCurrentIndex(initial_init_index)
        self._on_seed_free_init_changed(initial_init_index)
        seed_free_row.addWidget(self.seed_free_init_label)
        seed_free_row.addWidget(self.seed_free_init_dropdown)
        seed_free_row.addStretch(1)

        unseeded_page = QtWidgets.QWidget()
        unseeded_row = QtWidgets.QHBoxLayout(unseeded_page)
        unseeded_row.setContentsMargins(0, 0, 0, 0)
        unseeded_row.setSpacing(8)
        self.unseeded_fill_label = QtWidgets.QLabel("Unseeded fill:")
        self.unseeded_fill_dropdown = QtWidgets.QComboBox()
        for fill_key, (fill_text, fill_tip) in UNSEEDED_FILL_DESCRIPTIONS.items():
            self.unseeded_fill_dropdown.addItem(fill_text, fill_key)
            self.unseeded_fill_dropdown.setItemData(
                self.unseeded_fill_dropdown.count() - 1, fill_tip, QtCore.Qt.ToolTipRole
            )
        self.unseeded_fill_dropdown.setSizePolicy(QtWidgets.QSizePolicy.Maximum, QtWidgets.QSizePolicy.Maximum)
        self.unseeded_fill_dropdown.currentIndexChanged.connect(self._on_unseeded_fill_changed)
        initial_fill_index = max(0, self.unseeded_fill_dropdown.findData(self.mv_analyzer.unseeded_fill))
        self.unseeded_fill_dropdown.setCurrentIndex(initial_fill_index)
        unseeded_row.addWidget(self.unseeded_fill_label)
        unseeded_row.addWidget(self.unseeded_fill_dropdown)
        unseeded_row.addStretch(1)

        self.init_option_stack = QtWidgets.QStackedWidget()
        self.init_option_stack.addWidget(seed_free_page)   # index 0: Custom off
        self.init_option_stack.addWidget(unseeded_page)    # index 1: Custom on
        self.init_option_stack.setSizePolicy(QtWidgets.QSizePolicy.Preferred, QtWidgets.QSizePolicy.Maximum)
        method_layout.addWidget(self.init_option_stack)
        self._on_unseeded_fill_changed(initial_fill_index)

        self.fixed_h_nnls_only_check = QtWidgets.QCheckBox("Fixed-H NNLS mode")
        self.fixed_h_nnls_only_check.setToolTip(
            "3D: use the fixed-H NNLS abundance maps directly as the result.\n"
            "4D: reuse the displayed slice as the fixed-H reference and rebuild the W maps per slice."
        )
        self.fixed_h_nnls_only_check.stateChanged.connect(self._sync_fixed_h_mode_seed_requirements)
        method_layout.addWidget(self.fixed_h_nnls_only_check)
        self.fast_multislice_nnmf_check = QtWidgets.QCheckBox("4D: NNMF ref slice, NNLS others")
        self.fast_multislice_nnmf_check.setToolTip(
            "4D only: run full NNMF on the currently selected slice and reuse the resulting H "
            "as fixed spectra for NNLS-style W reconstruction on the remaining slices."
        )
        self.fast_multislice_nnmf_check.setChecked(False)
        method_layout.addWidget(self.fast_multislice_nnmf_check)
        method_layout.addStretch(1)
        analysis_layout.addWidget(method_panel)
        analysis_layout.addWidget(_make_divider())

        # NNMF options section
        options_panel = QtWidgets.QWidget()
        options_layout = QtWidgets.QVBoxLayout(options_panel)
        options_layout.setContentsMargins(0, 0, 0, 0)
        options_layout.setSpacing(4)
        options_title = _make_section_title("NNMF Options")
        options_layout.addWidget(options_title, alignment=QtCore.Qt.AlignTop)

        options_form = QtWidgets.QFormLayout()
        options_form.setContentsMargins(0, 0, 0, 0)
        options_form.setHorizontalSpacing(10)
        options_form.setVerticalSpacing(4)
        options_form.setLabelAlignment(QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter)

        solver_label = QtWidgets.QLabel("Solver:")
        solver_label.setToolTip("Choose the scikit-learn NMF solver. 'cd' is usually faster on CPU; 'mu' is the legacy multiplicative-update path.")
        self.nnmf_solver_dropdown = QtWidgets.QComboBox()
        self.nnmf_solver_dropdown.addItem("Coordinate Descent (cd)", "cd")
        self.nnmf_solver_dropdown.addItem("Multiplicative Updates (mu)", "mu")
        self.nnmf_solver_dropdown.setSizePolicy(QtWidgets.QSizePolicy.Maximum, QtWidgets.QSizePolicy.Maximum)
        self.nnmf_solver_dropdown.setMaximumWidth(130)
        self.nnmf_solver_dropdown.setToolTip(solver_label.toolTip())
        self.nnmf_solver_dropdown.currentIndexChanged.connect(
            lambda index: (
                self.mv_analyzer.set_nnmf_solver(self.nnmf_solver_dropdown.itemData(index)),
                self._sync_nnmf_backend_controls()
            )
        )
        self.nnmf_solver_dropdown.setCurrentIndex(1)
        self.mv_analyzer.set_nnmf_solver(self.nnmf_solver_dropdown.itemData(1))
        options_form.addRow(solver_label, self.nnmf_solver_dropdown)

        backend_label = QtWidgets.QLabel("Backend:")
        backend_label.setToolTip(
            "Controls GPU use for the multiplicative-update NNMF solver.\n\n"
            "• Prefer GPU (default): tries the first available accelerator\n"
            "  (CUDA > MPS > XPU > DirectML). Falls back to CPU torch if no GPU is\n"
            "  detected, with a log message indicating the fallback. DirectML is the\n"
            "  Windows route for AMD Radeon GPUs and APUs (package torch-directml).\n"
            "• CPU only: skips the PyTorch path entirely and runs the scikit-learn\n"
            "  MU NMF on CPU (not torch CPU). Useful for benchmarking, reproducibility\n"
            "  against the scikit-learn reference, or when the GPU is busy elsewhere.\n\n"
            "If PyTorch is not installed, this dropdown is locked to CPU only\n"
            "(there is no torch/GPU path to choose).\n\n"
            "The Coordinate Descent (cd) solver always runs on the scikit-learn CPU\n"
            "backend regardless of this setting.\n\n"
            f"Detected on this machine: {torch_devices.describe_accelerators()}"
        )
        self.nnmf_backend_dropdown = QtWidgets.QComboBox()
        # Two functional options. "Prefer GPU" tries the first available
        # accelerator (CUDA > MPS > XPU > DirectML) and gracefully falls back
        # to CPU torch if none is present; "CPU only" skips the PyTorch path
        # entirely and routes to the scikit-learn MU NMF (NOT torch CPU). The
        # legacy "Automatic" item was removed in v0.9.4 because it had
        # identical behavior to "Prefer GPU"; the underlying
        # `set_nnmf_backend_preference("auto")` setter still accepts "auto"
        # as a silent alias so v0.9.3 presets continue to load.
        #
        # The "Prefer GPU" item names the accelerator that would actually be
        # used (e.g. "DirectML: AMD Radeon(TM) Graphics") so users can see at
        # a glance whether their GPU was picked up. Only the visible text
        # changes; the item data stays "gpu", which is what presets store.
        self.nnmf_backend_dropdown.addItem(self._prefer_gpu_item_text(), "gpu")
        self.nnmf_backend_dropdown.addItem("CPU only", "cpu")
        # Do not let the (long) device name widen the whole options column;
        # the closed combo elides it, the popup and tooltip show it in full.
        self.nnmf_backend_dropdown.setSizeAdjustPolicy(QtWidgets.QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.nnmf_backend_dropdown.setMinimumContentsLength(14)
        self.nnmf_backend_dropdown.setToolTip(backend_label.toolTip())
        self.nnmf_backend_dropdown.currentIndexChanged.connect(
            lambda index: self.mv_analyzer.set_nnmf_backend_preference(
                self.nnmf_backend_dropdown.itemData(index)
            )
        )
        self.nnmf_backend_dropdown.setCurrentIndex(0)
        self.mv_analyzer.set_nnmf_backend_preference(self.nnmf_backend_dropdown.itemData(0))
        options_form.addRow(backend_label, self.nnmf_backend_dropdown)

        nnmf_iters_label = QtWidgets.QLabel("NNMF iters:")
        nnmf_iters_label.setToolTip("Maximum iterations for both scikit-learn and torch NNMF backends.")
        self.nnmf_max_iter_spinbox = QtWidgets.QSpinBox()
        self.nnmf_max_iter_spinbox.setRange(1, 100000)
        self.nnmf_max_iter_spinbox.setSingleStep(100)
        self.nnmf_max_iter_spinbox.setValue(int(self.mv_analyzer.nnmf_max_iter))
        self.nnmf_max_iter_spinbox.setFixedWidth(82)
        self.nnmf_max_iter_spinbox.setToolTip(nnmf_iters_label.toolTip())
        self.nnmf_max_iter_spinbox.valueChanged.connect(self.mv_analyzer.set_nnmf_max_iter)
        options_form.addRow(nnmf_iters_label, self.nnmf_max_iter_spinbox)

        nnls_iters_label = QtWidgets.QLabel("NNLS iters:")
        nnls_iters_label.setToolTip("Maximum iterations for fixed-H NNLS reconstruction.")
        self.nnls_max_iter_spinbox = QtWidgets.QSpinBox()
        self.nnls_max_iter_spinbox.setRange(1, 100000)
        self.nnls_max_iter_spinbox.setSingleStep(100)
        self.nnls_max_iter_spinbox.setValue(int(self.mv_analyzer.nnls_max_iter))
        self.nnls_max_iter_spinbox.setFixedWidth(82)
        self.nnls_max_iter_spinbox.setToolTip(nnls_iters_label.toolTip())
        self.nnls_max_iter_spinbox.valueChanged.connect(self.mv_analyzer.set_nnls_max_iter)
        options_form.addRow(nnls_iters_label, self.nnls_max_iter_spinbox)

        options_layout.addLayout(options_form)
        self.advanced_toggle = QtWidgets.QToolButton()
        self.advanced_toggle.setText("Performance tuning…")
        self.advanced_toggle.setCheckable(True)
        self.advanced_toggle.setChecked(False)
        self.advanced_toggle.setArrowType(QtCore.Qt.RightArrow)
        self.advanced_toggle.setToolButtonStyle(QtCore.Qt.ToolButtonTextBesideIcon)
        self.advanced_toggle.setToolTip(
            "Show the solver performance panel (tolerances, early-stop patience,\n"
            "W-seed downsampling, torch.compile). Defaults are safe; open this\n"
            "only to trade accuracy against speed."
        )
        options_layout.addWidget(self.advanced_toggle)
        options_layout.addStretch(1)
        analysis_layout.addWidget(options_panel)
        analysis_layout.addWidget(_make_divider())

        # Performance / advanced section — opt-in solver tuning that mostly
        # affects how soon convergence is declared and whether torch.compile
        # is used to fuse the MU update body into single GPU kernels.
        perf_panel = QtWidgets.QWidget()
        perf_layout = QtWidgets.QVBoxLayout(perf_panel)
        perf_layout.setContentsMargins(0, 0, 0, 0)
        perf_layout.setSpacing(4)
        perf_layout.addWidget(_make_section_title("Performance"), alignment=QtCore.Qt.AlignTop)

        perf_form = QtWidgets.QFormLayout()
        perf_form.setContentsMargins(0, 0, 0, 0)
        perf_form.setHorizontalSpacing(10)
        perf_form.setVerticalSpacing(4)
        perf_form.setLabelAlignment(QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter)

        # Early-stopping patience for the PyTorch MU solver
        patience_label = QtWidgets.QLabel("Early-stop patience:")
        patience_label.setToolTip(
            "Convergence is declared only after the per-iteration error improvement\n"
            "stays at or below the tolerance for this many CONSECUTIVE checks.\n\n"
            "• 1 (default): matches the pre-v0.9.4 behaviour exactly — exits at the\n"
            "  first below-tol check. Fastest setting on smooth-converging data.\n"
            "• 2 or 3: opt-in robustness. Ignores single-check noise dips at the cost\n"
            "  of a few extra iterations. Useful if you observe the solver exiting\n"
            "  prematurely on noisy or marginally-conditioned data.\n"
            "• 5+: very conservative.\n\n"
            "This setting is a robustness knob, NOT a speedup. Raising it makes the\n"
            "solver wait longer before declaring convergence. The real perf knob in\n"
            "this column is the torch.compile checkbox below (CUDA + Triton)."
        )
        self.nnmf_patience_spinbox = QtWidgets.QSpinBox()
        self.nnmf_patience_spinbox.setRange(1, 20)
        self.nnmf_patience_spinbox.setValue(int(self.mv_analyzer.torch_nmf_patience))
        self.nnmf_patience_spinbox.setFixedWidth(82)
        self.nnmf_patience_spinbox.setToolTip(patience_label.toolTip())
        self.nnmf_patience_spinbox.valueChanged.connect(self.mv_analyzer.set_nnmf_patience)
        perf_form.addRow(patience_label, self.nnmf_patience_spinbox)

        # W-seed spatial-downsample factor (NNLS / selective-score init only)
        w_seed_ds_label = QtWidgets.QLabel("W-seed downsample:")
        w_seed_ds_label.setToolTip(
            "Spatial downsample factor for the NNLS / selective-score W-seed step.\n"
            "Computes the per-pixel solve on a 1/factor^2 smaller copy of the data\n"
            "and bilinear-upsamples the result back. The W seed only has to put NMF\n"
            "in the right ballpark; subsequent iterations refine it to full quality.\n\n"
            "Measured speedups on a 1024×1024×32 dataset (k=4, CUDA):\n"
            "                NNLS abundance    Selective score   Cosine sim vs full-res\n"
            "  factor=1     0.81 s (1.0x)      2.19 s (1.0x)         reference\n"
            "  factor=2     0.57 s (1.4x)      1.03 s (2.1x)         0.9999\n"
            "  factor=4     0.45 s (1.8x)      0.48 s (4.5x)         0.9999\n"
            "  factor=8     0.32 s (2.5x)      0.34 s (6.4x)         0.9997\n\n"
            "Default 4 (fast, ~0.9999 cosine similarity to the full-res seed).\n"
            "Set 1 = no downsampling to reproduce pre-v0.9.4 seed behavior\n"
            "exactly; raise to 8 for very large mosaics. The downsample\n"
            "auto-skips when the image is too small for the factor. Applies to\n"
            "W-seed AND residual-fallback H-seed initialization. In Fixed-H NNLS\n"
            "mode the W maps are the final result and are built via this same\n"
            "path, so the factor affects them too — the GUI warns you and offers\n"
            "to reset to 1 when you start a fixed-H run with a factor > 1."
        )
        self.w_seed_ds_spinbox = QtWidgets.QSpinBox()
        self.w_seed_ds_spinbox.setRange(1, 16)
        self.w_seed_ds_spinbox.setValue(int(self.mv_analyzer.w_seed_downsample_factor))
        self.w_seed_ds_spinbox.setFixedWidth(82)
        self.w_seed_ds_spinbox.setToolTip(w_seed_ds_label.toolTip())
        self.w_seed_ds_spinbox.valueChanged.connect(self.mv_analyzer.set_w_seed_downsample_factor)
        perf_form.addRow(w_seed_ds_label, self.w_seed_ds_spinbox)

        # NNMF MU tolerance (PyTorch backend)
        nmf_tol_label = QtWidgets.QLabel("NNMF tolerance:")
        nmf_tol_label.setToolTip(
            "Relative-improvement tolerance for the PyTorch MU NNMF solver.\n\n"
            "The solver samples the Frobenius residual every 10 iterations and\n"
            "stops at the first sample where the relative drop falls at or below\n"
            "this value (and patience is satisfied). Smaller = more iterations,\n"
            "tighter fit; larger = exits sooner.\n\n"
            "• Default: 1e-4 (matches v0.9.2 / v0.9.3 numerical behaviour).\n"
            "• Tighten to 1e-5 / 1e-6 for publication-grade fits when the fit\n"
            "  summary shows the error is still visibly decreasing at the cap.\n"
            "• Loosen to 1e-3 for fast exploration on CPU.\n\n"
            "Pick from the dropdown ladder or type any value (e.g. 5e-5).\n\n"
            "Affects only the PyTorch MU backend. The scikit-learn NMF path\n"
            "(used for the CPU-only backend and the cd solver) keeps its own\n"
            "internal tol of 1e-4."
        )
        self.nnmf_tol_combo = _make_tolerance_combo(
            current=float(self.mv_analyzer.torch_nmf_tol),
            on_change=self.mv_analyzer.set_nnmf_tol,
            tooltip=nmf_tol_label.toolTip(),
        )
        perf_form.addRow(nmf_tol_label, self.nnmf_tol_combo)

        # NNLS FISTA tolerance (PyTorch backend)
        nnls_tol_label = QtWidgets.QLabel("NNLS tolerance:")
        nnls_tol_label.setToolTip(
            "Relative-step tolerance for the PyTorch FISTA NNLS solver.\n\n"
            "Each pixel chunk is checked every 10 iterations; a chunk converges\n"
            "when ||a^(k+1) − a^(k)|| / (||a^(k)|| + eps) falls at or below this\n"
            "value. Smaller = more iterations per chunk, tighter fit; larger =\n"
            "exits sooner per chunk.\n\n"
            "• Default: 1e-4.\n"
            "• Tighten to 1e-5 / 1e-6 for fixed-H NNLS publication runs where the\n"
            "  abundance maps must be at the KKT optimum.\n"
            "• Loosen to 1e-3 for fast exploration on CPU.\n\n"
            "Pick from the dropdown ladder or type any value.\n\n"
            "Affects only the PyTorch FISTA NNLS backend. The SciPy NNLS path\n"
            "(Lawson–Hanson active-set) has no tol parameter — it either reaches\n"
            "the exact KKT optimum within max_iter or returns the best iterate."
        )
        self.nnls_tol_combo = _make_tolerance_combo(
            current=float(self.mv_analyzer.torch_nnls_tol),
            on_change=self.mv_analyzer.set_nnls_tol,
            tooltip=nnls_tol_label.toolTip(),
        )
        perf_form.addRow(nnls_tol_label, self.nnls_tol_combo)

        # torch.compile toggle for the MU step
        self.nnmf_use_compile_check = QtWidgets.QCheckBox("Use torch.compile (MU)")
        self.nnmf_use_compile_check.setToolTip(
            "Wrap the multiplicative-update step in torch.compile() to fuse the matmul + pointwise\n"
            "ops into single GPU kernels.\n\n"
            "Expected gains:\n"
            "  • NVIDIA CUDA: typically 1.3–2× on the inner loop.\n"
            "  • CPU:         modest, around 1.2–1.5×.\n"
            "  • Apple MPS / Intel XPU: inconsistent — torch.compile support on these backends\n"
            "    is still evolving in PyTorch. If it errors, the solver falls back to eager mode.\n"
            "  • DirectML (AMD / any DX12 GPU on Windows): no compiler backend exists, so this\n"
            "    option is disabled there and the solver always runs eager.\n\n"
            "First iteration pays a one-shot compile cost (~5–10 s) that amortises across all\n"
            "subsequent iterations — well worth it for 4D z/t stacks where the same shape is\n"
            "processed many times.\n\n"
            "Off by default to keep launch behaviour predictable on non-CUDA platforms."
        )
        self.nnmf_use_compile_check.setChecked(bool(self.mv_analyzer.torch_nmf_use_compile))
        self.nnmf_use_compile_check.toggled.connect(self.mv_analyzer.set_nnmf_use_compile)

        perf_layout.addLayout(perf_form)
        perf_layout.addStretch(1)
        perf_layout.addWidget(self.nnmf_use_compile_check)
        analysis_layout.addWidget(perf_panel)
        perf_divider = _make_divider()
        analysis_layout.addWidget(perf_divider)

        # Performance tuning is expert territory: collapsed by default so the
        # analysis panel leads with the choices every run actually needs.
        def _toggle_perf(visible: bool):
            perf_panel.setVisible(visible)
            perf_divider.setVisible(visible)
            self.advanced_toggle.setArrowType(
                QtCore.Qt.DownArrow if visible else QtCore.Qt.RightArrow)

        self.advanced_toggle.toggled.connect(_toggle_perf)
        _toggle_perf(False)

        seed_panel = QtWidgets.QWidget()
        seed_panel.setSizePolicy(QtWidgets.QSizePolicy.Maximum, QtWidgets.QSizePolicy.Preferred)
        seed_layout = QtWidgets.QVBoxLayout(seed_panel)
        seed_layout.setContentsMargins(0, 0, 0, 0)
        seed_layout.setSpacing(4)
        seed_title = _make_section_title("Seed Initialization")
        seed_layout.addWidget(seed_title, alignment=QtCore.Qt.AlignTop)
        # seed_layout.addStretch(1)

        w_seed_mode_row = QtWidgets.QHBoxLayout()
        w_seed_mode_row.setContentsMargins(0, 0, 0, 0)
        w_seed_mode_row.setSpacing(8)
        w_seed_mode_label = QtWidgets.QLabel("W map from H:")
        self.w_seed_mode_dropdown = QtWidgets.QComboBox()
        self.w_seed_mode_dropdown.addItem("NNLS abundance map (recommended)", "NNLS abundance map")
        self.w_seed_mode_dropdown.addItem("Selective score map", "Selective score map")
        self.w_seed_mode_dropdown.addItem("H-weighted average (legacy)", "H weights")
        self.w_seed_mode_dropdown.addItem("Average image (fallback)", "Average image")
        self.w_seed_mode_dropdown.addItem("Homogeneous (empty)", "Homogeneous (empty)")
        self.w_seed_mode_dropdown.setSizePolicy(QtWidgets.QSizePolicy.Maximum, QtWidgets.QSizePolicy.Fixed)
        self.w_seed_mode_dropdown.setSizeAdjustPolicy(QtWidgets.QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.w_seed_mode_dropdown.setMinimumContentsLength(20)
        self.w_seed_mode_dropdown.currentIndexChanged.connect(
            lambda index: self.mv_analyzer.set_W_seed_mode(self.w_seed_mode_dropdown.itemData(index))
        )
        w_seed_mode_row.addWidget(w_seed_mode_label)
        w_seed_mode_row.addWidget(self.w_seed_mode_dropdown)
        w_seed_mode_row.addStretch(1)
        seed_layout.addLayout(w_seed_mode_row)

        seed_pixel_metric_row = QtWidgets.QHBoxLayout()
        seed_pixel_metric_row.setContentsMargins(0, 0, 0, 0)
        seed_pixel_metric_row.setSpacing(8)
        seed_pixel_metric_label = QtWidgets.QLabel("H seed pixel metric:")
        self.seed_pixel_mode_dropdown = QtWidgets.QComboBox()
        self.seed_pixel_mode_dropdown.addItems(["Max Intensity", "Score"])
        self.seed_pixel_mode_dropdown.setCurrentIndex(0)
        self.seed_pixel_mode_dropdown.setSizePolicy(QtWidgets.QSizePolicy.Maximum, QtWidgets.QSizePolicy.Fixed)
        self.seed_pixel_mode_dropdown.currentTextChanged.connect(
            lambda text: setattr(self, "_seed_pixel_mode", text)
        )
        # the metric changes which pixels are found → refresh the live preview
        self.seed_pixel_mode_dropdown.currentTextChanged.connect(self._schedule_seed_preview)
        seed_pixel_metric_row.addWidget(seed_pixel_metric_label)
        seed_pixel_metric_row.addWidget(self.seed_pixel_mode_dropdown)
        seed_pixel_metric_row.addStretch(1)
        seed_layout.addLayout(seed_pixel_metric_row)

        self.overwrite_W_from_H_check = QtWidgets.QCheckBox("Overwrite existing W with H-based map")
        self.overwrite_W_from_H_check.setChecked(self._overwrite_existing_W_from_H)
        self.overwrite_W_from_H_check.setToolTip(
            "If enabled, H-based W estimation replaces existing spectral W seeds "
            "(not the fixed W seeds from results or rolling-ball). "
            "If disabled, it only fills missing W columns."
        )
        self.overwrite_W_from_H_check.toggled.connect(
            self._set_overwrite_W_from_H
        )
        seed_layout.addWidget(self.overwrite_W_from_H_check)

        self.normalize_H_to_unity_check = QtWidgets.QCheckBox("Normalize H spectra to unity")
        self.normalize_H_to_unity_check.setChecked(self._normalize_H_to_unity)
        self.normalize_H_to_unity_check.setToolTip(
            "If enabled, completed H seed spectra are stored in their original scale "
            "but plotted and used for seed reconstruction/analysis after each spectrum is scaled to max=1."
        )
        self.normalize_H_to_unity_check.toggled.connect(self._set_normalize_H_to_unity)
        seed_layout.addWidget(self.normalize_H_to_unity_check)

        """
        wseed_hint = QtWidgets.QLabel(
            "Uses the current H seed to build the spatial W map. "
            "Fixed W masks from ROIs are kept unchanged."
        )
        wseed_hint.setWordWrap(True)
        wseed_hint.setStyleSheet("color: #6b7280;")
        seed_layout.addWidget(wseed_hint)
        seed_layout.addStretch(1)
        """

        self.w_seed_mode_dropdown.setCurrentIndex(0)
        self.mv_analyzer.set_W_seed_mode(self.w_seed_mode_dropdown.itemData(0))

        seed_layout.addStretch(1)
        analysis_layout.addWidget(seed_panel)
        # analysis_layout.addStretch(1)

        self._nnmf_option_widgets = [
            options_title,
            solver_label,
            self.nnmf_solver_dropdown,
            backend_label,
            self.nnmf_backend_dropdown,
            nnmf_iters_label,
            self.nnmf_max_iter_spinbox,
            nnls_iters_label,
            self.nnls_max_iter_spinbox,
            custom_init_check,
             self.seed_free_init_label,
            self.seed_free_init_dropdown,
            self.unseeded_fill_label,
            self.unseeded_fill_dropdown,
            self.fixed_h_nnls_only_check,
            self.fast_multislice_nnmf_check,
            seed_panel,
        ]

        self._sync_nnmf_backend_controls()
        self._sync_fixed_h_mode_seed_requirements()
        self._sync_analysis_mode_controls()

        top_row.addWidget(analysis_group_box, 1)

        # Run section
        run_group_box = QtWidgets.QGroupBox("Run")
        run_group_box.setSizePolicy(QtWidgets.QSizePolicy.Maximum, QtWidgets.QSizePolicy.Preferred)
        run_layout = QtWidgets.QVBoxLayout(run_group_box)
        run_layout.setContentsMargins(12, 8, 12, 8)
        run_layout.setSpacing(6)

        self._analyze_run_icon = _icon("media-playback-start", QtWidgets.QStyle.SP_MediaPlay)
        self._analyze_stop_icon = _icon("media-playback-stop", QtWidgets.QStyle.SP_MediaStop)
        self.analyze_button = QtWidgets.QToolButton()
        self.analyze_button.setObjectName("AnalyzeTool")
        self.analyze_button.setText("Run Analysis")
        self.analyze_button.setIcon(self._analyze_run_icon)
        self.analyze_button.setToolButtonStyle(QtCore.Qt.ToolButtonTextBesideIcon)
        self.analyze_button.setIconSize(QtCore.QSize(24, 24))
        self.analyze_button.setAutoRaise(False)
        self.analyze_button.setCursor(QtGui.QCursor(QtCore.Qt.PointingHandCursor))
        self.analyze_button.setMinimumSize(170, 52)
        self.analyze_button.clicked.connect(self.analyze_data)

        self.scale_w_to_16bit_check = QtWidgets.QCheckBox("Scale results\nto 16-bit")
        self.scale_w_to_16bit_check.setChecked(True)
        self.scale_w_to_16bit_check.setSizePolicy(QtWidgets.QSizePolicy.Maximum, QtWidgets.QSizePolicy.Fixed)
        self.scale_w_to_16bit_check.setToolTip(
            "Globally scale displayed NNMF/NNLS result maps to the uint16 range. "
            "Disable this to inspect raw floating-point result values."
        )

        run_button_row = QtWidgets.QHBoxLayout()
        run_button_row.setContentsMargins(0, 0, 0, 0)
        run_button_row.setSpacing(10)
        run_button_row.addWidget(self.analyze_button)
        run_button_row.addWidget(self.scale_w_to_16bit_check, alignment=QtCore.Qt.AlignVCenter)
        run_button_row.addStretch(1)
        run_layout.addLayout(run_button_row)

        self.analysis_progress_widget = QtWidgets.QWidget()
        self.analysis_progress_widget.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Fixed)
        progress_layout = QtWidgets.QVBoxLayout(self.analysis_progress_widget)
        progress_layout.setContentsMargins(0, 0, 0, 0)
        progress_layout.setSpacing(3)
        self.analysis_progress_label = QtWidgets.QLabel("Slice progress")
        self.analysis_progress_label.setObjectName("HintLabel")
        self.analysis_progress_bar = QtWidgets.QProgressBar()
        self.analysis_progress_bar.setRange(0, 100)
        self.analysis_progress_bar.setValue(0)
        self.analysis_progress_bar.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Fixed)
        self.analysis_progress_bar.setFixedHeight(12)
        self.analysis_progress_bar.setTextVisible(False)
        progress_layout.addWidget(self.analysis_progress_label)
        progress_layout.addWidget(self.analysis_progress_bar)
        run_layout.addWidget(self.analysis_progress_widget)

        # Below (not beside) the analysis settings, so the Run button stays
        # visible when the data panel is narrow (e.g. laptop screens).
        root.addWidget(run_group_box)
        self._finish_analysis_progress()

        # -----------------------------
        # Main area: resonance table with its toolbar above
        # -----------------------------
        table_area = QtWidgets.QWidget()
        table_layout = QtWidgets.QVBoxLayout(table_area)
        table_layout.setContentsMargins(0, 0, 0, 0)
        table_layout.setSpacing(4)
        root.addWidget(table_area, 1)

        def _table_tool_button(text, icon_name, tooltip, slot=None):
            button = QtWidgets.QToolButton()
            button.setText(text)
            button.setIcon(theme.icon(icon_name))
            button.setToolButtonStyle(QtCore.Qt.ToolButtonTextBesideIcon)
            button.setToolTip(tooltip)
            if slot is not None:
                button.clicked.connect(slot)
            return button

        add_button = _table_tool_button(
            "Add resonance", 'mdi.plus-box-outline',
            "Add a resonance row: a spectral window that finds seed pixels\n"
            "(or defines a Gaussian model) for one component.",
            slot=self.add_resonance_settings,
        )
        # H seeds are shown live in the Seed spectra plot; only the W maps
        # still need a full build, behind this one button.
        test_seeds_button = _table_tool_button(
            "Preview W seeds…", 'mdi.image-multiple-outline',
            PREVIEW_SEEDS_TOOLTIP,
            slot=self._on_preview_seeds_clicked,
        )
        self.preview_seeds_button = test_seeds_button
        self._sync_seed_free_init_controls()  # button text follows Custom initialization

        # Background seed (rolling ball): three parameters and one action,
        # kept in a dropdown form instead of a permanent side panel
        background_button = _table_tool_button(
            "Rolling Ball Background seed", 'mdi.image-filter-hdr',
            "Estimate a smooth background from a rolling-ball filtered projection\n"
            "and preview it before adding it as a background component seed.",
        )
        background_button.setPopupMode(QtWidgets.QToolButton.InstantPopup)
        bg_menu = QtWidgets.QMenu(background_button)
        bg_form_widget = QtWidgets.QWidget()
        bg_form = QtWidgets.QFormLayout(bg_form_widget)
        bg_form.setContentsMargins(10, 8, 10, 8)
        bg_form.setHorizontalSpacing(10)
        bg_form.setVerticalSpacing(6)

        self.rolling_ball_radius = QtWidgets.QSpinBox()
        self.rolling_ball_radius.setRange(1, 5000)
        self.rolling_ball_radius.setValue(11)
        self.rolling_ball_radius.setSingleStep(2)
        bg_form.addRow("Rolling ball radius (px):", self.rolling_ball_radius)
        # rolling ball sigma for gaussian smoothing
        self.rolling_ball_sigma = QtWidgets.QDoubleSpinBox()
        self.rolling_ball_sigma.setRange(0.1, 100.0)
        self.rolling_ball_sigma.setValue(11.0)
        self.rolling_ball_sigma.setSingleStep(0.1)
        bg_form.addRow("Gaussian smoothing (px):", self.rolling_ball_sigma)

        self.rolling_ball_projection_combo = QtWidgets.QComboBox()
        self.rolling_ball_projection_combo.addItem("Mean Projection", "mean")
        self.rolling_ball_projection_combo.addItem("Max Projection", "max")
        self.rolling_ball_projection_combo.addItem("Min Projection", "min")
        bg_form.addRow("Reference image:", self.rolling_ball_projection_combo)

        rb_button = QtWidgets.QPushButton("Compute preview…")
        rb_button.setToolTip("Rolling-ball filter the chosen projection and open the preview window.")
        rb_button.clicked.connect(bg_menu.close)
        rb_button.clicked.connect(self.rolling_background_component_from_projection)
        bg_form.addRow(rb_button)

        bg_widget_action = QtWidgets.QWidgetAction(bg_menu)
        bg_widget_action.setDefaultWidget(bg_form_widget)
        bg_menu.addAction(bg_widget_action)
        background_button.setMenu(bg_menu)

        toolbar_row = QtWidgets.QHBoxLayout()
        toolbar_row.setContentsMargins(0, 0, 0, 0)
        toolbar_row.setSpacing(4)
        toolbar_row.addWidget(add_button)
        toolbar_row.addWidget(test_seeds_button)
        toolbar_row.addWidget(background_button)
        toolbar_row.addStretch(1)
        table_layout.addLayout(toolbar_row)

        self.resonance_table = QtWidgets.QTableWidget()
        res_settings_options = [
            "Component",
            "Color",
            "Wavenumber", "Width",
            "# Seed Pixels", "Use subtracted data",
            "Use Gaussian", "Amplitude", "Remove"
        ]

        if self.color_manager is None:
            res_settings_options.remove("Color")

        self.res_settings_widget_columns = {option: i for i, option in enumerate(res_settings_options)}
        # column KEYS stay stable (presets and lookups address them by name);
        # only the header display text is shortened. Remove is an icon-only
        # column (trash button), also reachable via context menu / Ctrl+D.
        display_names = {"# Seed Pixels": "Seed pixels", "Use subtracted data": "Subtracted",
                         "Use Gaussian": "Gaussian", "Remove": ""}
        self.resonance_table.setColumnCount(len(res_settings_options))
        self.resonance_table.setHorizontalHeaderLabels(
            [display_names.get(name, name) for name in res_settings_options])
        self._refresh_spectral_column_labels()
        self.resonance_table.setAcceptDrops(True)
        self.resonance_table.setAlternatingRowColors(True)
        self.resonance_table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        # restrict to single row selection
        self.resonance_table.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        self.resonance_table.verticalHeader().setVisible(False)
        # selecting a resonance row selects the matching component's ROI
        self.resonance_table.currentCellChanged.connect(self._on_resonance_selection_changed)
        self.resonance_table.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
        self.resonance_table.customContextMenuRequested.connect(self._show_resonance_context_menu)
        self._refresh_resonance_table_layout()
        QtCore.QTimer.singleShot(0, self._refresh_resonance_table_layout)

        table_layout.addWidget(self.resonance_table, 1)

        del_shortcut = QtWidgets.QShortcut(QtGui.QKeySequence("Ctrl+D"), self.resonance_table)
        del_shortcut.activated.connect(lambda: self.remove_res_settings(self.resonance_table.currentRow()))

        # Done
        self.analysis_widget.setLayout(root)

    """
    def analyze_data(self):
        logger.info(f"{datetime.now()}: Analysis started")
        print(self.mv_analyzer.analysis_method)
        self.mv_analyzer.start_analysis()
        self.analysis_data_changed.emit(*self.get_analysis_data())
    """

    @staticmethod
    def _prefer_gpu_item_text() -> str:
        """Dropdown text for the "Prefer GPU" item, naming the detected accelerator."""
        if not torch_nmf.torch_available():
            return "Prefer GPU (PyTorch not installed)"
        accelerators = torch_devices.available_accelerators()
        if not accelerators:
            if torch_devices.device_override() == "cpu":
                return "Prefer GPU (forced to torch CPU by HS_MOSAIC_TORCH_DEVICE)"
            return "Prefer GPU (none detected: torch CPU)"
        kind = accelerators[0]
        kind_names = {"cuda": "CUDA", "mps": "Apple MPS", "xpu": "Intel XPU", "dml": "DirectML"}
        adapter = torch_devices.device_name(kind)
        label = kind_names.get(kind, kind)
        return f"Prefer GPU ({label}: {adapter})" if adapter else f"Prefer GPU ({label})"

    def _set_analyze_button_idle_state(self):
        if getattr(self, "analyze_button", None) is None:
            return
        self.analyze_button.setEnabled(True)
        self.analyze_button.setText("Run Analysis")
        if self._analyze_run_icon is not None:
            self.analyze_button.setIcon(self._analyze_run_icon)

    def _set_analyze_button_running_state(self):
        if getattr(self, "analyze_button", None) is None:
            return
        self.analyze_button.setEnabled(True)
        self.analyze_button.setText("Stop Analysis")
        if self._analyze_stop_icon is not None:
            self.analyze_button.setIcon(self._analyze_stop_icon)

    def _set_analyze_button_stopping_state(self):
        if getattr(self, "analyze_button", None) is None:
            return
        self.analyze_button.setEnabled(False)
        self.analyze_button.setText("Stopping...")
        if self._analyze_stop_icon is not None:
            self.analyze_button.setIcon(self._analyze_stop_icon)

    def _request_analysis_cancel(self):
        if not self._analysis_running or self._analysis_cancel_requested:
            return
        self._analysis_cancel_requested = True
        logger.info(
            "Analysis stop requested by user. The current solver call will finish before stopping."
        )
        self._set_analyze_button_stopping_state()

    def _cancel_analysis_if_requested(self, context: str) -> bool:
        if not self._analysis_cancel_requested:
            return False
        self._analysis_was_cancelled = True
        logger.info("Analysis cancelled by user during %s.", context)
        self._analysis_result_spectra = None
        self._analysis_result_images = None
        self._analysis_fit_info = None
        self._analysis_start_spectra = None
        return True

    def _on_analysis_thread_finished(self):
        self._analysis_running = False
        self._analysis_cancel_requested = False
        self._seed_window_pending = False
        self._seed_window_live = False
        self._set_analyze_button_idle_state()
        # The fitted H is now the more relevant thing to judge than the seeds.
        self.update_diagnostics_badges()
        if self._diagnostics_dialog is not None and self._diagnostics_dialog.isVisible():
            self._diagnostics_dialog.refresh()

    def _on_analysis_failed(self, error_text: str):
        self._last_analysis_error = error_text
        self._analysis_result_spectra = None
        self._analysis_result_images = None
        self._analysis_fit_info = None
        self._analysis_start_spectra = None
        logger.error("Analysis failed:\n%s", error_text)
        if self.analysis_widget is not None:
            # the last traceback line is the exception message itself
            lines = [line for line in str(error_text).strip().splitlines() if line.strip()]
            reason = lines[-1] if lines else "unknown error"
            QtWidgets.QMessageBox.critical(
                self.analysis_widget,
                "Analysis failed",
                f"The analysis stopped because of an error:\n\n{reason}\n\n"
                "The full traceback was written to the log.",
            )

    def analyze_data(self):
        """
        Function to start the correct analysis method based on the selected radio button.

        The function will start the analysis in a separate thread to keep the GUI responsive.
        Returns:

        """
        if self.thread_analysis.isRunning() or self._analysis_running:
            self._request_analysis_cancel()
            return

        self._analysis_cancel_requested = False
        self._analysis_was_cancelled = False
        self._analysis_result_spectra = None
        self._analysis_result_images = None
        self._analysis_fit_info = None
        self._analysis_start_spectra = None
        self._seed_window_pending = False
        self._seed_window_live = False
        self._last_analysis_error = None
        if self._analysis_series_4d is not None:
            self._begin_analysis_progress(int(self._analysis_series_4d.shape[0]))
        else:
            self._finish_analysis_progress()
        if self.nnmf_radio.isChecked():
            if self._fixed_h_mode_enabled():
                if not self.mv_analyzer.custom_nnmf_init:
                    self._finish_analysis_progress()
                    QtWidgets.QMessageBox.warning(
                        self.analysis_widget,
                        "Custom initialization required",
                        "Fixed-H NNLS mode requires custom H seeds. Enable 'Custom initialization (NNMF)' first.",
                    )
                    return
                if not self._confirm_component_seed_audit(fixed_h_mode=True):
                    self._finish_analysis_progress()
                    return
                # In fixed-H NNLS the W maps ARE the final result, so a non-1
                # W-seed downsample factor produces blurry upsampled maps.
                if not self._confirm_fixed_h_full_resolution():
                    self._finish_analysis_progress()
                    return
                fill_missing_h = self._analysis_series_4d is not None
                self._prepare_fixed_h_seed_template(show_seeds=True, fill_missing_h=fill_missing_h)
                if not fill_missing_h and not self.mv_analyzer.has_complete_H_seed_set():
                    self._finish_analysis_progress()
                    QtWidgets.QMessageBox.warning(
                        self.analysis_widget,
                        "Incomplete H seeds",
                        "Fixed-H NNLS is only available when every component has an H seed.\n\n"
                        "Add ROI/spectral H seeds for all components first.",
                    )
                    return
                if not self._confirm_component_spectra_review():
                    self._finish_analysis_progress()
                    return
            elif self.mv_analyzer.custom_nnmf_init:
                if not self._confirm_component_seed_audit(fixed_h_mode=False):
                    self._finish_analysis_progress()
                    return
                if self._use_fast_multislice_nnmf():
                    self.make_all_seeds_from_inputs(show_seeds=True)
                elif self._analysis_series_4d is not None:
                    # Regular 4D seeded NNMF should honor the user-selected W seed
                    # mode. The fixed-H helper forces NNLS abundance maps, which is
                    # only correct for fixed-H analysis modes.
                    self.make_all_seeds_from_inputs(show_seeds=True)
                else:
                    self.make_all_seeds_from_inputs(show_seeds=True)
                if not self._confirm_component_spectra_review():
                    self._finish_analysis_progress()
                    return
            else:
                # Seed-free NNMF: the analysis thread builds the start and shows it
                # in the seed window as soon as it exists (_on_seed_free_start_built),
                # as a seeded run shows its seeds. Nothing heavy runs here.
                self._seed_window_pending = True
                self._seed_window_live = False
        if self._analysis_series_4d is not None:
            self._begin_analysis_progress(int(self._analysis_series_4d.shape[0]))
        self._analysis_running = True
        self._set_analyze_button_running_state()
        self.thread_analysis.start()
        logger.info(f"{'-' * 50}")
        logger.info(f'{datetime.now()}: Analysis started')
        logger.info(f"{'-' * 50}")

    def set_analysis_series(self, data: np.ndarray | None, slice_axis_label: str = "Slice", current_slice_index: int = 0):
        if data is not None and data.ndim == 4:
            self._analysis_series_4d = np.asarray(data)
            self._analysis_series_label = str(slice_axis_label or "Slice")
            self._analysis_series_index = int(np.clip(current_slice_index, 0, self._analysis_series_4d.shape[0] - 1))
        else:
            self._analysis_series_4d = None
            self._analysis_series_label = str(slice_axis_label or "Slice")
            self._analysis_series_index = 0
        self._sync_fixed_h_mode_seed_requirements()

    def get_analysis_series_label(self) -> str:
        return self._analysis_series_label

    def _run_analysis_job(self):
        if self._cancel_analysis_if_requested("analysis startup"):
            return

        if self._use_fixed_h_nnls_only():
            self.mv_analyzer.fixed_H = np.array(self.mv_analyzer.seed_H, copy=True)
            self.mv_analyzer.fixed_W = np.array(self.mv_analyzer.seed_W, copy=True)
            self.mv_analyzer.fixed_W_2D = self.mv_analyzer.fixed_W.reshape(
                self.mv_analyzer.raw_data_3d.shape[1],
                self.mv_analyzer.raw_data_3d.shape[2],
                -1,
            ).transpose(2, 0, 1)
            self._analysis_result_spectra = np.array(self.mv_analyzer.seed_H, copy=True)
            self._analysis_result_images = np.array(self.mv_analyzer.fixed_W_2D, copy=True)
            self._analysis_fit_info = None if self.mv_analyzer.last_nnls_info is None else dict(self.mv_analyzer.last_nnls_info)
            return

        if self._analysis_series_4d is not None:
            self._run_multislice_analysis()
            return

        if self._cancel_analysis_if_requested("single-slice analysis startup"):
            return
        self.mv_analyzer.start_analysis()
        if self._cancel_analysis_if_requested("single-slice analysis completion"):
            return
        if self.mv_analyzer.analysis_method == "PCA":
            n_components = self.mv_analyzer.get_n_components()
            self._analysis_result_spectra = self.mv_analyzer.PCs[:n_components]
            self._analysis_result_images = self.mv_analyzer.pca_2DX[:n_components]
            self._analysis_fit_info = None
            self._analysis_start_spectra = None
        else:
            self._analysis_result_spectra = self.mv_analyzer.fixed_H
            self._analysis_result_images = self.mv_analyzer.fixed_W_2D
            self._analysis_fit_info = None if self.mv_analyzer.last_nnmf_info is None else dict(self.mv_analyzer.last_nnmf_info)
            self._analysis_start_spectra, self._analysis_start_init = self._last_seed_free_start_H()

    def _run_multislice_analysis(self, *, store_reference_result: bool = False):
        series = self._analysis_series_4d
        if series is None or series.ndim != 4:
            raise RuntimeError("No 4D analysis series is configured.")

        total_slices = int(series.shape[0])
        self.worker.progress.emit(0)

        analysis_method = self.mv_analyzer.analysis_method
        n_components = self.mv_analyzer.get_n_components()
        wavenumbers = None if self.wavenumbers is None else np.array(self.wavenumbers, copy=True)
        spectral_info = self.mv_analyzer.spectral_info
        custom_init = bool(self.mv_analyzer.custom_nnmf_init)
        # passed to every seedFreeNNMF call: the whole series uses the init chosen
        # when the run started, without writing it back into the analyzer (so the
        # analyzer keeps following the dropdown during the run)
        seed_free_init = self.mv_analyzer.seed_free_init
        solver = self.mv_analyzer.nnmf_solver
        backend_preference = self.mv_analyzer.nnmf_backend_preference
        w_seed_mode = self.mv_analyzer.w_seed_mode
        fixed_h_multislice_mode = bool(self._fixed_h_mode_enabled() and self._analysis_series_4d is not None)
        fast_mode = bool(self._use_fast_multislice_nnmf())
        reference_slice_index = int(np.clip(self._analysis_series_index, 0, series.shape[0] - 1))

        display_data = None if self.z3D_data is None else np.array(self.z3D_data, copy=True)
        display_seed_H = None if self.mv_analyzer.seed_H is None else np.array(self.mv_analyzer.seed_H, copy=True)
        display_seed_H_bg = None if self.mv_analyzer.seed_H_background_flag is None else np.array(self.mv_analyzer.seed_H_background_flag, copy=True)
        display_seed_W = None if self.mv_analyzer.seed_W is None else np.array(self.mv_analyzer.seed_W, copy=True)
        display_H_seed_scale_state = self.mv_analyzer.capture_H_seed_scale_state()
        fixed_seed_W = {comp: np.array(seed, copy=True) for comp, seed in self._fixed_seed_W.items()}

        spectra_per_slice = []
        images_per_slice = []
        reference_result = None
        fit_info_per_slice: list[dict | None] | None = [] if analysis_method != "PCA" else None
        reference_fit_info = None
        # seed-free runs: the start H of every NNMF slice (or of the reference slice in fast mode)
        start_spectra_per_slice: list[np.ndarray | None] = []
        reference_start_H = None

        try:
            if fast_mode:
                logger.info(
                    "4D hybrid NNMF/NNLS mode enabled: running full NNMF on %s %s and "
                    "reusing the resulting H for fixed-H W reconstruction on the remaining slices.",
                    self._analysis_series_label.lower(),
                    reference_slice_index + 1,
                )
                reference_slice = np.array(series[reference_slice_index], copy=True)
                self.z3D_data = reference_slice
                self.mv_analyzer.update_image_data(reference_slice, n_components, wavenumbers)
                if spectral_info is not None:
                    self.mv_analyzer.update_spectral_info(spectral_info)
                self.mv_analyzer.set_custom_nnmf_init(custom_init)
                self.mv_analyzer.set_nnmf_solver(solver)
                self.mv_analyzer.set_nnmf_backend_preference(backend_preference)
                self.mv_analyzer.set_W_seed_mode(w_seed_mode)
                self._update_multislice_modified_data(reference_slice)

                if custom_init:
                    self.mv_analyzer.seed_H = None if display_seed_H is None else np.array(display_seed_H, copy=True)
                    self.mv_analyzer.seed_H_background_flag = None if display_seed_H_bg is None else np.array(display_seed_H_bg, copy=True)
                    self.mv_analyzer.restore_H_seed_scale_state(display_H_seed_scale_state)
                    self.mv_analyzer.seed_W = None
                    self.mv_analyzer._W_prepared = False
                    self._prepare_H_seeds_for_current_scale_mode()
                    self.mv_analyzer.estimate_W_seed_matrix_from_H(
                        overwrite=True,
                        skip_components=fixed_seed_W.keys(),
                    )
                    self._set_up_missing_W_seeds_for_current_scale_mode(skip_spectral_info=True)
                    if self.mv_analyzer.seed_W is None:
                        self.mv_analyzer.seed_W = np.zeros((self.mv_analyzer.data_2d.shape[0], n_components), dtype=np.float32)
                    for comp, fixed_W in fixed_seed_W.items():
                        if 0 <= comp < n_components and fixed_W.shape[0] == self.mv_analyzer.seed_W.shape[0]:
                            self.mv_analyzer.seed_W[:, comp] = fixed_W
                    self.mv_analyzer._W_prepared = self.mv_analyzer._all_columns_seeded(self.mv_analyzer.seed_W)
                    self.mv_analyzer.NNMF(skip_seed_fining=True)
                else:
                    # the reference slice is the displayed one: show its start
                    self._seed_window_pending, self._seed_window_live = True, False
                    self.mv_analyzer.seedFreeNNMF(init=seed_free_init)
                    reference_start_H, _ = self._last_seed_free_start_H()

                if self._cancel_analysis_if_requested(f"reference {self._analysis_series_label.lower()}"):
                    return

                if store_reference_result:
                    self._apply_fixed_W_overrides_to_results(fixed_seed_W)
                reference_result = {
                    "H": np.array(self.mv_analyzer.fixed_H[:n_components], copy=True),
                }
                if store_reference_result:
                    reference_result["W"] = np.array(self.mv_analyzer.fixed_W_2D[:n_components], copy=True)
                    reference_fit_info = None if self.mv_analyzer.last_nnmf_info is None else dict(self.mv_analyzer.last_nnmf_info)

            for slice_index in range(series.shape[0]):
                if self._cancel_analysis_if_requested(
                        f"{self._analysis_series_label.lower()} {slice_index + 1}/{series.shape[0]} startup"
                ):
                    # user pressed stop
                    return

                slice_data = np.array(series[slice_index], copy=True)
                logger.info("Running %s on %s %s/%s", analysis_method, self._analysis_series_label.lower(), slice_index + 1, series.shape[0])

                if (
                        fast_mode
                        and store_reference_result
                        and slice_index == reference_slice_index
                        and reference_result is not None
                ):
                    # unused path per default kwarg: stores fixed H result immediately and does not rerun nnmf
                    spectra_per_slice.append(np.array(reference_result["H"], copy=True))
                    images_per_slice.append(np.array(reference_result["W"], copy=True))
                    if fit_info_per_slice is not None:
                        fit_info_per_slice.append(None if reference_fit_info is None else dict(reference_fit_info))
                    self.worker.progress.emit(int(round(100.0 * (slice_index + 1) / max(1, total_slices))))
                    continue

                self.z3D_data = slice_data
                self.mv_analyzer.update_image_data(slice_data, n_components, wavenumbers)
                if spectral_info is not None:
                    self.mv_analyzer.update_spectral_info(spectral_info)
                self.mv_analyzer.set_custom_nnmf_init(custom_init)
                self.mv_analyzer.set_nnmf_solver(solver)
                self.mv_analyzer.set_nnmf_backend_preference(backend_preference)
                self.mv_analyzer.set_W_seed_mode(w_seed_mode)
                self._update_multislice_modified_data(slice_data)

                if analysis_method == "PCA":
                    self.mv_analyzer.PCA()
                    if self._cancel_analysis_if_requested(
                            f"{self._analysis_series_label.lower()} {slice_index + 1}/{series.shape[0]} PCA"
                    ):
                        return
                    spectra_per_slice.append(np.array(self.mv_analyzer.PCs[:n_components], copy=True))
                    images_per_slice.append(np.array(self.mv_analyzer.pca_2DX[:n_components], copy=True))
                    self.worker.progress.emit(int(round(100.0 * (slice_index + 1) / max(1, total_slices))))
                    continue

                if fixed_h_multislice_mode:
                    # use the displayed seeds, calculate W abundance map and run NNLS
                    seed_result = self._build_fixed_h_seed_result(
                        H_template=display_seed_H,
                        H_background_template=display_seed_H_bg,
                        H_scale_state_template=display_H_seed_scale_state,
                        fixed_seed_W=fixed_seed_W,
                    )
                    if self._cancel_analysis_if_requested(
                            f"{self._analysis_series_label.lower()} {slice_index + 1}/{series.shape[0]} fixed-H reconstruction"
                    ):
                        return
                    spectra_per_slice.append(np.array(seed_result["H"][:n_components], copy=True))
                    images_per_slice.append(np.array(seed_result["W"][:n_components], copy=True))
                    if fit_info_per_slice is not None:
                        fit_info_per_slice.append(
                            None if self.mv_analyzer.last_nnls_info is None else dict(self.mv_analyzer.last_nnls_info)
                        )
                    self.worker.progress.emit(int(round(100.0 * (slice_index + 1) / max(1, total_slices))))
                    continue

                if fast_mode:
                    # Hybrid mode must solve one consistent fixed-H NNLS problem on
                    # the current slice. Reusing the generic seed-building path here
                    # is incorrect because that path may mix raw and processed data
                    # per component when it rebuilds W from H.
                    #
                    # The reference H comes from NNMF, and NNMF is fit on
                    # self.data_2d (raw slice data), so reuse the same raw-data
                    # convention for the fixed-H solve.
                    self.mv_analyzer.solve_fixed_H_nnls(
                        H_matrix=reference_result["H"],
                        use_processed_data=False,
                        source_key=f"hybrid-fixed-h-raw-{slice_index + 1}",
                    )
                    if self._cancel_analysis_if_requested(
                            f"{self._analysis_series_label.lower()} {slice_index + 1}/{series.shape[0]} hybrid NNLS"
                    ):
                        return
                    spectra_per_slice.append(np.array(self.mv_analyzer.fixed_H[:n_components], copy=True))
                    images_per_slice.append(np.array(self.mv_analyzer.fixed_W_2D[:n_components], copy=True))

                    hybrid_fit_info = None if self.mv_analyzer.last_nnls_info is None else dict(self.mv_analyzer.last_nnls_info)
                    if fit_info_per_slice is not None:
                        fit_info_per_slice.append(hybrid_fit_info)
                    self.worker.progress.emit(int(round(100.0 * (slice_index + 1) / max(1, total_slices))))
                    continue

                if custom_init:
                    self.mv_analyzer.seed_H = None if display_seed_H is None else np.array(display_seed_H, copy=True)
                    self.mv_analyzer.seed_H_background_flag = None if display_seed_H_bg is None else np.array(display_seed_H_bg, copy=True)
                    # restore metadata
                    self.mv_analyzer.restore_H_seed_scale_state(display_H_seed_scale_state)
                    self.mv_analyzer.seed_W = None
                    self.mv_analyzer._W_prepared = False
                    self._prepare_H_seeds_for_current_scale_mode()
                    self.mv_analyzer.estimate_W_seed_matrix_from_H(
                        overwrite=True,
                        skip_components=fixed_seed_W.keys(),
                    )
                    self._set_up_missing_W_seeds_for_current_scale_mode(skip_spectral_info=True)
                    if self.mv_analyzer.seed_W is None:
                        self.mv_analyzer.seed_W = np.zeros((self.mv_analyzer.data_2d.shape[0], n_components), dtype=np.float32)
                    for comp, fixed_W in fixed_seed_W.items():
                        if 0 <= comp < n_components and fixed_W.shape[0] == self.mv_analyzer.seed_W.shape[0]:
                            self.mv_analyzer.seed_W[:, comp] = fixed_W
                    self.mv_analyzer._W_prepared = self.mv_analyzer._all_columns_seeded(self.mv_analyzer.seed_W)
                    self.mv_analyzer.NNMF(skip_seed_fining=True)
                else:
                    # show the start of the displayed slice only
                    self._seed_window_pending = slice_index == reference_slice_index
                    self._seed_window_live = False
                    self.mv_analyzer.seedFreeNNMF(init=seed_free_init)
                    start_spectra_per_slice.append(self._last_seed_free_start_H()[0])

                if self._cancel_analysis_if_requested(
                        f"{self._analysis_series_label.lower()} {slice_index + 1}/{series.shape[0]} NNMF"
                ):
                    return
                spectra_per_slice.append(np.array(self.mv_analyzer.fixed_H[:n_components], copy=True))
                images_per_slice.append(np.array(self.mv_analyzer.fixed_W_2D[:n_components], copy=True))
                if fit_info_per_slice is not None:
                    fit_info_per_slice.append(
                        None if self.mv_analyzer.last_nnmf_info is None else dict(self.mv_analyzer.last_nnmf_info)
                    )
                self.worker.progress.emit(int(round(100.0 * (slice_index + 1) / max(1, total_slices))))

            self._analysis_result_spectra = np.stack(spectra_per_slice, axis=0)
            self._analysis_result_images = np.stack(images_per_slice, axis=0)
            self._analysis_fit_info = fit_info_per_slice
            if analysis_method != "PCA" and not custom_init and not fixed_h_multislice_mode:
                self._analysis_start_init = seed_free_init
                if fast_mode:
                    # every slice is reconstructed from the reference slice's fit
                    self._analysis_start_spectra = reference_start_H
                elif (len(start_spectra_per_slice) == len(spectra_per_slice)
                      and all(h is not None for h in start_spectra_per_slice)):
                    self._analysis_start_spectra = np.stack(start_spectra_per_slice, axis=0)
            self.worker.progress.emit(100)
        finally:
            if display_data is not None:
                self.z3D_data = display_data
                self.mv_analyzer.update_image_data(display_data, n_components, wavenumbers)
                if spectral_info is not None:
                    self.mv_analyzer.update_spectral_info(spectral_info)
                self.mv_analyzer.set_custom_nnmf_init(custom_init)
                self.mv_analyzer.set_nnmf_solver(solver)
                self.mv_analyzer.set_nnmf_backend_preference(backend_preference)
                self.mv_analyzer.set_W_seed_mode(w_seed_mode)
                self._update_multislice_modified_data(display_data)
                self.mv_analyzer.seed_H = None if display_seed_H is None else np.array(display_seed_H, copy=True)
                self.mv_analyzer.seed_H_background_flag = None if display_seed_H_bg is None else np.array(display_seed_H_bg, copy=True)
                self.mv_analyzer.restore_H_seed_scale_state(display_H_seed_scale_state)
                self.mv_analyzer.seed_W = None if display_seed_W is None else np.array(display_seed_W, copy=True)
                self.mv_analyzer._W_prepared = self.mv_analyzer._all_columns_seeded(self.mv_analyzer.seed_W)

    def _prepare_fixed_h_seed_template(self, show_seeds: bool = True, fill_missing_h: bool = True):
        """
        Build the reusable H/fixed-W seed template once on the currently displayed slice.
        This deliberately skips the full W construction because fixed-H modes rebuild or
        solve W separately afterwards.
        """
        progress_started = not self._seed_building
        previous_callback = getattr(self.mv_analyzer, "responsiveness_callback", None)
        self.mv_analyzer.set_responsiveness_callback(self._pump_seed_build_events)
        if progress_started:
            self._begin_seed_building_progress()
        try:
            self._prepare_fixed_h_seed_template_impl(
                show_seeds=show_seeds,
                fill_missing_h=fill_missing_h,
            )
        finally:
            self.mv_analyzer.set_responsiveness_callback(previous_callback)
            if progress_started:
                self._finish_seed_building_progress()

    def _prepare_fixed_h_seed_template_impl(self, show_seeds: bool = True, fill_missing_h: bool = True):
        self._ensure_nnls_seed_mode_selected()
        self._fixed_seed_W = {}
        self._fixed_seed_W_counts = {}

        self.reload_H_seeds_from_rois()
        logger.info("Processing reusable H seeds for fixed-H analysis modes")
        _, _, seed_pixels = self._make_W_seeds_from_spectral_info(make_H_seeds=True, debug_mode=False)

        if fill_missing_h:
            logger.info('Ensuring all H seeds are available before per-slice W reconstruction.')
            self.mv_analyzer.set_up_missing_H_seeds()

        if not show_seeds:
            self._finalize_H_seeds_for_current_scale_mode()
            return

        seed_result = self._build_fixed_h_seed_result(
            H_template=self.mv_analyzer.seed_H,
            H_background_template=self.mv_analyzer.seed_H_background_flag,
            fixed_seed_W=self._fixed_seed_W,
        )
        self.show_seed_window(seed_result["W"].transpose(1, 2, 0), seed_result["H"], seed_pixels)

    def _fixed_h_mode_enabled(self) -> bool:
        return bool(
            self.nnmf_radio.isChecked()
            and self.fixed_h_nnls_only_check is not None
            and self.fixed_h_nnls_only_check.isChecked()
        )

    def _use_fixed_h_nnls_only(self) -> bool:
        return self._fixed_h_mode_enabled() and self._analysis_series_4d is None

    def _use_fast_multislice_nnmf(self) -> bool:
        return bool(
            self.nnmf_radio.isChecked()
            and not self._fixed_h_mode_enabled()
            and self.fast_multislice_nnmf_check is not None
            and self.fast_multislice_nnmf_check.isChecked()
            and self._analysis_series_4d is not None
        )

    def _sync_fixed_h_mode_seed_requirements(self, state=None):
        fixed_h_mode = self._fixed_h_mode_enabled()
        if fixed_h_mode:
            self._ensure_nnls_seed_mode_selected()
            self._set_overwrite_W_from_H(True, force_checkbox=True)
        if self.w_seed_mode_dropdown is not None:
            self.w_seed_mode_dropdown.setEnabled(not fixed_h_mode)
        if self.overwrite_W_from_H_check is not None:
            self.overwrite_W_from_H_check.setEnabled(not fixed_h_mode)
            if fixed_h_mode:
                self.overwrite_W_from_H_check.setToolTip(
                    "Fixed-H NNLS always rebuilds W maps from the fixed H basis."
                )
            else:
                self.overwrite_W_from_H_check.setToolTip(
                    "If enabled, H-based W estimation replaces existing spectral W seeds "
                    "(not the fixed W seeds from results or rolling-ball). "
                    "If disabled, it only fills missing W columns."
                )
        if self.fast_multislice_nnmf_check is not None:
            self.fast_multislice_nnmf_check.setEnabled(
                self.nnmf_radio.isChecked() and not fixed_h_mode and self._analysis_series_4d is not None
            )

    def _confirm_fixed_h_full_resolution(self) -> bool:
        """Warn before a fixed-H NNLS run when W-seed downsampling is active.

        In fixed-H NNLS the W abundance maps are the FINAL result, not a seed
        that NMF later refines. A W-seed downsample factor > 1 therefore makes
        the GUI compute those maps on a 1/factor² copy of the data and
        bilinear-upsample them back, so they come out visibly blurry. Offer to
        reset the factor to 1 for full-resolution maps.

        Returns False only if the user chooses to cancel the run.
        """
        factor = int(getattr(self.mv_analyzer, "w_seed_downsample_factor", 1))
        if factor <= 1:
            return True

        box = QtWidgets.QMessageBox(self.analysis_widget)
        box.setIcon(QtWidgets.QMessageBox.Warning)
        box.setWindowTitle("W-seed downsample active in Fixed-H NNLS")
        box.setText(
            f"The W-seed downsample factor is set to {factor}.\n\n"
            "In Fixed-H NNLS mode the W abundance maps are the final result, "
            "not just a seed for NMF to refine. With this factor they are "
            f"computed on a 1/{factor}²-resolution copy of the data and "
            "bilinear-upsampled back, so the maps will look blurry."
        )
        box.setInformativeText("Set the W-seed downsample to 1 for full-resolution maps?")
        set_btn = box.addButton("Set to 1 (recommended)", QtWidgets.QMessageBox.AcceptRole)
        keep_btn = box.addButton(f"Keep {factor} (blurry)", QtWidgets.QMessageBox.DestructiveRole)
        cancel_btn = box.addButton(QtWidgets.QMessageBox.Cancel)
        box.setDefaultButton(set_btn)
        box.exec_()

        clicked = box.clickedButton()
        if clicked is cancel_btn:
            return False
        if clicked is set_btn:
            # Update via the spinbox so the GUI and the analyzer stay in sync;
            # the valueChanged signal forwards to set_w_seed_downsample_factor.
            if getattr(self, "w_seed_ds_spinbox", None) is not None:
                self.w_seed_ds_spinbox.setValue(1)
            else:
                self.mv_analyzer.set_w_seed_downsample_factor(1)
        # "Keep" falls through and proceeds with the downsampled maps.
        return True

    def _set_overwrite_W_from_H(self, state, force_checkbox: bool = False):
        self._overwrite_existing_W_from_H = bool(state)
        if force_checkbox and self.overwrite_W_from_H_check is not None:
            blocker = QtCore.QSignalBlocker(self.overwrite_W_from_H_check)
            self.overwrite_W_from_H_check.setChecked(self._overwrite_existing_W_from_H)
            del blocker

    def _ensure_nnls_seed_mode_selected(self):
        target_label = "NNLS abundance map"
        if self.w_seed_mode_dropdown is not None:
            for idx in range(self.w_seed_mode_dropdown.count()):
                if self.w_seed_mode_dropdown.itemData(idx) == target_label:
                    if self.w_seed_mode_dropdown.currentIndex() != idx:
                        blocker = QtCore.QSignalBlocker(self.w_seed_mode_dropdown)
                        self.w_seed_mode_dropdown.setCurrentIndex(idx)
                        del blocker
                    break
        self.mv_analyzer.set_W_seed_mode(target_label)

    def _finalize_H_seeds_for_current_scale_mode(self):
        if self._normalize_H_to_unity:
            scales = self.mv_analyzer.apply_H_seed_unity_normalization()
            if scales is not None:
                logger.info("Normalized H seed spectra to unity with original max scale factors: %s", scales)
            return
        self.mv_analyzer.clear_H_seed_scale_reference()

    def _prepare_H_seeds_for_current_scale_mode(self):
        if self._normalize_H_to_unity:
            if not self.mv_analyzer.has_complete_H_seed_set():
                logger.info("Completing H seeds before unity normalization.")
                self.mv_analyzer.set_up_missing_H_seeds()
            self._finalize_H_seeds_for_current_scale_mode()
            return
        self.mv_analyzer.clear_H_seed_scale_reference()

    def _set_up_missing_W_seeds_for_current_scale_mode(
            self,
            skip_spectral_info: bool = True,
            normalize_w_seed: bool = True,
    ) -> bool:
        """
        Calculates W seed and always fills up the complementary H. Per default using residual data for H
        and afterwards fill the W seed with the selected W map from H mode
        """
        # calculates the W seeds either from spectral info or the actual NNMF abundance map,
        # per default normalization would scale W maps to unity, which requires less NNMF iterations
        # if H contrains real spectral scale
        return self.mv_analyzer.set_up_missing_W_seeds(
            skip_spectral_info=skip_spectral_info,
            fill_H_seed=True,
            normalize_w_seed=normalize_w_seed,
            h_seed_finalizer=self._finalize_H_seeds_for_current_scale_mode if self._normalize_H_to_unity else None,
        )

    def _set_normalize_H_to_unity(self, state):
        self._normalize_H_to_unity = bool(state)
        if self.roi_manager is not None and hasattr(self.roi_manager, "set_roi_plot_normalize_to_unity"):
            self.roi_manager.set_roi_plot_normalize_to_unity(self._normalize_H_to_unity)

    def _build_fixed_h_seed_result(
            self,
            *,
            H_template: np.ndarray | None,
            H_background_template: np.ndarray | None,
            H_scale_state_template: HSeedScaleState | None = None,
            fixed_seed_W: dict[int, np.ndarray] | None = None,
    ) -> dict:
        """
        NNLS pathway: builds W maps from H
        """
        self._ensure_nnls_seed_mode_selected()
        self.mv_analyzer.seed_H = None if H_template is None else np.array(H_template, copy=True)
        self.mv_analyzer.seed_H_background_flag = None if H_background_template is None else np.array(H_background_template, copy=True)
        # bookkeeping in mv analyzer
        self.mv_analyzer.restore_H_seed_scale_state(H_scale_state_template)
        self.mv_analyzer.seed_W = None
        self.mv_analyzer._W_prepared = False
        # unity scaling if enabled
        self._prepare_H_seeds_for_current_scale_mode()
        # calculate the abundance maps
        self._rebuild_W_seeds_from_H(
            overwrite_existing=True,
            normalize_w_seed=False,
        )
        # Fill remaining W columns. If this creates late residual H rows while
        # unity normalization is active, the helper normalizes H before the
        # W estimate for those newly available rows.
        self._set_up_missing_W_seeds_for_current_scale_mode(
            skip_spectral_info=True,
            normalize_w_seed=False,
        )
        if self.mv_analyzer.seed_W is None:
            self.mv_analyzer.seed_W = np.zeros((self.mv_analyzer.data_2d.shape[0], self.mv_analyzer.get_n_components()), dtype=np.float32)
        for comp, fixed_W in (fixed_seed_W or {}).items():
            if 0 <= comp < self.mv_analyzer.seed_W.shape[1] and fixed_W.shape[0] == self.mv_analyzer.seed_W.shape[0]:
                self.mv_analyzer.seed_W[:, comp] = fixed_W
        self.mv_analyzer._W_prepared = self.mv_analyzer._all_columns_seeded(self.mv_analyzer.seed_W)
        self._log_last_nnls_summary()
        return {
            "H": np.array(self.mv_analyzer.seed_H, copy=True),
            "W": self.mv_analyzer.seed_W.reshape(
                self.mv_analyzer.raw_data_3d.shape[1],
                self.mv_analyzer.raw_data_3d.shape[2],
                -1,
            ).transpose(2, 0, 1),
        }

    def _log_last_nnls_summary(self):
        info = getattr(self.mv_analyzer, "last_nnls_info", None)
        if not info:
            logger.info("NNLS finished without an available backend summary.")
            return

        backend = info.get("backend", "unknown")
        algorithm = info.get("algorithm", "nnls")
        source = info.get("source", "unknown")
        final_error = info.get("final_error")
        relative_error = info.get("relative_error")
        tol = info.get("tol")
        cache_hit = bool(info.get("cache_hit", False))
        n_iter = info.get("n_iter")
        max_chunk_iter = info.get("max_chunk_iter")
        mean_chunk_iter = info.get("mean_chunk_iter")

        logger.info(
            "NNLS finished: backend=%s, algorithm=%s, source=%s, cache_hit=%s, final_error=%s, relative_error=%s, tol=%s",
            backend,
            algorithm,
            source,
            cache_hit,
            final_error,
            relative_error,
            tol,
        )
        if n_iter is not None:
            logger.info("NNLS iterations: %s", n_iter)
        if max_chunk_iter is not None:
            logger.info("NNLS max chunk iterations: %s", max_chunk_iter)
        if mean_chunk_iter is not None:
            logger.info("NNLS mean chunk iterations: %s", mean_chunk_iter)

    def _apply_fixed_W_overrides_to_results(self, fixed_seed_W: dict[int, np.ndarray]):
        if not fixed_seed_W or self.mv_analyzer.fixed_W is None:
            return
        updated = False
        for comp, fixed_W in fixed_seed_W.items():
            if 0 <= comp < self.mv_analyzer.fixed_W.shape[1] and fixed_W.shape[0] == self.mv_analyzer.fixed_W.shape[0]:
                self.mv_analyzer.fixed_W[:, comp] = fixed_W
                updated = True
        if updated:
            self.mv_analyzer.fixed_W_2D = self.mv_analyzer.reshape_2d_3d_mv_data(self.mv_analyzer.fixed_W)

    def _update_multislice_modified_data(self, slice_data: np.ndarray):
        subtract_row = None
        for row in range(self.roi_manager.roi_table.rowCount()):
            sub_cb = self.roi_manager.roi_table.cellWidget(row, self.roi_manager.widget_columns["Subtract"])
            if sub_cb is not None and sub_cb.isChecked():
                subtract_row = row
                break
        if subtract_row is None:
            self.mv_analyzer.update_resonance_image_data(np.array([]))
            return

        roi = self.roi_manager.rois[subtract_row] if subtract_row < len(self.roi_manager.rois) else None
        if roi is None:
            self.mv_analyzer.update_resonance_image_data(np.array([]))
            return

        try:
            z_stack = roi.getArrayRegion(
                slice_data,
                self.roi_manager.image_view.imageItem,
                axes=(2, 1),
                returnMappedCoords=False,
            )
            if z_stack is None or z_stack.size == 0:
                self.mv_analyzer.update_resonance_image_data(np.array([]))
                return
            spectral_background = np.mean(z_stack, axis=(1, 2))
            tiled_background = spectral_background[:, np.newaxis, np.newaxis]
            subtracted_data = slice_data - tiled_background
            subtracted_data[subtracted_data <= 0] = sys.float_info.epsilon
            self.mv_analyzer.update_resonance_image_data(subtracted_data)
        except Exception as exc:
            logger.warning("Could not update per-slice processed data for 4D analysis. Falling back to raw data. Error: %s", exc)
            self.mv_analyzer.update_resonance_image_data(np.array([]))

    def _handle_component_count_changed(self, n_components: int):
        self.mv_analyzer.update_components(n_components)
        self.update_diagnostics_badges()

    # ------------------------------------------------------------------
    # Unmixing diagnostics
    # ------------------------------------------------------------------

    def _diagnostics_cube(self) -> np.ndarray | None:
        """Spectral cube ``(channels, height, width)`` the diagnostics run on."""
        cube = getattr(self.mv_analyzer, "raw_data_3d", None)
        if cube is None:
            return None
        cube = np.asarray(cube)
        return cube if cube.ndim == 3 else None

    def _diagnostics_spectra(self) -> tuple[np.ndarray | None, str]:
        """Spectra to judge: the fitted H when there is one, else the ROI seeds.

        Pre-analysis the ROI table is the live source of truth; the
        analyzer's ``seed_H`` is only filled once an analysis run calls
        ``reload_H_seeds_from_rois``. The analyzer seeds remain as a last
        resort for scripted use where they are set directly.
        """
        fixed_H = getattr(self.mv_analyzer, "fixed_H", None)
        if fixed_H is not None and np.asarray(fixed_H).size:
            return np.asarray(fixed_H), "NNMF result (H)"
        table_H = self._seed_H_from_roi_table()
        if table_H is not None:
            return table_H, "ROI table seeds"
        seed_H = getattr(self.mv_analyzer, "seed_H", None)
        if seed_H is not None and np.asarray(seed_H).size and np.any(np.abs(seed_H) > 0):
            return np.asarray(seed_H), "analyzer seeds (H)"
        return None, "no spectra"

    def _seed_H_from_roi_table(self) -> np.ndarray | None:
        """Assemble the seed spectra directly from the ROI table.

        Mirrors the component parsing of ``reload_H_seeds_from_rois`` but
        never touches analyzer state and never pops warning boxes: the badge
        has to stay silent and safe. Unseeded components stay zero rows, which
        the separability report flags as ``empty``.
        """
        mv = getattr(self, "mv_analyzer", None)
        if self.roi_manager is None or mv is None:
            return None
        try:
            curves = self.roi_manager.get_roi_mean_curves()
        except Exception:
            logger.debug("Diagnostics: reading ROI mean curves failed", exc_info=True)
            return None
        if not curves:
            return None
        n = mv.get_n_components()
        H = None
        for seed in curves:
            component_index = seed.get("component")
            if component_index is None:
                try:
                    component_index = int(str(seed["resonance"]).strip("Component ")) - 1
                except (KeyError, ValueError):
                    continue
            spectrum = np.asarray(seed.get("H"), dtype=np.float64).ravel()
            if not (0 <= component_index < n) or spectrum.size == 0:
                continue
            if H is None:
                H = np.zeros((n, spectrum.size))
            if spectrum.size == H.shape[1]:
                H[component_index] = spectrum
        if H is None or not np.any(np.abs(H) > 0):
            return None
        return H

    def compute_current_separability(self):
        """Separability of the current component spectra, or ``None``.

        Cheap enough to call on every change: ``H`` is (components x channels).
        """
        H, _ = self._diagnostics_spectra()
        if H is None:
            return None
        H = np.asarray(H)
        if H.ndim != 2 or H.shape[0] == 0:
            return None
        labels = [self.roi_manager.get_component_label(i) for i in range(H.shape[0])]
        return separability(H, labels=labels)

    def _diagnostics_noise(self) -> dict | None:
        """Per-channel noise sigma from the Background-flagged spatial ROIs.

        Background regions are what a user marks anyway, and a signal-free
        region is exactly what a direct noise estimate needs, so the Background
        checkbox doubles as the noise flag. Dummy rows (loaded spectra,
        Gaussian models) carry no spatial region and are skipped. Pixels come
        from the raw data: subtraction would add its own noise to the estimate.
        """
        rm = self.roi_manager
        if rm is None or rm.raw_data is None:
            return None
        blocks: list[np.ndarray] = []
        names: list[str] = []
        for row, roi in enumerate(rm.rois):
            try:
                box = rm.roi_table.cellWidget(row, rm.widget_columns["Background"])
                if box is None or not box.isChecked():
                    continue
                if hasattr(roi, "spectrum_data"):
                    continue
                region = roi.getArrayRegion(rm.raw_data, rm.image_view.imageItem, axes=(2, 1))
                if region is None or region.size == 0:
                    continue
                region = np.asarray(region, dtype=np.float64)
                blocks.append(region.reshape(region.shape[0], -1).T)
                name_widget = rm.roi_table.cellWidget(row, rm.widget_columns["Name"])
                names.append(name_widget.text() if name_widget is not None else f"row {row + 1}")
            except Exception:
                logger.debug("Diagnostics: skipping background ROI in row %d", row, exc_info=True)
        if not blocks:
            return None
        pixels = np.concatenate(blocks, axis=0)
        sigma = noise_sigma_from_pixels(pixels)
        if not np.isfinite(sigma).any():
            return None
        return {"sigma": sigma, "label": ", ".join(names), "n_pixels": int(pixels.shape[0])}

    def open_diagnostics(self, tab_index: int = UnmixingDiagnosticsDialog.DATASET_TAB) -> None:
        """Open (or raise) the shared unmixing diagnostics dialog."""
        if self._diagnostics_dialog is None:
            self._diagnostics_dialog = UnmixingDiagnosticsDialog(
                parent=self.analysis_widget,
                cube_getter=self._diagnostics_cube,
                spectra_getter=self._diagnostics_spectra,
                label_getter=self.roi_manager.get_component_label,
                color_getter=self.roi_manager.get_color_rgba,
                noise_getter=self._diagnostics_noise,
            )
        self._diagnostics_dialog.open_on(tab_index)
        self.update_diagnostics_badges()

    def update_diagnostics_badges(self) -> None:
        """Refresh the inline diagnostics badges.

        Separability is recomputed every time because ``H`` is small. The
        dataset SVD is not: it only appears once the user has opened the dialog,
        so loading data never pays for an SVD nobody asked for.
        """
        sep = self.compute_current_separability()
        parts: list[str] = []
        colors: list[str] = []

        rank = self._diagnostics_dialog.cached_rank() if self._diagnostics_dialog else None
        if rank is not None:
            text, color = rank_badge(rank, self.mv_analyzer.get_n_components())
            parts.append(text)
            colors.append(color)

        if sep is not None:
            text, color = separability_badge(sep)
            parts.append(text)
            colors.append(color)

        if not parts:
            parts.append("Diagnostics: not computed")

        # Red beats amber beats green, so the badge always shows the worst news.
        severity = {"#d05050": 3, "#d0a030": 2, "#3faa60": 1}
        color = max(colors, key=lambda c: severity.get(c, 0)) if colors else "#909090"

        badge = getattr(self, "diagnostics_badge", None)
        if badge is not None:
            apply_badge(badge, (" · ".join(parts), color))
        if self.roi_manager is not None:
            self.roi_manager.update_diagnostics_badge(sep)

    def import_current_result_component(self, target: str, component_index: int, slice_index: int = 0) -> bool:
        """
        Main input point to set ROIs with dummy data for W and H in the ROI Manager.
        Works with references of the NNMF result `fixed_W` and `fixed_H`.
        These dummy ROIs will be evaluated during the subsequent seed generation process.
        """
        mode = (target or "").strip().lower()
        if mode not in {"h", "w", "both"}:
            logger.warning('Unknown result-to-seed target requested: %s', target)
            return False

        fixed_H = self._analysis_result_spectra
        fixed_W_images = self._analysis_result_images
        if fixed_H is None or fixed_W_images is None:
            fixed_H = self.mv_analyzer.fixed_H
            fixed_W = self.mv_analyzer.fixed_W
        else:
            fixed_H = np.asarray(fixed_H)
            fixed_W_images = np.asarray(fixed_W_images)
            if fixed_H.ndim == 3:
                slice_index = int(np.clip(slice_index, 0, fixed_H.shape[0] - 1))
                fixed_H = fixed_H[slice_index]
            if fixed_W_images.ndim == 4:
                slice_index = int(np.clip(slice_index, 0, fixed_W_images.shape[0] - 1))
                fixed_W = fixed_W_images[slice_index].reshape(fixed_W_images.shape[1], -1).T
            else:
                fixed_W = fixed_W_images.reshape(fixed_W_images.shape[0], -1).T

        if fixed_H is None or fixed_W is None:
            QtWidgets.QMessageBox.warning(
                self.analysis_widget,
                "No NNMF result available",
                "Run NNMF first before copying the current result into the seed initialization.",
            )
            return False

        expected_H_shape = (self.mv_analyzer.get_n_components(), self.mv_analyzer.raw_data_3d.shape[0])
        expected_W_shape = (self.mv_analyzer.data_2d.shape[0], self.mv_analyzer.get_n_components())
        fixed_H = np.asarray(fixed_H, dtype=np.float64)
        fixed_W = np.asarray(fixed_W, dtype=np.float64)
        if fixed_H.shape != expected_H_shape or fixed_W.shape != expected_W_shape:
            QtWidgets.QMessageBox.warning(
                self.analysis_widget,
                "Result/seed shape mismatch",
                "The current NNMF result no longer matches the loaded dataset or component count.",
            )
            logger.warning(
                'Cannot promote current results to seeds because of shape mismatch: H %s vs %s, W %s vs %s.',
                fixed_H.shape,
                expected_H_shape,
                fixed_W.shape,
                expected_W_shape,
            )
            return False

        if not 0 <= component_index < expected_H_shape[0]:
            QtWidgets.QMessageBox.warning(
                self.analysis_widget,
                "Invalid component",
                f"Component {component_index + 1} is outside the current NNMF result range.",
            )
            return False

        if mode == "w":
            spectrum_name = f"Result W{component_index}"
        elif mode == "both":
            spectrum_name = f"Result H+W {component_index}"
        else:
            spectrum_name = f"Result H{component_index}"
        self.roi_manager.add_dummy_roi(
            spectrum_data=fixed_H[component_index],
            component_number=component_index + 1,
            spectrum_name=spectrum_name,
            fixed_W=fixed_W[:, component_index] if mode in {"w", "both"} else None,
            seed_H_enabled=(mode != "w"),
            result_seed_dummy=False,
        )
        logger.info('Imported NNMF result component %s as %s dummy ROI.', component_index, mode)
        return True

    def make_all_seeds_from_inputs(self, show_seeds=True):
        """
        1. Reload H seeds from ROIs
        2. Process spectral info (initialize also H components from it that are not yet defined via seed pixels)
        3. Rebuild W seeds from the chosen H-to-W method wherever an H seed exists
           or only fill missing W columns, depending on the W overwrite setting
        4. Fill any remaining W seeds with a fallback image-based seed
        5. Randomly initialize only the H seeds that are still missing
        Parameters
        ----------
        show_seeds: bool
            If True, a seed window will be displayed showing the generated seeds.

        Returns
        -------

        """
        progress_started = not self._seed_building
        previous_callback = getattr(self.mv_analyzer, "responsiveness_callback", None)
        self.mv_analyzer.set_responsiveness_callback(self._pump_seed_build_events)
        if progress_started:
            self._begin_seed_building_progress()
        try:
            self._make_all_seeds_from_inputs_impl(show_seeds=show_seeds)
        finally:
            self.mv_analyzer.set_responsiveness_callback(previous_callback)
            if progress_started:
                self._finish_seed_building_progress()

    def _make_all_seeds_from_inputs_impl(self, show_seeds=True):
        self._fixed_seed_W = {}  # reset fixed W seeds
        self._fixed_seed_W_counts = {}

        self.reload_H_seeds_from_rois()     # reset all existing seeds and reload ROIs
        # make seeds from user inputs inside the roi manager (highest priority for H, and user inputs for W from the table)



        logger.info("Processing user inputs for W seeds and H from ROIs")
        # creates W from spectral info (placeholder only if overwrite W from H is active) and yields seed pixels
        # for non-defined H rows
        seed_W, seed_H, seed_pixels = self._make_W_seeds_from_spectral_info(make_H_seeds=True,
                                                                            debug_mode=False)  # create W seeds from spectral info and pass to analyzer
        # apply unit scaling if enabled
        self._prepare_H_seeds_for_current_scale_mode()

        logger.info(
            'Updating W seeds from the current H seeds using %s (overwrite_existing=%s).',
            self.mv_analyzer.w_seed_mode,
            self._overwrite_existing_W_from_H,
        )
        self._rebuild_W_seeds_from_H(overwrite_existing=self._overwrite_existing_W_from_H)

        logger.info('Filling remaining W seeds after H-based initialization.')
        # fill remaining W seeds
        # tries to either fill from given H seeds or from average image data (fallback)
        self._set_up_missing_W_seeds_for_current_scale_mode(skip_spectral_info=True)  # fill the W seed matrix

        logger.info(f'{"-"*10}')
        logger.info("Set up remaining H seeds:")
        # W seeds are set

        # remainining components that are not given by rois and spectral info are randomly initialized
        if not self._normalize_H_to_unity:
            # Final H catch-all only when normalize is OFF: in the normalize-ON
            # path, H is already complete (filled in step 3 before normalization,
            # or via the h_seed_finalizer in step 5 for residual data). Re-running set_up_missing_H_seeds
            # here would clear the H scale-state metadata via set_H_seed.
            self.mv_analyzer.set_up_missing_H_seeds()

        if not show_seeds:
            return

        # show seeds from the MV analyzer tj
        seed_W_3d = self.mv_analyzer.seed_W.reshape(self.mv_analyzer.raw_data_3d.shape[1],
                                                    self.mv_analyzer.raw_data_3d.shape[2], -1)
        seed_H_final = self.mv_analyzer.seed_H

        self.show_seed_window(seed_W_3d, seed_H_final, seed_pixels)

    def _rebuild_W_seeds_from_H(self, overwrite_existing: bool = True, normalize_w_seed: bool = True):
        self.mv_analyzer.estimate_W_seed_matrix_from_H(
            overwrite=overwrite_existing,
            skip_components=self._fixed_seed_W.keys(),
            normalize_w_seed=normalize_w_seed,
        )

    def _vca_nnls_solve(self, image_data: np.ndarray, basis: np.ndarray) -> np.ndarray:
        """NNLS abundance solve for the ROI manager's VCA 'place ROIs' option,
        reusing the analyzer's fast (torch / chunked SciPy) backend.

        image_data : (n_pixels, n_bands)   basis : (n_bands, k)
        Returns abundance of shape (n_pixels, k).
        """
        # No float64 pre-cast of the image: the dispatcher casts per backend
        # anyway (torch: float32, SciPy: float64), so a full-size float64 copy
        # here would only double the peak memory of the solve.
        abundance, _ = self.mv_analyzer.build_nnls_abundance_matrix(np.asarray(image_data),
                                                                    np.asarray(basis, dtype=np.float64), 1e-8,
                                                                    "vca-roi-placement")
        return np.asarray(abundance)

    def _on_component_color_changed(self, *args):
        """Refresh an open seed-preview window when component colors change."""
        seed_window = getattr(self, "seed_window", None)
        if seed_window is not None and seed_window.isVisible():
            try:
                seed_window.refresh_colors()
            except Exception:
                logger.debug("Failed to refresh seed window colors.", exc_info=True)

    def show_seed_window(self, seed_W_3d, seed_H, seed_pixels,
                         title: str = "Seed Visualization", label_getter=None):
        """Open (or refresh) the seed inspector with W maps (y, x, k) and H spectra (k, bands).

        ``label_getter`` names the components (default: the ROI manager's
        component labels); a seed-free start passes neutral names because its
        components are not tied to the user's ROIs yet.
        """
        label_getter = label_getter or self.roi_manager.get_component_label
        if self.seed_window is None:
            self.seed_window = SeedWidget(
                seed_W_3d,
                seed_H,
                self.wavenumbers,
                seed_pixels,
                color_getter=self.roi_manager.get_color_rgba,
                label_getter=label_getter,
                diagnostics_callback=lambda: self.open_diagnostics(
                    UnmixingDiagnosticsDialog.SEPARABILITY_TAB
                ),
            )
            self.seed_window.set_spectral_units(self.spectral_units)
            self.seed_window.setWindowTitle(title)
            logger.info("Created new seed window")
        else:
            # reuse existing window
            self.seed_window.get_label = label_getter
            self.seed_window.setWindowTitle(title)
            self.seed_window.set_data(
                seed_W_3d=seed_W_3d,
                seed_H=seed_H,
                wavenumbers=self.wavenumbers,
                seed_pixels=seed_pixels,
            )
            self.seed_window.show()
            self.seed_window.raise_()
            self.seed_window.activateWindow()
            self.seed_window.set_spectral_units(self.spectral_units)
        logger.info("Updated existing seed window")

    def _on_preview_seeds_clicked(self):
        """Seed inspector: the seed-free start for NNMF without Custom initialization, else the user's seeds."""
        custom = self.custom_init_check is None or self.custom_init_check.isChecked()
        if self.nnmf_radio.isChecked() and not custom:
            self.preview_seed_free_start()
        else:
            self.make_all_seeds_from_inputs(show_seeds=True)

    @staticmethod
    def _seed_free_start_title(init: str, random_backend: str | None) -> str:
        init_text = SEED_FREE_INIT_DESCRIPTIONS.get(init, (init, ""))[0]
        origin_text = {
            "torch": " (PyTorch MU random numbers, fixed seed)",
            "sklearn": " (scikit-learn random numbers scaled to the data, fixed seed)",
        }.get(random_backend, ", computed from the data by SVD")
        return f"Seed-free start: {init_text}{origin_text}. Not your ROI seeds"

    def _show_start_in_seed_window(self, w_3d: np.ndarray, h: np.ndarray, init: str,
                                   random_backend: str | None):
        self.show_seed_window(
            w_3d, h, None,
            title=self._seed_free_start_title(init, random_backend),
            label_getter=lambda i: f"Start {i}",
        )

    def _on_seed_free_start_built(self, record: dict):
        """Analyzer hook, called from the analysis thread when a seed-free run built its start.

        Forwards copies to the GUI thread (queued signal) when the seed window
        should show this start: the first start of a run (the displayed slice
        for 4D), or a correction of the start already shown (torch fallback).
        """
        if not (self._seed_window_pending or self._seed_window_live):
            return
        raw = self.mv_analyzer.raw_data_3d
        if raw is None or raw.ndim != 3:
            return
        self._seed_window_pending = False
        self._seed_window_live = True
        payload = {
            "W": np.array(record["W"], dtype=np.float32).reshape(raw.shape[1], raw.shape[2], -1),
            "H": np.array(record["H"], dtype=np.float32),
            "init": record["init"],
            "random_backend": record.get("random_backend"),
        }
        self.seed_free_start_ready.emit(payload)

    def _show_seed_free_start_window(self, payload: dict):
        self._show_start_in_seed_window(payload["W"], payload["H"], payload["init"], payload["random_backend"])

    def preview_seed_free_start(self) -> bool:
        """Show the seed-free NNMF start (W maps + H spectra) in the seed window.

        Builds the start for the current data and settings. It is cached in the
        analyzer, so a following 3D NNDSVD run reuses it (a 4D run reloads each
        slice and builds its own); a random run draws the identical start. Returns False, after telling the user, when an
        analysis is running, no data is loaded, or the start cannot be built
        (e.g. an NNDSVD init with more components than spectral channels).
        """
        if self._analysis_running or self.thread_analysis.isRunning():
            QtWidgets.QMessageBox.information(
                self.analysis_widget, "Analysis running",
                "Wait for the running analysis to finish before previewing a start.\n"
                "A seed-free run shows its own start in the seed window.",
            )
            return False
        analyzer = self.mv_analyzer
        if analyzer.data_2d is None or analyzer.raw_data_3d is None:
            QtWidgets.QMessageBox.information(
                self.analysis_widget, "No data", "Load an image before previewing the NNMF start."
            )
            return False
        init = analyzer.seed_free_init
        QtWidgets.QApplication.setOverrideCursor(QtCore.Qt.WaitCursor)
        try:
            w0, h0 = analyzer.build_seed_free_start(init)
            start_info = analyzer.get_seed_free_start() or {}
        except Exception as exc:  # ValueError for too many components, MemoryError on huge data
            logger.warning("Could not build the seed-free start: %s", exc, exc_info=not isinstance(exc, ValueError))
            QtWidgets.QApplication.restoreOverrideCursor()
            QtWidgets.QMessageBox.warning(self.analysis_widget, "Seed-free start not possible", str(exc) or type(exc).__name__)
            return False
        QtWidgets.QApplication.restoreOverrideCursor()
        n_rows, n_cols = analyzer.raw_data_3d.shape[1], analyzer.raw_data_3d.shape[2]
        # copies: the window keeps its arrays, the cached start must stay untouched
        self._show_start_in_seed_window(
            np.array(w0, dtype=np.float32).reshape(n_rows, n_cols, -1),
            np.array(h0, dtype=np.float32),
            init,
            start_info.get("random_backend"),
        )
        return True

    def _last_seed_free_start_H(self) -> tuple[np.ndarray | None, str | None]:
        """(copy of H, init) of the start the analyzer's last seed-free run used, or (None, None).

        Read from the run's own record, not from the live dropdown or the
        preview cache, so changes made while the run was in progress cannot
        mislabel or replace it.
        """
        record = self.mv_analyzer.last_seed_free_start
        if record is None:
            return None, None
        return np.array(record["H"], copy=True), record["init"]

    def get_analysis_seed_spectra(self) -> tuple[np.ndarray | None, str]:
        """Spectra the result viewer overlays with 'Show Seeds', and their legend name.

        Seed-free NNMF: the start H of the run ("Start (NNDSVDa) i").
        Seeded NNMF: the user's H seeds. PCA: nothing.
        """
        if self.pca_radio.isChecked():
            return None, "Seed"
        if self._analysis_start_spectra is not None:
            init = self._analysis_start_init or self.mv_analyzer.seed_free_init
            init_text = SEED_FREE_INIT_DESCRIPTIONS.get(init, (init, ""))[0]
            return self._analysis_start_spectra, f"Start ({init_text})"
        if self.mv_analyzer.custom_nnmf_init:
            return self.mv_analyzer.seed_H, "Seed"
        return None, "Seed"

    def _reload_seeds_from_rois(self):
        """
        Reload H seeds from ROIs in the ROI manager and set them in the MV analyzer.
        Also, load possible fixed W seeds from the ROIs and check for compatibility.
        Returns
        -------
        """
        self.reload_H_seeds_from_rois()
        # check if any fixed W seeds present in the ROIs may be incompatible with the image possibly due to binning


    def _audit_component_seeds(self) -> tuple[list[int], list[int]]:
        """Audit seed coverage against the current component count.

        Returns a tuple of two lists (both use 1-based component numbers):
          unseeded   – components within 1..n that have no seed defined anywhere;
                       these would be initialized randomly in seeded NNMF.
          overranged – component numbers found in ROI/resonance tables that exceed n;
                       these seeds would be silently ignored during analysis.

        A component is considered seeded if it has at least one entry in either:
        - the ROI manager table (spatial ROI, dummy spectrum, or fixed-W row), or
        - the resonance/spectral-info table (Gaussian model rows).
        """
        n = self.mv_analyzer.get_n_components()
        defined: set[int] = set()
        # component_number_from_table_index returns 0-based; convert to 1-based
        for row in range(self.roi_manager.roi_table.rowCount()):
            roi = self.roi_manager.rois[row] if row < len(self.roi_manager.rois) else None
            # A row with a disabled H seed does not seed its component, unless
            # it carries a fixed W map, which is collected regardless of the
            # H-seed flag (result-import W rows are created exactly like that).
            if (roi is not None and not getattr(roi, "seed_H_enabled", True)
                    and not hasattr(roi, "fixed_W")):
                continue
            comp_0 = self.roi_manager.component_number_from_table_index(row)
            if comp_0 is not None and comp_0 >= 0:
                defined.add(comp_0 + 1)
        # Resonance table uses 0-based component indices
        for row in range(self.resonance_table.rowCount()):
            try:
                comp_1 = int(self.get_component_index(row)) + 1
                if comp_1 >= 1:
                    defined.add(comp_1)
            except Exception:
                pass
        unseeded = [c for c in range(1, n + 1) if c not in defined]
        overranged = sorted(c for c in defined if c > n)
        return unseeded, overranged

    def _confirm_component_seed_audit(self, *, fixed_h_mode: bool = False) -> bool:
        """Warn when selected components do not match ROI/resonance definitions."""
        unseeded, overranged = self._audit_component_seeds()
        if not unseeded and not overranged:
            return True

        n = self.mv_analyzer.get_n_components()
        all_defined = [c for c in range(1, n + 1) if c not in unseeded] + overranged
        suggested_n = max(all_defined) if all_defined else 1
        body_parts = []

        if overranged:
            names = "\n".join(f"  - Component {c}" for c in overranged)
            body_parts.append(
                f"Seeds defined above the current component count ({n}) "
                f"will be silently ignored:\n{names}"
            )

        if unseeded:
            names = "\n".join(f"  - Component {c}" for c in unseeded)
            if fixed_h_mode:
                body_parts.append(
                    "Components within the current count have no ROI/resonance H seed:\n"
                    f"{names}\n\n"
                    "Fixed-H NNLS needs a usable H spectrum for every component and will fill it from the residual data."
                )
            else:
                body_parts.append(
                    "Components within the current count have no seed and will be "
                    f"initialized automatically:\n{names}"
                )

        msg = QtWidgets.QMessageBox(self.analysis_widget)
        msg.setWindowTitle("Component / seed mismatch")
        msg.setIcon(QtWidgets.QMessageBox.Warning)
        msg.setText("\n\n".join(body_parts))
        adjust_btn = msg.addButton(
            f"Adjust to {suggested_n} components", QtWidgets.QMessageBox.AcceptRole
        )
        msg.addButton("Continue anyway", QtWidgets.QMessageBox.DestructiveRole)
        msg.addButton(QtWidgets.QMessageBox.Cancel)
        msg.exec_()

        clicked = msg.clickedButton()
        if clicked is None or msg.buttonRole(clicked) == QtWidgets.QMessageBox.RejectRole:
            return False
        if clicked is adjust_btn:
            self.num_components_spinbox.setValue(suggested_n)
        return True

    def reload_H_seeds_from_rois(self) -> None:
        seeds_list = self.roi_manager.get_roi_mean_curves()
        # TODO: Pass the seeds to the analyzer
        self.mv_analyzer.reset_seeds()
        self._fixed_seed_W = {}
        self._fixed_seed_W_counts = {}
        # extract the fixed images that should serve as seed and set them fixed
        for row, roi in enumerate(self.roi_manager.rois):
            if not hasattr(roi, "fixed_W"):
                continue
            component_index = self.roi_manager.component_number_from_table_index(row)
            if component_index is None:
                continue
            self.set_fixed_W_seed(component_index, roi.fixed_W)
            logger.info(f'Setting fixed W seed for component {component_index} from ROI')
        for i, seed_dict in enumerate(seeds_list):
            component_index = seed_dict.get('component')
            if component_index is None:
                component_index = int(seed_dict['resonance'].strip('Component ')) - 1

            flag_bgd = bool(seed_dict.get('is_background', False))
            if component_index >= self.mv_analyzer.get_n_components():
                logger.error(
                    f'Component number {component_index} is out of bounds for {self.mv_analyzer.get_n_components()} components and is ignored.')
                # pop up warning box
                QtWidgets.QMessageBox.warning(self.analysis_widget, 'Warning',
                                              f'Component number {component_index} is out of bounds for'
                                              f' {self.mv_analyzer.get_n_components()} components and is ignored.')
                continue
            self.mv_analyzer.set_H_seed(component_index, seed_dict['H'], flag_background=flag_bgd)
        self.update_diagnostics_badges()

    def set_fixed_W_seed(self, component: int, fixed_W: np.ndarray):
        """
        Store a fixed W seed for a specific component for later analysis.

        If multiple ROIs provide a fixed W seed for the same component, the
        stored map is updated by a running mean and a warning is logged.

        Args:
            component (int): The component index.
            fixed_W (np.ndarray): The fixed W seed array of shape (n_pixels,).
        """
        fixed_W = np.asarray(fixed_W, dtype=np.float64)
        # Unit-normalize so a fixed W seed (background projection, imported
        # result W map, etc.) sits on the same [eps, 1] scale as every
        # H-derived W column. Without this, a raw-count background map is
        # orders of magnitude larger than the other seeds and dominates the
        # seed_W initialization, biasing the NNMF.
        fixed_W = self.mv_analyzer._scale_w_seed_to_unity(fixed_W)
        current_W_seed_cmp = self._fixed_seed_W.get(component, None)
        if current_W_seed_cmp is None:
            self._fixed_seed_W[component] = fixed_W
            self._fixed_seed_W_counts[component] = 1
        else:
            count = self._fixed_seed_W_counts.get(component, 1)
            # Repeatedly using (old + new) / 2 would bias the mean toward the most recent ROI.
            cmp_avg = (current_W_seed_cmp * count + fixed_W) / (count + 1)
            # Re-normalize the averaged map so it stays on the unit scale.
            self._fixed_seed_W[component] = self.mv_analyzer._scale_w_seed_to_unity(cmp_avg)
            self._fixed_seed_W_counts[component] = count + 1
            logger.warning(f"Component {component} has multiple fixed W seeds from different ROIs."
                           f" Averaging them together. This may indicate overlapping ROIs with different spatial seed maps.")


    def analysis_completed(self, analysis_method):
        if self._last_analysis_error:
            logger.warning(f"{datetime.now()}: {analysis_method} failed")
            return
        if self._analysis_was_cancelled:
            logger.info(f"{datetime.now()}: {analysis_method} cancelled by user")
            return
        if self._analysis_result_spectra is None or self._analysis_result_images is None:
            logger.warning(f"{datetime.now()}: {analysis_method} finished without publishable results")
            return
        logger.info(f"{datetime.now()}: {analysis_method} finished ")
        # Emit signal to the application
        # TODO: run in new thread, plotting takes time!
        self.analysis_data_changed.emit(*self.get_analysis_data())

    def last_analysis_was_cancelled(self) -> bool:
        return bool(self._analysis_was_cancelled)

    def update_analysis_method(self, method):
        self.mv_analyzer.analysis_method = method
        self._sync_analysis_mode_controls()

    def _begin_analysis_progress(self, total_slices: int):
        if self.analysis_progress_widget is None or self.analysis_progress_bar is None or self.analysis_progress_label is None:
            return
        total_slices = max(1, int(total_slices))
        self.analysis_progress_widget.setVisible(True)
        self.analysis_progress_label.setText(f"Slice progress 0/{total_slices}")
        self.analysis_progress_bar.setRange(0, 100)
        self.analysis_progress_bar.setValue(0)
        self.analysis_progress_widget.setEnabled(True)

    def _update_analysis_progress(self, percent: int):
        if self.analysis_progress_widget is None or self.analysis_progress_bar is None or self.analysis_progress_label is None:
            return
        if self._analysis_series_4d is None:
            return
        total_slices = max(1, int(self._analysis_series_4d.shape[0]))
        percent = int(np.clip(percent, 0, 100))
        completed = min(total_slices, int(round((percent / 100.0) * total_slices)))
        self.analysis_progress_label.setText(f"Slice progress {completed}/{total_slices}")
        self.analysis_progress_bar.setValue(percent)

    def _begin_seed_building_progress(self):
        self._seed_building = True
        self._last_seed_event_pump = 0.0
        if self.analysis_progress_widget is not None and self.analysis_progress_bar is not None and self.analysis_progress_label is not None:
            self.analysis_progress_widget.setVisible(True)
            self.analysis_progress_label.setText("Building seeds")
            self.analysis_progress_bar.setRange(0, 0)
            self.analysis_progress_widget.setEnabled(True)
        if getattr(self, "analyze_button", None) is not None and not self._analysis_running:
            self.analyze_button.setText("Building seeds...")
            self.analyze_button.setEnabled(False)
        self._pump_seed_build_events(force=True)

    def _finish_seed_building_progress(self):
        self._seed_building = False
        if not self._analysis_running:
            self._set_analyze_button_idle_state()
            self._finish_analysis_progress()
        self._pump_seed_build_events(force=True)

    def _pump_seed_build_events(self, force: bool = False):
        app = QtWidgets.QApplication.instance()
        if app is None or QtCore.QThread.currentThread() is not app.thread():
            return
        now = time.monotonic()
        if not force and now - self._last_seed_event_pump < 0.05:
            return
        self._last_seed_event_pump = now
        app.processEvents(QtCore.QEventLoop.ExcludeUserInputEvents, 20)

    def _finish_analysis_progress(self):
        if self.analysis_progress_widget is None or self.analysis_progress_bar is None or self.analysis_progress_label is None:
            return
        self.analysis_progress_bar.setRange(0, 100)
        self.analysis_progress_bar.setValue(0)
        self.analysis_progress_label.setText("Slice progress")
        self.analysis_progress_widget.setEnabled(False)
        self.analysis_progress_widget.setVisible(False)

    def _sync_analysis_mode_controls(self):
        use_nnmf = bool(self.nnmf_radio.isChecked())
        for widget in self._nnmf_option_widgets:
            if widget is not None:
                widget.setEnabled(use_nnmf)
        self._sync_fixed_h_mode_seed_requirements()
        self._sync_nnmf_backend_controls()
        self._sync_seed_free_init_controls()

    def _on_seed_free_init_changed(self, index: int):
        if self.seed_free_init_dropdown is None or index < 0:
            return
        init = self.seed_free_init_dropdown.itemData(index)
        self.mv_analyzer.set_seed_free_init(init)
        self._sync_seed_free_init_controls()

    def set_seed_free_init(self, init: str):
        """Select a seed-free init in the dropdown (and the analyzer); unknown values fall back to random."""
        init = str(init or "random").strip().lower()
        if init not in SEED_FREE_INIT_DESCRIPTIONS:
            logger.warning("Unknown seed-free NNMF init '%s'; using random.", init)
            init = "random"
        if self.seed_free_init_dropdown is None:
            self.mv_analyzer.set_seed_free_init(init)
            return
        index = self.seed_free_init_dropdown.findData(init)
        if index == self.seed_free_init_dropdown.currentIndex():
            self._on_seed_free_init_changed(index)
        else:
            self.seed_free_init_dropdown.setCurrentIndex(index)

    def _sync_seed_free_init_controls(self):
        """The seed-free init only applies to NNMF with Custom initialization off."""
        if self.seed_free_init_dropdown is None:
            return
        custom = bool(self.custom_init_check is not None and self.custom_init_check.isChecked())
        active = bool(self.nnmf_radio.isChecked()) and not custom
        self.seed_free_init_dropdown.setEnabled(active)
        if self.seed_free_init_label is not None:
            self.seed_free_init_label.setEnabled(active)
        current = self.seed_free_init_dropdown.currentData()
        current_text, current_tip = SEED_FREE_INIT_DESCRIPTIONS.get(current, SEED_FREE_INIT_DESCRIPTIONS["random"])
        status = (
            "Inactive: Custom initialization is on, so your seeds define the start."
            if custom else
            "Active: used because Custom initialization is off."
        )
        tooltip = (
            "Starting point for NNMF when Custom initialization is off (no seeds are used).\n"
            "Hover the entries in the list for details on each option.\n"
            f"{status}\n\n"
            f"Current: {current_text}\n{current_tip}"
        )
        self.seed_free_init_dropdown.setToolTip(tooltip)
        if self.seed_free_init_label is not None:
            self.seed_free_init_label.setToolTip(tooltip)
        if self.preview_seeds_button is not None:
            seed_free_nnmf = bool(self.nnmf_radio.isChecked()) and not custom
            self.preview_seeds_button.setText("Preview start…" if seed_free_nnmf else "Preview W seeds…")
            self.preview_seeds_button.setToolTip(PREVIEW_START_TOOLTIP if seed_free_nnmf else PREVIEW_SEEDS_TOOLTIP)
        self._sync_unseeded_fill_controls(custom)

    def _sync_unseeded_fill_controls(self, custom: bool | None = None):
        """Unseeded fill applies to NNMF with Custom initialization on; it shares the row with Seed-free init."""
        if custom is None:
            custom = bool(self.custom_init_check is not None and self.custom_init_check.isChecked())
        if self.init_option_stack is not None:
            self.init_option_stack.setCurrentIndex(1 if custom else 0)
        if self.unseeded_fill_dropdown is None:
            return
        active = bool(self.nnmf_radio.isChecked()) and custom
        self.unseeded_fill_dropdown.setEnabled(active)
        if self.unseeded_fill_label is not None:
            self.unseeded_fill_label.setEnabled(active)
        current = self.unseeded_fill_dropdown.currentData()
        current_text, current_tip = UNSEEDED_FILL_DESCRIPTIONS.get(current, UNSEEDED_FILL_DESCRIPTIONS["residual"])
        tooltip = (
            "How components without a seed (no ROI, spectrum or resonance-table\n"
            "seed) get their starting spectrum in seeded NNMF. Fixed-H NNLS uses it\n"
            "too when it completes missing spectra (4D series). Before a run, a dialog\n"
            "reports components that are already described by the others, and filled\n"
            "components beyond the data's effective rank (Diagnostics). Hover the\n"
            "entries for details.\n\n"
            f"Current: {current_text}\n{current_tip}"
        )
        self.unseeded_fill_dropdown.setToolTip(tooltip)
        if self.unseeded_fill_label is not None:
            self.unseeded_fill_label.setToolTip(tooltip)

    def _on_unseeded_fill_changed(self, index: int):
        if self.unseeded_fill_dropdown is None or index < 0:
            return
        self.mv_analyzer.set_unseeded_fill(self.unseeded_fill_dropdown.itemData(index))
        self._sync_unseeded_fill_controls()

    def set_unseeded_fill(self, method: str):
        """Select the unseeded-component fill in the dropdown (and the analyzer); unknown values fall back to the residual heuristic."""
        method = str(method or "residual").strip().lower()
        if method not in UNSEEDED_FILL_DESCRIPTIONS:
            logger.warning("Unknown unseeded-component fill '%s'; using the residual heuristic.", method)
            method = "residual"
        if self.unseeded_fill_dropdown is None:
            self.mv_analyzer.set_unseeded_fill(method)
            return
        index = self.unseeded_fill_dropdown.findData(method)
        if index == self.unseeded_fill_dropdown.currentIndex():
            self._on_unseeded_fill_changed(index)
        else:
            self.unseeded_fill_dropdown.setCurrentIndex(index)

    @staticmethod
    def describe_spectra_review(report: list[dict], label_for=None, fixed_h: bool = False) -> list[str]:
        """Plain-language lines for the problem entries of MultivariateAnalyzer.review_component_spectra.

        ``fixed_h`` changes what a duplicate means: in Fixed-H NNLS the spectra
        stay as they are, so near-duplicates cannot be told apart at all; in
        seeded NNMF they are only starts, which the fit may still pull apart.
        """
        label_for = label_for or (lambda index: f"Component {index + 1}")
        method_text = {
            "residual": "filled by the residual heuristic",
            "random": "filled with a random spectrum (nothing was left in the residual)",
            "residual_svd": "filled by residual SVD",
            "seed": "your seed",
        }
        lines = []
        for entry in report:
            status = entry.get("status")
            if status not in ("duplicate", "no_signal"):
                continue
            name = label_for(int(entry["component"]))
            how = method_text.get(entry.get("method"), "filled automatically")
            partner = entry.get("partner")
            partner_name = label_for(int(partner)) if partner is not None else None
            if status == "duplicate":
                if partner_name is not None and entry.get("max_cosine", 0.0) >= 0.95:
                    what = f"is nearly the same spectrum as {partner_name} (cosine {entry['max_cosine']:.3f})"
                else:
                    what = "is almost a combination of the other spectra"
                eta = float(entry["eta"])
                if fixed_h:
                    consequence = (
                        "With H fixed, NNLS can only separate it at very high SNR: noise in its map "
                        f"is amplified about {1.0 / max(eta, 1e-3):.0f}x."
                    )
                else:
                    consequence = (
                        "NNMF starts it where the others already are and has to pull it apart on its "
                        "own, so it may split one species with another component or pick up noise."
                    )
                lines.append(f"• {name} ({how}) {what}; separability eta = {eta:.2f}. {consequence}")
            else:
                lines.append(
                    f"• {name} ({how}): what the other spectra leave unexplained is at the noise "
                    "level, so this component has nothing real to describe."
                )
        return lines

    @staticmethod
    def describe_component_count(count: dict | None, label_for=None) -> list[str]:
        """Plain-language line for MultivariateAnalyzer.review_component_count."""
        if not count:
            return []
        label_for = label_for or (lambda index: f"Component {index + 1}")
        names = ", ".join(label_for(int(index)) for index in count["filled"])
        k_eff = int(count["k_eff"])
        return [
            f"• {count['n_components']} components are requested, but the data rises above its noise "
            f"in only about {k_eff} direction{'s' if k_eff != 1 else ''} (effective rank, see "
            f"Diagnostics…). The automatically filled component(s) {names} may have nothing real to "
            "describe and end up fitting noise or the error of another seed."
        ]

    def _confirm_component_spectra_review(self) -> bool:
        """After seeds are built: warn about components that add nothing new.

        Returns False only when the user cancels the run.
        """
        try:
            report = self.mv_analyzer.review_component_spectra()
            cached_rank = self._diagnostics_dialog.cached_rank() if self._diagnostics_dialog else None
            count = self.mv_analyzer.review_component_count(rank=cached_rank)
        except Exception:
            logger.warning("Component spectra review failed; continuing without it.", exc_info=True)
            return True

        def label_for(index):
            if self.roi_manager is not None:
                return self.roi_manager.get_component_label(index)
            return f"Component {index + 1}"

        lines = self.describe_spectra_review(report, label_for=label_for, fixed_h=self._fixed_h_mode_enabled())
        lines += self.describe_component_count(count, label_for=label_for)
        if not lines:
            return True
        for line in lines:
            logger.warning("Component review: %s", line)

        problems = [e for e in report if e.get("status") in ("duplicate", "no_signal")]
        advice = []
        if any(e.get("method") == "seed" for e in problems):
            advice.append("Merge the seeds that describe the same material, or re-draw them.")
        if any(e.get("method") != "seed" for e in problems):
            advice.append("Give the affected filled components a seed of their own, or try the other "
                          "Unseeded fill option.")
        if count:
            advice.append(f"Consider reducing the component count to about {count['k_eff']}.")
        msg = QtWidgets.QMessageBox(self.analysis_widget)
        msg.setWindowTitle("Components that add nothing new")
        msg.setIcon(QtWidgets.QMessageBox.Warning)
        msg.setText("Some components may already be described by the others:")
        msg.setInformativeText(
            "\n".join(lines) + "\n\n" + " ".join(advice) + "\n\nThe seed window shows these seeds."
        )
        msg.addButton("Continue anyway", QtWidgets.QMessageBox.AcceptRole)
        msg.addButton(QtWidgets.QMessageBox.Cancel)
        msg.exec_()
        clicked = msg.clickedButton()
        return clicked is not None and msg.buttonRole(clicked) == QtWidgets.QMessageBox.AcceptRole

    def _sync_nnmf_backend_controls(self):
        """Enable or disable the NNMF backend selector and Performance-column
        controls based on whether their underlying code paths are actually
        in use.

        Rules:
          * Backend dropdown: enabled only when NNMF mode is active AND the
            solver is set to `mu` (the only solver that goes through the
            PyTorch backend; `cd` always uses scikit-learn on CPU).
          * "Prefer GPU" item inside the backend dropdown: its text names the
            GPU accelerator (CUDA / MPS / XPU / DirectML) that was detected,
            or says that torch CPU will be used.
          * Patience spinbox and torch.compile checkbox: enabled only when
            the backend dropdown itself is enabled (same conditions as
            above) AND PyTorch is installed. Both controls have no effect
            if the torch MU path is not being used. The torch.compile box is
            additionally disabled when the accelerator is DirectML, which
            has no compiler backend.
          * W-seed downsample spinbox: enabled whenever NNMF mode is active
            (independent of solver — the W seed init runs the same way
            regardless of mu/cd choice).
        """
        if self.nnmf_backend_dropdown is None:
            return

        in_nnmf_mode = self.nnmf_radio.isChecked()
        torch_mu_in_use = self.mv_analyzer.nnmf_solver == "mu" and in_nnmf_mode

        # The backend dropdown only matters for the PyTorch MU NMF path, so it
        # is enabled only when that path could actually run: PyTorch installed
        # AND in NNMF mode with the mu solver. If PyTorch is not installed at
        # all there is no torch/GPU path to choose, so the dropdown is locked
        # to "CPU only" (the scikit-learn MU path). A GPU-less machine that
        # does have PyTorch keeps the choice enabled, because "Prefer GPU"
        # still gives a working torch-CPU run there.
        torch_installed = torch_nmf.torch_available()
        self.nnmf_backend_dropdown.setEnabled(torch_installed and torch_mu_in_use)
        if not torch_installed:
            self.nnmf_backend_dropdown.setCurrentIndex(1)  # lock to "CPU only"


        # The MU-specific torch tunables (patience, torch.compile, NNMF
        # tolerance) only have an effect when the MU path actually runs on
        # torch — i.e. in NNMF mode, mu solver, torch installed, AND the
        # backend is not forced to the scikit-learn CPU path.
        mu_uses_torch = (
            torch_mu_in_use
            and torch_installed
            and self.mv_analyzer.nnmf_backend_preference != "cpu"
        )
        if getattr(self, "nnmf_patience_spinbox", None) is not None:
            self.nnmf_patience_spinbox.setEnabled(mu_uses_torch)
        if getattr(self, "nnmf_use_compile_check", None) is not None:
            compile_possible = torch_installed and torch_devices.supports_torch_compile(
                torch_devices.default_device()
            )
            self.nnmf_use_compile_check.setEnabled(mu_uses_torch and compile_possible)
        # NNMF tolerance: PyTorch MU only, same gate as patience.
        if getattr(self, "nnmf_tol_combo", None) is not None:
            self.nnmf_tol_combo.setEnabled(mu_uses_torch)

        # W-seed downsample only depends on being in NNMF mode (W-seed
        # estimation runs whether the solver is mu or cd).
        if getattr(self, "w_seed_ds_spinbox", None) is not None:
            self.w_seed_ds_spinbox.setEnabled(in_nnmf_mode)

        # NNLS tolerance: PyTorch FISTA NNLS is used both by fixed-H NNLS and
        # by the NNLS-mode W-seed init (regardless of mu/cd). Enable whenever
        # PyTorch is installed; the value is stored otherwise and has no
        # effect on the SciPy NNLS path.
        if getattr(self, "nnls_tol_combo", None) is not None:
            self.nnls_tol_combo.setEnabled(torch_installed)

    def get_analysis_data(self) -> (np.ndarray, np.ndarray):
        if self._analysis_result_spectra is not None and self._analysis_result_images is not None:
            return self._analysis_result_spectra, self._analysis_result_images
        if self.pca_radio.isChecked():
            n_components = self.mv_analyzer.get_n_components()
            return self.mv_analyzer.PCs[:n_components], self.mv_analyzer.pca_2DX[:n_components]
        return self.mv_analyzer.fixed_H, self.mv_analyzer.fixed_W_2D

    def get_analysis_source_stack(self) -> np.ndarray | None:
        """The data cube the displayed result was fitted on, by reference.

        3D ``(bands, y, x)`` for single-stack runs, 4D ``(slice, bands, y, x)``
        for series results. Used by the result viewer's hover spectrum.
        """
        if self._analysis_series_4d is not None:
            return self._analysis_series_4d
        return self.mv_analyzer.raw_data_3d

    def get_analysis_fit_info(self) -> dict | list[dict | None] | None:
        if self._analysis_fit_info is not None:
            return self._analysis_fit_info
        if self.pca_radio.isChecked():
            return None
        if self.mv_analyzer.last_nnmf_info is not None:
            return dict(self.mv_analyzer.last_nnmf_info)
        if self.mv_analyzer.last_nnls_info is not None:
            return dict(self.mv_analyzer.last_nnls_info)
        return None

    def _refresh_resonance_table_layout(self):
        header = self.resonance_table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(QtWidgets.QHeaderView.Interactive)
        auto_widths = getattr(self, "_resonance_table_auto_widths", {})
        checkbox_columns = {"Use subtracted data", "Use Gaussian"}
        indicator_width = self.resonance_table.style().pixelMetric(QtWidgets.QStyle.PM_IndicatorWidth) + 16

        default_widths = {
            "Component": 140,
            "Wavenumber": 120,
            "# Seed Pixels": 120,
            "Amplitude": 110,
            "Color": 70,
            "Width": 80,
            "Use subtracted data": 140,
            "Use Gaussian": 112,
            "Remove": 40,
        }
        for name, width in default_widths.items():
            if name in self.res_settings_widget_columns:
                column = self.res_settings_widget_columns[name]
                desired_width = width
                if name in checkbox_columns:
                    header_item = self.resonance_table.horizontalHeaderItem(column)
                    header_text = header_item.text() if header_item is not None else name
                    desired_width = max(header.fontMetrics().horizontalAdvance(header_text) + 12, indicator_width)

                current_width = self.resonance_table.columnWidth(column)
                previous_auto_width = auto_widths.get(column)
                if previous_auto_width is None or abs(current_width - previous_auto_width) <= 2 or current_width < desired_width:
                    self.resonance_table.setColumnWidth(column, desired_width)
                    auto_widths[column] = desired_width

        # Distribute spare width to the value-bearing columns — capped, so the
        # full-width table does not blow single columns up to half the panel.
        flexible_columns = [
            (self.res_settings_widget_columns[name], cap)
            for name, cap in (("Component", 240), ("Wavenumber", 190),
                              ("# Seed Pixels", 150), ("Amplitude", 150))
            if name in self.res_settings_widget_columns
        ]
        available_width = self.resonance_table.viewport().width()
        current_width = sum(
            self.resonance_table.columnWidth(col)
            for col in range(self.resonance_table.columnCount())
            if not self.resonance_table.isColumnHidden(col)
        )
        extra_width = available_width - current_width
        if extra_width > 0 and flexible_columns:
            extra_per_column, remainder = divmod(extra_width, len(flexible_columns))
            for index, (column, cap) in enumerate(flexible_columns):
                new_width = self.resonance_table.columnWidth(column) + extra_per_column + (1 if index < remainder else 0)
                new_width = min(new_width, cap)
                self.resonance_table.setColumnWidth(column, new_width)
                auto_widths[column] = new_width

        self.resonance_table.resizeRowsToContents()
        self._resonance_table_auto_widths = auto_widths

    def _axis_based_resonance_defaults(self, row_position: int) -> tuple[float, float]:
        """
        Determine default resonance center and width based on the spectral axis (e.g., wavenumbers) if available.
        The center is set to a quantile of the axis values corresponding to the row position, and
        the width is set based on the median spacing of the axis values or a fraction of the total span.
        """
        if self.wavenumbers is None:
            return float(row_position), 1.0

        axis = np.asarray(self.wavenumbers, dtype=float).ravel()
        axis = axis[np.isfinite(axis)]
        if axis.size == 0:
            return float(row_position), 1.0

        axis_sorted = np.sort(axis)
        if axis_sorted.size == 1:
            return float(axis_sorted[0]), 1.0

        default_count = max(1, len(self.default_resonances))
        default_index = row_position % default_count
        fraction = (default_index + 1) / (default_count + 1)
        center = float(np.quantile(axis_sorted, fraction))

        unique_axis = np.unique(axis_sorted)
        diffs = np.diff(unique_axis)
        spacing = float(np.median(np.abs(diffs))) if diffs.size else 1.0
        span = float(np.ptp(axis_sorted))
        width = max(spacing, 0.02 * span)

        if is_index_unit(self.spectral_units) and np.allclose(axis, np.rint(axis)):
            center = float(round(center))
            width = float(max(1, round(width)))

        return center, width

    def _default_resonance_values(self, row_position: int) -> tuple[float, float]:
        """
        Return a reasonable center and width for a new resonance-table row.

        Raman-shift data reuse the configured default resonances when they fall
        inside the current axis. Wavelength, index, and custom numeric axes fall
        back to axis-based positions so the initial values match the selected
        unit mode instead of inserting invalid cm-1 defaults.
        """
        default_index = row_position % len(self.default_resonances)
        default_center, default_width = self.default_resonances[default_index]

        unit = normalize_spectral_unit(self.spectral_units)
        if unit == "cm⁻¹" and self.wavenumbers is not None:
            # typical raman shifts
            axis = np.asarray(self.wavenumbers, dtype=float)
            finite_axis = axis[np.isfinite(axis)]
            if finite_axis.size and np.amin(finite_axis) <= default_center <= np.amax(finite_axis):
                return float(default_center), float(default_width)

        return self._axis_based_resonance_defaults(row_position)

    def add_resonance_settings(self):
        # Add a row to the table
        row_position = self.resonance_table.rowCount()
        self.resonance_table.insertRow(row_position)

        # 1. Component Selection (item texts mirror the ROI-table component names)
        item_comp = QtWidgets.QComboBox()
        if self.roi_manager is not None:
            item_comp.addItems([self.roi_manager.component_display_text(i) for i in range(9)])
        else:
            item_comp.addItems([f"Component {i + 1}" for i in range(9)])
        item_comp.setCurrentIndex(row_position % 9)
        # Determine the initial component index
        comp_idx = row_position % 9

        if self.color_manager:
            # Color Button
            # Get color from manager
            initial_color = self.color_manager.get_qcolor(comp_idx)
            btn_color = ColorButton(initial_color)

            # The handlers below must resolve their row at call time: rows
            # shift when an earlier row is removed, so the creation-time
            # row_position would address the wrong (or a vanished) row.
            def current_row_of_combo() -> int | None:
                column = self.res_settings_widget_columns["Component"]
                for row in range(self.resonance_table.rowCount()):
                    if self.resonance_table.cellWidget(row, column) is item_comp:
                        return row
                return None

            def on_color_picked(new_color):
                row = current_row_of_combo()
                current_comp_idx = None if row is None else self.get_component_index(row)
                if current_comp_idx is not None:
                    self.color_manager.set_color(current_comp_idx, new_color)

            btn_color.color_changed.connect(on_color_picked)

            # Also, if the user changes the "Component" Combobox, we must update the button color
            def on_component_changed(index):
                row = current_row_of_combo()
                if row is None:
                    return  # the row is already removed; nothing to update
                # The combo box changed, so fetch the color for the NEW component ID
                c = self.color_manager.get_qcolor(self.get_component_index(row))
                btn_color.setColor(c)
                self.callback_res_settings(row)

            item_comp.currentIndexChanged.connect(on_component_changed)
            # Set widgets in table
            self.resonance_table.setCellWidget(row_position, self.res_settings_widget_columns["Color"], btn_color)

        self.resonance_table.setCellWidget(row_position, self.res_settings_widget_columns["Component"], item_comp)

        # 3. Remove button (icon only)
        widget_remove = QtWidgets.QToolButton()
        widget_remove.setIcon(theme.icon('mdi.trash-can-outline'))
        widget_remove.setToolTip("Remove this resonance row (Ctrl+D)")
        widget_remove.clicked.connect(self._on_remove_res_btn_clicked)
        self.resonance_table.setCellWidget(row_position, self.res_settings_widget_columns["Remove"], widget_remove)

        # Add text fields from column 2 to 4
        spinbox_columns = [1, 2, 3, 6]
        if self.color_manager is not None:
            spinbox_columns = [col + 1 for col in spinbox_columns]
        for column in spinbox_columns: # Columns 1, 2, 3, 4 are SpinBoxes
            item = QtWidgets.QDoubleSpinBox()
            item.setMaximum(1e7)
            self.resonance_table.setCellWidget(row_position, column, item)


        # adjust default values
        # widget_eps: QtWidgets.QDoubleSpinBox = self.resonance_table.cellWidget(row_position, self.res_settings_widget_columns['Pixel Threshold'])
        # widget_eps.setValue(0.7)
        # widget_eps.valueChanged.connect(lambda x: self.adjust_npixels)

        widget_subtract: QtWidgets.QCheckBox = QtWidgets.QCheckBox()
        widget_subtract.setChecked(True)  # Default to True (use subtracted data)
        self.resonance_table.setCellWidget(row_position, self.res_settings_widget_columns["Use subtracted data"], widget_subtract)

        widget_np: QtWidgets.QDoubleSpinBox = self.resonance_table.cellWidget(row_position, self.res_settings_widget_columns['# Seed Pixels'])
        widget_np.setValue(150)
        widget_np.valueChanged.connect(lambda x: self.adjust_eps)

        widget_gaussian = QtWidgets.QCheckBox()
        widget_gaussian.setChecked(False)  # Default to False (use pixels)
        self.resonance_table.setCellWidget(row_position, self.res_settings_widget_columns["Use Gaussian"], widget_gaussian)
        widget_gaussian.clicked.connect(lambda: self.callback_res_settings(self.resonance_table.currentRow()))

        widget_amp = self.resonance_table.cellWidget(row_position, self.res_settings_widget_columns['Amplitude'])
        widget_amp.setValue(65_535)
        widget_amp.setSingleStep(1000)


        default_center, default_width = self._default_resonance_values(row_position)
        self.resonance_table.cellWidget(
            row_position,
            self.res_settings_widget_columns['Wavenumber'],
        ).setValue(default_center)
        self.resonance_table.cellWidget(
            row_position,
            self.res_settings_widget_columns['Width'],
        ).setValue(default_width)

        for cell in [self.res_settings_widget_columns["Wavenumber"], self.res_settings_widget_columns["Width"], self.res_settings_widget_columns["# Seed Pixels"],
                     self.res_settings_widget_columns["Amplitude"]]:
            item = self.resonance_table.cellWidget(row_position, cell)
            item.valueChanged.connect(lambda: self.callback_res_settings(self.resonance_table.currentRow()))
        self._refresh_spectral_column_labels()
        self.callback_res_settings(row_position)
        self._refresh_resonance_table_layout()

    def reload_colors(self):
        if self.color_manager is None:
            return
        for row in range(self.resonance_table.rowCount()):
            comp_idx = self.get_component_index(row)
            color = self.color_manager.get_qcolor(comp_idx)
            btn_color: ColorButton = self.resonance_table.cellWidget(row, self.res_settings_widget_columns["Color"])
            btn_color.setColor(color)

    def scale_w_to_16bit_enabled(self) -> bool:
        if self.scale_w_to_16bit_check is None:
            return True
        return bool(self.scale_w_to_16bit_check.isChecked())

    def _on_remove_res_btn_clicked(self):
        btn = self.sender()
        remove_col = self.res_settings_widget_columns["Remove"]
        for row in range(self.resonance_table.rowCount()):
            if self.resonance_table.cellWidget(row, remove_col) is btn:
                self.remove_res_settings(row)
                return

    def _show_resonance_context_menu(self, pos):
        row = self.resonance_table.rowAt(pos.y())
        if row < 0:
            return
        menu = QtWidgets.QMenu(self.resonance_table)
        remove_action = menu.addAction(theme.icon('mdi.trash-can-outline'), "Remove resonance row")
        remove_action.setShortcut(QtGui.QKeySequence("Ctrl+D"))
        remove_action.triggered.connect(lambda: self.remove_res_settings(row))
        menu.exec_(self.resonance_table.viewport().mapToGlobal(pos))

    def remove_res_settings(self, row):
        if row is None or row < 0:
            return
        # removeRow moves the current cell, which would fire the ROI-table
        # selection sync and change the active ROI as a side effect of a delete
        self._selection_sync_guard = True
        try:
            self.resonance_table.removeRow(row)
        finally:
            self._selection_sync_guard = False
        self._refresh_resonance_table_layout()
        self.callback_res_settings(row)

    def adjust_npixels(self):
        current_row = self.resonance_table.currentRow()
        widget_eps: QtWidgets.QDoubleSpinBox = self.resonance_table.cellWidget(current_row, self.res_settings_widget_columns['Pixel Threshold'])
        widget_np: QtWidgets.QDoubleSpinBox = self.resonance_table.cellWidget(current_row, self.res_settings_widget_columns['# Seed Pixels'])
        # get the epsilon value
        eps = widget_eps.value()
        # get the corresponding number of pixels above the threshold
        frames = self.mv_analyzer.return_resonance_indices(self.get_spectral_info_row(current_row))
        # get the max intensity of these frames and find the amount of pixels above the threshold
        max_i = np.max(self.mv_analyzer.raw_data_3d[frames, :, :], axis=None)
        n_pixels = np.sum(np.max(self.mv_analyzer.raw_data_3d[frames, :, :], axis=0) > max_i*eps)
        widget_np.setValue(n_pixels)

    def adjust_eps(self):
        logger.debug('Adjusting pixel threshold from the requested seed-pixel count.')
        current_row = self.resonance_table.currentRow()
        # widget_eps: QtWidgets.QDoubleSpinBox = self.resonance_table.cellWidget(current_row, self.res_settings_widget_columns['Pixel Threshold'])
        widget_np: QtWidgets.QDoubleSpinBox = self.resonance_table.cellWidget(current_row, self.res_settings_widget_columns['# Seed Pixels'])
        # get the number of pixels
        n_pixels = widget_np.value()
        # get the corresponding number of pixels above the threshold
        frames = self.mv_analyzer.return_resonance_indices(self.get_spectral_info_row(current_row))
        # get the max intensity of these frames and find the amount of pixels above the threshold
        max_i = np.max(self.mv_analyzer.raw_data_3d[frames, :, :], axis=None)
        eps = np.min(max_i)/max_i[n_pixels]
        # widget_eps.setValue(eps)

    def callback_res_settings(self, current_row):
        logger.info(f'Resonance callback triggered')
        self.update_spectral_info()
        logger.info(f'new spectral info in the mv_analyzer:{self.mv_analyzer.spectral_info}')
        # TODO: lazy variant, rehighlight all resonances when something changes, hard to keep track of all changes
        self.highlight_all_resonances()
        self._schedule_seed_preview()

    # ------------------------------------------------------------------
    # Live H-seed preview (resonance-table components without a ROI)
    # ------------------------------------------------------------------
    def _schedule_seed_preview(self, *_args):
        if getattr(self, "_seed_preview_timer", None) is not None:
            self._seed_preview_timer.start()

    def _resonance_preview_components(self) -> list[int]:
        """Components whose H seed would come from resonance-table seed pixels."""
        wanted: list[int] = []
        for row in range(self.resonance_table.rowCount()):
            component = self.get_component_index(row)
            if component is None or component in wanted:
                continue
            info = self.get_spectral_info_row(row)
            if not info or info.get('Use Gaussian'):
                continue
            if self.roi_manager.is_component_defined(component):
                continue  # a ROI / spectrum row already provides (and plots) the seed
            wanted.append(component)
        return wanted

    def _update_seed_previews(self):
        """Show resonance-driven H seeds live in the Seed spectra plot.

        Runs the same seed-pixel search and pixel-mean the analysis uses
        (`set_H_seeds_from_spectral_info`), so the dashed preview curve equals
        the H seed a run would start from. Debounced by `_seed_preview_timer`;
        deferred while a real seed build or an analysis is running.
        """
        if self.roi_manager is None or self.resonance_table is None:
            return
        if self._seed_preview_running or self._analysis_running or self._seed_building:
            self._schedule_seed_preview()
            return
        app = QtWidgets.QApplication.instance()
        if app is not None and app.activeModalWidget() is not None:
            # don't run a (possibly heavy) pixel search inside a dialog's
            # nested event loop; try again once the dialog is gone
            self._schedule_seed_preview()
            return
        plotter = self.roi_manager.roi_plotter
        wanted = [] if self.z3D_data is None else self._resonance_preview_components()
        self._seed_preview_running = True
        try:
            found: dict[int, np.ndarray] = {}
            if wanted:
                try:
                    pixels_by_component = self.find_seed_pixels(components=wanted)
                except Exception:
                    logger.debug("Seed-preview pixel search failed", exc_info=True)
                    pixels_by_component = {}
                for component, pixels in pixels_by_component.items():
                    spectra = self.z3D_data[:, pixels[0], pixels[1]]
                    found[component] = np.mean(spectra, axis=1)
            for component, spectrum in found.items():
                label = f"{self.roi_manager.component_display_text(component)} (seed px)"
                plotter.set_component_seed_spectrum(component, spectrum, label)
                # mark the found pixels in the image view (same pixels the
                # analysis would average into this component's H seed)
                self.roi_manager.set_seed_pixel_overlay(component, pixels_by_component.get(component))
            # previews of components that no longer qualify are cleared
            # (entries that also carry a Gaussian model keep the model)
            for component in list(plotter.component_gaussians.keys()):
                if component not in found:
                    plotter.set_component_seed_spectrum(component, None)
            self.roi_manager.prune_seed_pixel_overlays(set(found))
        finally:
            self._seed_preview_running = False

    def highlight_all_resonances(self):
        self.roi_manager.roi_plotter.remove_all_highlights(delete_spectral_info=True)
        for row in range(self.resonance_table.rowCount()):
            self.highlight_resonance_row(row)

    def highlight_resonance_component(self, component: int):
        logger.info('Checking if resonance info exists')
        row = self.get_row_index(component)
        if row is None:
            logger.info(f'No resonance info found for component {component}')
            return
        self.highlight_resonance_row(row)

    def highlight_resonance_row(self, row_table):
        # highlight the new resonance region in the ROI plot
        info = self.get_spectral_info_row(row_table)
        if not info:
            return
        spectral_range = np.array([info['Wavenumber'] - info['Width'], info['Wavenumber'] + info['Width']])
        logger.info(f'Highlighting spectral range: {spectral_range} for component {info["Component"]}')
        self.roi_manager.highlight_component_region(spectral_range, self.get_component_index(row_table))

    def show_W_seeds(self):
        """Open a temporary viewer for inspecting the current W maps."""
        progress_started = not self._seed_building
        previous_callback = getattr(self.mv_analyzer, "responsiveness_callback", None)
        self.mv_analyzer.set_responsiveness_callback(self._pump_seed_build_events)
        if progress_started:
            self._begin_seed_building_progress()
        try:
            self._fixed_seed_W = {}
            self._fixed_seed_W_counts = {}
            self.reload_H_seeds_from_rois()
            _, _, seed_pixels = self._make_W_seeds_from_spectral_info(make_H_seeds=True, debug_mode=False)
            self._prepare_H_seeds_for_current_scale_mode()
            self._rebuild_W_seeds_from_H(overwrite_existing=self._overwrite_existing_W_from_H)
            self._set_up_missing_W_seeds_for_current_scale_mode(skip_spectral_info=True)
            # open a new floating composite_image with the W seeds in a pyqtgraph image view
            W_seed_3d = self.mv_analyzer.seed_W.reshape(self.mv_analyzer.raw_data_3d.shape[1],
                                                        self.mv_analyzer.raw_data_3d.shape[2], -1)
            self.seed_W_view = self.make_W_seed_view(W_seed_3d, seed_pixels=seed_pixels)
            self.seed_W_view.show()
        finally:
            self.mv_analyzer.set_responsiveness_callback(previous_callback)
            if progress_started:
                self._finish_seed_building_progress()

    def make_W_seed_view(self, W_seed_3d, seed_pixels: dict = None, plot_all_seeds: bool = False):
        seed_W_view = ImageViewYX()
        seed_W_view.setImage(W_seed_3d)

        def update_color_channel(cmp: int):
            pen_color = self.roi_manager.get_color_rgba(cmp)
            cmap = pg.ColorMap(pos=np.linspace(0.0, 1.0, 2), color=np.array([[0, 0, 0, 255], pen_color]))
            seed_W_view.setColorMap(cmap)

        seed_W_view.ui.roiPlot.setMinimumSize(QtCore.QSize(0, 60))
        axis = seed_W_view.ui.roiPlot.getAxis('bottom')
        axis.setLabel("W component")
        axis.setTicks([[(i, str(i)) for i in range(int(W_seed_3d.shape[2]))]])

        update_color_channel(0)
        seed_W_view.timeLine.sigPositionChanged.connect(
            lambda line: update_color_channel(seed_W_view.currentIndex)
        )

        # Track the current scatter plot
        current_scatter = [None]  # Use a list to keep a mutable reference

        def add_scatter(pixels: dict, component: int):
            if current_scatter[0] is not None:
                seed_W_view.removeItem(current_scatter[0])  # Remove previous scatter

            if component not in pixels:
                return

            pixels = pixels[component]
            vis_pixel_pos = np.array(pixels) + 0.5
            positions = np.array([[vis_pixel_pos[1][i], vis_pixel_pos[0][i]] for i in range(len(pixels[0]))])

            scatter = pg.ScatterPlotItem(
                pos=positions,
                size=8,
                brush=pg.mkBrush(self.roi_manager.get_color_rgba(component)),
                symbol='+',
                pen=pg.mkPen(self.roi_manager.get_color_rgba(component), width=1)
            )
            seed_W_view.addItem(scatter)
            current_scatter[0] = scatter  # Update reference to new scatter

        if seed_pixels is not None:
            if plot_all_seeds:
                for component in seed_pixels.keys():
                    add_scatter(seed_pixels, component)
            else:
                add_scatter(seed_pixels, seed_W_view.currentIndex)
                seed_W_view.timeLine.sigPositionChanged.connect(
                    lambda: add_scatter(seed_pixels, seed_W_view.currentIndex)
                )

        return seed_W_view

    def update_spectral_info(self):
        logger.info('Spectral Info Updated')
        # Keep raw table info in the analyzer if you want it elsewhere
        self.mv_analyzer.update_spectral_info(self.get_all_spectral_info())
        gaussian_specs = self.get_gaussian_specs_grouped()
        logger.info(f'Gaussian specs: {gaussian_specs}')
        # delegate everything Gaussian-related to ROIManager
        self.roi_manager.update_gaussian_models_from_spectral_info(gaussian_specs)

    def get_spectral_info_row(self, row: int) -> dict[str, float | int]:
        """
        main method to extract the spectral information from the table

        Returns a dictionary with the spectral information for the selected row. If the row is incomplete, an empty dictionary is returned.
        """
        cnumber = self.get_component_index(row)

        def get_value(column_name: str, cast_type: type, default=None):
            """Helper function to extract and convert a cell value."""
            widget_pos = self.res_settings_widget_columns.get(column_name, None)
            if widget_pos is None:
                return default
            widget: QtWidgets.QDoubleSpinBox = self.resonance_table.cellWidget(row, widget_pos)

            if widget:
                if cast_type is bool:
                    try:
                        return widget.isChecked()
                    except ValueError:
                        pass
                try:
                    return cast_type(widget.value())
                except ValueError:
                    pass
            return default

        # Extract values using the helper function
        wnumber = get_value('Wavenumber', float)
        width = get_value('Width', float)
        thres = get_value('Pixel Threshold', float)
        n_pixels = get_value('# Seed Pixels', int)
        use_gauss = get_value('Use Gaussian', bool)
        amp = get_value('Amplitude', float)

        # Validate required values
        if wnumber is None or width is None or (thres is None and n_pixels is None):
            return {}

        dict_entry = {
            'Component': cnumber,
            'Wavenumber': wnumber,
            'Width': width,
            'Pixel Threshold': thres,
            '# Seed Pixels': n_pixels,
            'Use subtracted data': get_value('Use subtracted data', bool, True),
            'Use Gaussian': use_gauss,
            'Amplitude': amp
        }
        return dict_entry

    def get_spectral_info(self, component: int) -> dict[str, float | int]:
        """
        convenience method to get the spectral information for a specific component
        Args:
            component (int): The 0-based index of the component.

        """
        # iterate over all table entries and filter out the spectral information for the selected component
        info = dict()
        for row in range(self.resonance_table.rowCount()):
            # find the correct row index
            current_component: str = self.resonance_table.cellWidget(row, self.res_settings_widget_columns['Component']).currentText()
            # remove everything left from the last space to receive the component number
            current_component = self.get_component_index(row)
            if int(current_component) == component:
                info = self.get_spectral_info_row(row)
        return info

    def get_spectral_infos(self, component: int) -> list[dict[str, float | int]]:
        """
        convenience method to get all spectral information for a specific component
        Args:
            component (int): The 0-based index of the component.
        """
        infos = []
        for row in range(self.resonance_table.rowCount()):
            if self.get_component_index(row) == component:
                infos.append(self.get_spectral_info_row(row))
        return infos

    def get_all_spectral_info(self) -> list[dict[str, float | int]]:
        """ convenience method to get all spectral information from the table, only returns valid entries """
        info = []
        for row in range(self.resonance_table.rowCount()):
            info.append(self.get_spectral_info_row(row))
        return info

    def get_gaussian_specs_grouped(self) -> dict[int, list[tuple[float, float, float]]]:
        """
        Collect Gaussian peak definitions per component from the resonance table.

        Returns
        -------
        dict:
            {
              comp_idx: [(center, hwhm, amplitude), ...],
              ...
            }

            Each dict key contains a list of tuples defining Gaussian peaks for that component.
        """
        gaussians: dict[int, list[tuple[float, float, float]]] = {}

        for info in self.get_all_spectral_info():
            # skip empty/invalid rows
            if not info:
                continue

            # respect the "Use Gaussian" checkbox
            if not info.get("Use Gaussian", False):
                continue

            comp = int(info["Component"])
            center = float(info["Wavenumber"])
            hwhm  = float(info["Width"])           # interpret 'Width' column as HWHM
            amp   = float(info.get("Amplitude", 65535.0))

            gaussians.setdefault(comp, []).append((center, hwhm, amp))

        return gaussians

    def get_component_index(self, row: int):
        """
        Returns the component index (0-based) for the given row in the resonance table.
        Note: Displayed component 1 is internally represented as 0 etc.
        """
        component_combobox: QtWidgets.QComboBox = self.resonance_table.cellWidget(row, self.res_settings_widget_columns['Component'])
        if component_combobox is None:
            return None
        # Items are in component order, so the index is the component number.
        # Item texts may carry user-defined names and must not be parsed.
        idx = component_combobox.currentIndex()
        return idx if idx >= 0 else None

    def _refresh_component_combo_texts(self, component_number: int, _label: str = ""):
        """Mirror the ROI table's component names into the resonance-table combos."""
        if self.roi_manager is None or self.resonance_table is None:
            return
        if not 0 <= component_number < 9:
            return
        text = self.roi_manager.component_display_text(component_number)
        col = self.res_settings_widget_columns['Component']
        for row in range(self.resonance_table.rowCount()):
            combo = self.resonance_table.cellWidget(row, col)
            if isinstance(combo, QtWidgets.QComboBox) and component_number < combo.count():
                combo.setItemText(component_number, text)

    def _on_roi_component_selected(self, component: int):
        """A ROI row was selected: highlight the matching resonance row."""
        if self._selection_sync_guard or component < 0 or self.resonance_table is None:
            return
        row = self.get_row_index(component)
        if row is None or row == self.resonance_table.currentRow():
            return
        self._selection_sync_guard = True
        try:
            self.resonance_table.selectRow(row)
        finally:
            self._selection_sync_guard = False

    def _on_resonance_selection_changed(self, current_row: int, *_args):
        """A resonance row was selected: select the matching component's ROI."""
        if self._selection_sync_guard or self.roi_manager is None or current_row < 0:
            return
        component = self.get_component_index(current_row)
        if component is None:
            return
        for row in range(self.roi_manager.roi_table.rowCount()):
            if self.roi_manager.component_number_from_table_index(row) == component:
                if row == self.roi_manager.roi_table.currentRow():
                    return
                self._selection_sync_guard = True
                try:
                    self.roi_manager._select_roi_by_row(row, ensure_table_visible=True)
                finally:
                    self._selection_sync_guard = False
                return

    def get_row_index(self, component_idx: int) -> int | None:
        """
        Returns the row number of the component in the table. If multiple components are found, the first one is returned.
        If no component is found, None is returned.

        Parameters
        ----------
        component

        Returns
        ------
        """
        # find the row number of the component in the table
        for row in range(self.resonance_table.rowCount()):
            if self.get_component_index(row) == component_idx:
                return row
        return None

    def get_row_indices(self, component_idx: int) -> list[int] | None:
        rows = []
        for row in range(self.resonance_table.rowCount()):
            if self.get_component_index(row) == component_idx:
                rows.append(row)
        return rows if rows else None

    def _make_W_seeds_from_spectral_info(self, make_H_seeds=True, debug_mode=True) -> Tuple[np.ndarray, np.ndarray, dict[int, tuple[np.ndarray, np.ndarray]]]:
        """
        Creates W seeds from the spectral information in the resonance table.
        Takes into account the ROI definitions in the ROI manager for H seeds.
        The created seeds are passed to the MV analyzer.

        If a fixed seed of W, i.e. an image, is present in a dummy roi, all spectral
        information is disregarded and the input image will always be treated as fixed seed.

        Important! This function cannot be moved to the MV analyzer, as it depends on the GUI elements for spectral info and ROIs.

        """
        logger.info(f"Processing spectral info to create W {'and H' if make_H_seeds else ''} seeds")
        # get the spectral information from the table
        # convert the wavenumber to indices
        seed_W = np.zeros((self.mv_analyzer.data_2d.shape[0], self.mv_analyzer.get_n_components()))
        fixed_w_components = set()

        if self._fixed_seed_W:
            for comp, fixed_W in self._fixed_seed_W.items():
                if comp < seed_W.shape[1] and fixed_W.shape[0] == seed_W.shape[0]:
                    seed_W[:, comp] = fixed_W
                    fixed_w_components.add(comp)
                    logger.info(f'Setting fixed W seed for component {comp} from ROI')
                else:
                    logger.warning(f'Fixed W seed for component {comp} has incompatible shape and is ignored.')

        # iterate over all components and create the W seeds
        for i in range(self.mv_analyzer.get_n_components()):
            self._pump_seed_build_events()
            # check if any spectral info exists for this component
            info_dict_list = self.get_spectral_infos(i)
            if not info_dict_list:
                logger.info(f'No spectral info found for component W[{i}], skipping W seed creation for now.')
                continue
            if i in fixed_w_components:
                logger.info(
                    'Skipping spectral-info W seed creation for component %s because a fixed W seed is present.',
                    i,
                )
                continue

            # collect all resonance indices for this component, slices where resonance is expected
            res_indices = np.array([], dtype=int)
            for info_dict in info_dict_list:
                res_indices = np.append(res_indices, self.mv_analyzer.return_resonance_indices(info_dict))

            # uniform weights over the collected resonance slices
            weights = np.ones(res_indices.size)
            data = self.mv_analyzer.data_2d
            if self.resonance_table.cellWidget(self.get_row_index(i),
                                               self.res_settings_widget_columns['Use subtracted data']).isChecked():
                data = self.mv_analyzer.resonance_data_2d

            if res_indices.size > 0:
                seed = np.average(data[..., res_indices], axis=1, weights=weights)
                seed_W[..., i] = self.mv_analyzer._scale_w_seed_to_unity(seed)
            self._pump_seed_build_events()

        self.mv_analyzer.set_W_seed_matrix(seed_W)

        n_components = self.mv_analyzer.get_n_components()
        # 2. Find Seed Pixels
        # Optimization: We check which components actually NEED pixel searching
        # Only search if NO ROI defined AND "Use Gaussian" is NOT checked
        # --- 2. Determine H Seed Source and Find Pixels if needed ---
        seed_H = np.zeros((n_components, self.wavenumbers.size))
        seed_pixel_dict = {}

        if make_H_seeds:
            # Identify components that must use the pixel search fallback
            seed_pixel_dict = self._check_and_find_seeds(n_components)

            # --- 3. Fill H Seeds based on determined source ---
            for i in range(n_components):
                self._pump_seed_build_events()
                # Priority 1: Existing ROI
                if self.roi_manager.is_component_defined(i):
                    decision_str = 'Existing user ROI'
                    # seed_H[i, :] = self.roi_manager.get_component_seed(i)
                    logger.info(f"Seed H[{i}] is already set from {decision_str}")
                    # self.mv_analyzer.set_H_seed(i, seed_H[i, :], flag_background=)
                    continue
                else:
                    logger.info(f"No ROI defined for component H{i}; Trying to process spectral info.")

                """
                # removed redundant block since Gaussians are set as dummy ROIs in the ROI manager
                
                # Priority 2: Gaussian (Check if *any* info entry has it checked)
                print(f"{i=}")
                print(f"{self.get_spectral_infos(i)=}")
                infos = self.get_spectral_infos(i)

                # check if any spectral info requests a Gaussian
                use_gaussian_for_comp = any(info.get('Use Gaussian', False) for info in infos)

                if use_gaussian_for_comp:
                    gaussian_accum = np.zeros_like(self.wavenumbers)
                    for info in infos:
                        # concatenate the gaussians
                        if info.get('Use Gaussian', False):
                            amp = info.get('Amplitude', 65_535)
                            gaussian_accum += self._generate_gaussian(info['Wavenumber'], info['Width'], amp)
                    decision_str = 'Gaussian user input'
                    seed_H[i, :] = gaussian_accum
                    logger.info(f"Set seed H[{i}] from {decision_str}")
                    self.mv_analyzer.set_H_seed(i, seed_H[i, :])
                    continue
                """
                # Priority 3: Seed Pixels (only for components where we searched and found them)
                # Create H spectrum from seed pixels
                if i in seed_pixel_dict:
                    pixels = seed_pixel_dict[i]
                    use_subtracted = False
                    row = self.get_row_index(i)
                    if row is not None:
                        use_subtracted = self.resonance_table.cellWidget(row, self.res_settings_widget_columns[
                            'Use subtracted data']).isChecked()

                    # Select data source
                    data_3d = self.mv_analyzer.resonance_data_zyx if use_subtracted else self.z3D_data

                    # Extract spectra from pixels
                    spectra = data_3d[:, pixels[0], pixels[1]]

                    # Calculate mean spectrum
                    decision_str = 'Seed Pixels'
                    seed_H[i, :] = np.mean(spectra, axis=1)
                    logger.info(f"Set seed H[{i}] from {decision_str}")
                    self.mv_analyzer.set_H_seed(i, seed_H[i, :])
                else:
                    logger.info(f"No valid seed source found for component H[{i}]; it will need to be randomly initialized later.")
                self._pump_seed_build_events()

        if debug_mode:
            self.show_seed_window(seed_W.reshape(self.mv_analyzer.raw_data_3d.shape[1],
                                                 self.mv_analyzer.raw_data_3d.shape[2], -1),
                                  seed_H,
                                  seed_pixel_dict)

        return seed_W, seed_H, seed_pixel_dict
        # idea: thresholding for W seeds

    def _find_free_component_index(self) -> int | None:
        n = self.mv_analyzer.get_n_components()
        used = set()

        # used by resonance table
        for r in range(self.resonance_table.rowCount()):
            c = self.get_component_index(r)
            if c is not None:
                used.add(int(c))

        # used by ROI manager
        for c in range(n):
            try:
                if self.roi_manager.is_component_defined(c):
                    used.add(c)
            except Exception:
                pass

        for c in range(n):
            if c not in used:
                return c
        return None

    def rolling_background_component_from_projection(self):
        """
        Create a background component using a simple projection of the current
        hyperspectral stack as reference image for the rolling-ball background.

        Returns
        -------

        """
        if self.mv_analyzer.raw_data_3d is None:
            QtWidgets.QMessageBox.information(self.analysis_widget, "Info", "Load an image stack first.")
            return

        projection_mode = self.rolling_ball_projection_combo.currentData() if hasattr(self, "rolling_ball_projection_combo") else "mean"
        if projection_mode == "max":
            projection_image = np.max(self.mv_analyzer.raw_data_3d, axis=0)
        elif projection_mode == "min":
            projection_image = np.min(self.mv_analyzer.raw_data_3d, axis=0)
        else:
            projection_image = np.mean(self.mv_analyzer.raw_data_3d, axis=0)

        self._rolling_ball_background(projection_image)

    def _rolling_ball_background(self, img_2d: np.ndarray):
        bg_comp = self._find_free_component_index()
        if bg_comp is None:
            # simplest behavior: grow by one
            new_n = self.mv_analyzer.get_n_components() + 1
            self.num_components_spinbox.setValue(new_n)  # triggers mv_analyzer.update_components
            bg_comp = new_n - 1

        radius = int(self.rolling_ball_radius.value())
        sigma = float(self.rolling_ball_sigma.value())

        W_bg, H_bg = self.mv_analyzer.create_background_component_from_reference(img_2d,
                                                                                 background_component=int(bg_comp),
                                                                                 radius_px=radius,
                                                                                 smooth_sigma=sigma,
                                                                                 write_into_seeds=False)

        def add_background_roi():
            self.roi_manager.add_dummy_roi(
                H_bg,
                component_number=int(bg_comp + 1),
                is_background=True,
                spectrum_name="RollingBall BG",
                fixed_W=W_bg,
                seed_H_enabled=False,
            )

        if self.rolling_ball_preview_dialog is not None:
            self.rolling_ball_preview_dialog.close()
            self.rolling_ball_preview_dialog = None

        bg_W_view = self.make_W_seed_view(
            W_bg.reshape(self.mv_analyzer.raw_data_3d.shape[1], self.mv_analyzer.raw_data_3d.shape[2], -1)
        )

        class RollingBallPreviewDialog(QtWidgets.QDialog):
            def __init__(self, parent, image_view, component_number: int, add_callback):
                super().__init__(parent)
                self._add_callback = add_callback
                self._added = False
                self.setWindowTitle(f"Background W Component {component_number}")
                self.resize(640, 720)

                layout = QtWidgets.QVBoxLayout(self)
                layout.setContentsMargins(10, 10, 10, 10)
                layout.setSpacing(8)

                info_label = QtWidgets.QLabel(
                    "Inspect the rolling-ball background map below. "
                    "Press 'Add Background ROI' to store it as a dummy ROI with fixed W."
                )
                info_label.setWordWrap(True)
                layout.addWidget(info_label)
                layout.addWidget(image_view, stretch=1)

                button_row = QtWidgets.QHBoxLayout()
                button_row.addStretch(1)
                add_button = QtWidgets.QPushButton("Add Background ROI")
                add_button.clicked.connect(self._accept_and_add)
                button_row.addWidget(add_button)
                layout.addLayout(button_row)

            def _accept_and_add(self):
                if not self._added:
                    self._add_callback()
                    self._added = True
                self.close()

            def closeEvent(self, event: QtGui.QCloseEvent):
                if self._added:
                    event.accept()
                    return

                reply = QtWidgets.QMessageBox.question(
                    self,
                    "Add Background ROI",
                    "Do you want to add this rolling-ball background component as a dummy ROI with fixed W seed before closing?",
                    QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No | QtWidgets.QMessageBox.Cancel,
                    QtWidgets.QMessageBox.Yes,
                )
                if reply == QtWidgets.QMessageBox.Yes:
                    self._add_callback()
                    self._added = True
                    event.accept()
                elif reply == QtWidgets.QMessageBox.No:
                    event.accept()
                else:
                    event.ignore()

        preview_dialog = RollingBallPreviewDialog(
            self.analysis_widget,
            bg_W_view,
            bg_comp + 1,
            add_background_roi,
        )
        preview_dialog.setAttribute(QtCore.Qt.WA_DeleteOnClose, True)
        preview_dialog.destroyed.connect(lambda *_: setattr(self, "rolling_ball_preview_dialog", None))
        self.rolling_ball_preview_dialog = preview_dialog
        preview_dialog.show()
        preview_dialog.raise_()
        preview_dialog.activateWindow()

    def _check_and_find_seeds(self, n_components: int, debug_mode: bool = debug) -> dict[int, tuple[np.ndarray, np.ndarray]]:
        """
        Identify components that need seed pixel searching and perform the search.
        Parameters
        ----------
        n_components
        debug_mode

        Returns
        -------

        """
        components_needing_pixels = []
        seed_pixel_dict = {}
        # Check the source priority (ROI -> Gaussian -> Pixel) for all components
        for i in range(n_components):
            row = self.get_row_index(i)
            has_roi = self.roi_manager.is_component_defined(i)

            # Check if we are forced to use Gaussian for this component
            use_gaussian_checked = False
            if row is not None:
                # Assumes "Use Gaussian" is checked
                use_gaussian_checked = self.resonance_table.cellWidget(row, self.res_settings_widget_columns[
                    'Use Gaussian']).isChecked()

            # If no ROI and no Gaussian, this component needs the pixel search
            if not has_roi and not use_gaussian_checked:
                components_needing_pixels.append(i)

        logger.info(f"{components_needing_pixels=}")
        # Perform pixel search only for the required components
        if components_needing_pixels:
            # find the seed pixels for these components
            seed_pixel_dict = self.find_seed_pixels(components=components_needing_pixels, debug_mode=debug_mode)
        return seed_pixel_dict

    def find_seed_pixels(
            self,
            find_for_all: bool = False,
            components: list[int] = None,
            unique_seed_pixels: bool = True,
            debug_mode: bool = debug
    ) -> dict[int, tuple[np.ndarray, np.ndarray]]:
        """
        Find seed pixels for the specified components.

        Args:
            unique_seed_pixels (bool): if True, ensures seed pixels are unique across
                components (by excluding them from subsequent searches).
            find_for_all (bool): if True, finds seed pixels for all components regardless
                of ROI. (Ignored if 'components' list is provided)
            components (list[int]): List of component indices (0-based) to search for.
                If None and not find_for_all, it searches based on current ROI status.
            debug_mode (bool): if True, show the seed pixels in a new composite_image.
            metric (str): "intensity" → use max intensity in resonance frames (old behavior);
                          "score"     → use SNR-like score: resonance peak vs baseline.

        Returns:
            dict[int, tuple[np.ndarray, np.ndarray]]:
                Key is component index, value is (y_coords, x_coords) of seed pixels.
        """
        metric = self._seed_pixel_mode
        logger.info(f'Starting seed pixel search with {metric} metric.')
        # Determine the components to process
        components_to_process = components
        if components_to_process is None:
            components_to_process = list(range(self.mv_analyzer.get_n_components()))

        logger.info(f'Searching for seed pixels for components: {components_to_process}')
        background_components = self.roi_manager.get_background_components()
        excluded_pixels = self.roi_manager.get_components_pixels(background_components)
        seed_pixels_for_component: dict[int, tuple[np.ndarray, np.ndarray]] = {}

        for i in components_to_process:
            self._pump_seed_build_events()
            # Skip if explicitly checking for components without ROI and this one has one,
            # unless find_for_all is True.
            if not find_for_all and self.roi_manager.is_component_defined(i):
                logger.info(f'Skipping component {i} as it has a defined ROI and find_for_all is False.')
                continue

            # get all spectral info rows for this component
            spectral_info_list = self.get_spectral_infos(i)
            if not spectral_info_list:
                logger.warning(f'No spectral information found for component {i}')
                continue

            # --- Aggregate resonance frames AND parameters from *all* spectral infos ---
            frames = np.array([], dtype=int)
            epsilons = []
            n_pixels_list = []

            for spectral_info in spectral_info_list:
                # collect resonance indices
                frames = np.append(frames, self.mv_analyzer.return_resonance_indices(spectral_info))

                # collect thresholds / N_pixels if present
                eps = spectral_info.get('Pixel Threshold')
                if eps is not None and eps > 0:
                    epsilons.append(float(eps))

                npix = spectral_info.get('# Seed Pixels')
                if npix is not None and npix > 0:
                    n_pixels_list.append(int(npix))

            # unique frames (in case multiple specs share frames)
            frames = np.unique(frames)

            if frames.size == 0:
                logger.warning(f'No resonance indices found for component {i}')
                continue

            # combine epsilon and N_pixels from all rows:
            # - epsilon: use smallest (most permissive) epsilon
            # - N_pixels: sum of requested pixels across all peaks
            epsilon = min(epsilons) if epsilons else None
            N_pixels = int(np.sum(n_pixels_list)) if n_pixels_list else None

            # --- Decide on Threshold Method (no popup) ---
            use_epsilon = (epsilon is not None and epsilon > 0)

            if use_epsilon and N_pixels is not None:
                # If both are available, we treat N_pixels as fallback if epsilon too strict.
                # For now we choose the same logic as before: prefer N_pixels if >0.
                if N_pixels > 0:
                    use_epsilon = False
                else:
                    use_epsilon = True

            if N_pixels is None or N_pixels <= 0:
                use_epsilon = True

            # --- Log & Data Preparation ---
            logger.info(f'Finding seed pixels for component {i} in frames {frames.tolist()}')
            # float32, not float(=float64): this is a full-frames copy of the
            # cube, and the metric below only ranks pixels of (u)int16 data.
            frames_of_interest = self.z3D_data[frames, ...].astype(np.float32)

            # Exclude the background pixels by setting them to a very low score later
            # (we'll explicitly overwrite metric_frame for these).
            # No need to touch frames_of_interest directly anymore.

            # --- Build metric frame ---
            if metric.lower() == "score":
                # 1) "Signal": max intensity in resonance frames
                signal_frame = np.mean(frames_of_interest, axis=0)

                # 2) "Baseline": mean intensity outside resonance frames
                n_frames_total = self.z3D_data.shape[0]
                all_frames = np.arange(n_frames_total)
                outside_frames = np.setdiff1d(all_frames, frames)

                if outside_frames.size > 0:
                    # dtype-accumulated mean: no full float copy of the
                    # (nearly whole) stack just to average it.
                    baseline_frame = np.mean(
                        self.z3D_data[outside_frames, ...], axis=0, dtype=np.float32
                    )
                else:
                    baseline_frame = np.zeros_like(signal_frame)

                # 3) SNR-like score: high if bright at resonance and dim elsewhere
                eps = 1e-6
                metric_frame = (signal_frame - baseline_frame) / (baseline_frame + eps)
                metric_frame[metric_frame < 0] = 0.0  # clip negatives
                logger.info(f"Using 'score' metric for component {i}.")
            else:
                # Pure intensity (old behavior): maximum intensity in resonance frames
                metric_frame = np.amax(frames_of_interest, axis=0)
                logger.info(f"Using 'intensity' metric for component {i}.")

            # Make absolutely sure excluded pixels are never picked
            if excluded_pixels.size:
                metric_frame[excluded_pixels[0], excluded_pixels[1]] = -np.inf

            # --- Find Pixels ---
            if use_epsilon:
                max_pixel_val = np.nanmax(metric_frame)
                if not np.isfinite(max_pixel_val):
                    logger.warning(f"Metric frame for component {i} has no finite values.")
                    continue

                seed_pixels = np.where(metric_frame > max_pixel_val * (epsilon if epsilon is not None else 0.0))
                logger.info(
                    f"Using Pixel Threshold ({epsilon}) for component {i}. "
                    f"Found {seed_pixels[0].size} pixels."
                )
            else:
                # Find the N_pixels highest metric values
                flat = metric_frame.ravel()
                # handle case where everything might be -inf
                if not np.isfinite(flat).any():
                    logger.warning(f"Metric frame for component {i} has no finite values.")
                    continue

                sorted_idx = np.argsort(flat)  # ascending
                N_pixels = int(N_pixels)
                N_pixels = min(N_pixels, flat.size)

                seed_pixels_flat = sorted_idx[-N_pixels:]
                seed_pixels = np.unravel_index(seed_pixels_flat, metric_frame.shape)
                logger.info(f"Using N_pixels ({N_pixels}) for component {i}.")

            # --- Store / update exclusion ---
            if seed_pixels[0].size > 0:
                seed_pixels_for_component[i] = seed_pixels
                if unique_seed_pixels:
                    # Append the found seed pixels to the excluded set for subsequent components
                    new_pixels = np.array(seed_pixels)
                    if excluded_pixels.size == 0:
                        excluded_pixels = new_pixels
                    else:
                        excluded_pixels = np.concatenate((excluded_pixels, new_pixels), axis=1)
                    logger.debug(
                        f'Added seed pixels for component {i} to the excluded pixels. '
                        f'New shape: {excluded_pixels.shape}'
                    )
            else:
                logger.warning(f"No seed pixels found for component {i} with current settings.")
            self._pump_seed_build_events()

        return seed_pixels_for_component

    def set_H_seeds_from_spectral_info(self):
        # check if the seed H matrix is already initialized by a spatial ROI for defined resonances in the table
        # if not, create a seed H matrix entry by finding seed pixels
        seed_pixels = self.find_seed_pixels(find_for_all=False)
        # set the seeds in the MV analyzer object
        for component, pixels in seed_pixels.items():
            # get the spectrum for each pixel
            spectra = self.z3D_data[:, pixels[0], pixels[1]]
            mean_spectrum = np.mean(spectra, axis=1)
            logger.debug('Setting H seed for component %s from %s seed pixels.', component, pixels[0].size)
            self.mv_analyzer.set_H_seed(component, mean_spectrum)

    def update_image_data(self, img, wavenumbers):
        self.z3D_data = img
        self.wavenumbers = wavenumbers
        self.mv_analyzer.update_image_data(img, self.mv_analyzer.get_n_components(), self.wavenumbers)
        logger.info(f"Analysis Manager: Image of shape {img.shape} and wavenumbers of length {len(wavenumbers)} updated in mv_analyzer.")
        logger.info(f"Analysis Manager: Image dtype {img.dtype}")
        logger.info(f"Analysis Manager: Image contains zeros: {np.any(img == 0)}")
        # New data invalidates the dataset diagnostics (the cache is keyed by
        # cube content). The SVD stays on demand: recompute right away only
        # when the dialog is open, otherwise the badge just drops its K_eff
        # part until the dialog is opened again.
        if self._diagnostics_dialog is not None and self._diagnostics_dialog.isVisible():
            self._diagnostics_dialog.refresh()
        self.update_diagnostics_badges()
        self._schedule_seed_preview()

    def update_modified_data(self, data: np.ndarray):
        self.mv_analyzer.update_resonance_image_data(data)

    def update_wavenumbers(self, wavenumbers):
        self.wavenumbers = wavenumbers
        self.mv_analyzer.update_wavenumbers(wavenumbers)
        self.roi_manager.update_wavenumbers(wavenumbers)

    # ---- import and export
    def export_resonance_table_state(self) -> list[dict]:
        out = []
        for row in range(self.resonance_table.rowCount()):
            comp_cb = self.resonance_table.cellWidget(row, self.res_settings_widget_columns["Component"])
            wn_sb = self.resonance_table.cellWidget(row, self.res_settings_widget_columns["Wavenumber"])
            wd_sb = self.resonance_table.cellWidget(row, self.res_settings_widget_columns["Width"])
            np_sb = self.resonance_table.cellWidget(row, self.res_settings_widget_columns["# Seed Pixels"])
            sub_cb = self.resonance_table.cellWidget(row, self.res_settings_widget_columns["Use subtracted data"])
            ga_cb = self.resonance_table.cellWidget(row, self.res_settings_widget_columns["Use Gaussian"])
            amp_sb = self.resonance_table.cellWidget(row, self.res_settings_widget_columns["Amplitude"])

            out.append({
                "Component": int(comp_cb.currentIndex()) if comp_cb is not None else 0,
                "Wavenumber": float(wn_sb.value()) if wn_sb is not None else 0.0,
                "Width": float(wd_sb.value()) if wd_sb is not None else 0.0,
                "# Seed Pixels": int(np_sb.value()) if np_sb is not None else 0,
                "Use subtracted data": bool(sub_cb.isChecked()) if sub_cb is not None else True,
                "Use Gaussian": bool(ga_cb.isChecked()) if ga_cb is not None else False,
                "Amplitude": float(amp_sb.value()) if amp_sb is not None else 65535.0,
            })
        return out

    def import_resonance_table_state(self, rows: list[dict]):
        # clear table
        while self.resonance_table.rowCount() > 0:
            self.resonance_table.removeRow(0)

        for r in rows:
            self.add_resonance_settings()
            row = self.resonance_table.rowCount() - 1

            blockers = []
            for key in ["Component", "Wavenumber", "Width", "# Seed Pixels", "Use subtracted data", "Use Gaussian",
                        "Amplitude"]:
                w = self.resonance_table.cellWidget(row, self.res_settings_widget_columns[key])
                if w is not None:
                    blockers.append(QtCore.QSignalBlocker(w))

            comp_cb = self.resonance_table.cellWidget(row, self.res_settings_widget_columns["Component"])
            if comp_cb is not None:
                comp_cb.setCurrentIndex(int(r.get("Component", 0)))

            self.resonance_table.cellWidget(row, self.res_settings_widget_columns["Wavenumber"]).setValue(
                float(r.get("Wavenumber", 0.0)))
            self.resonance_table.cellWidget(row, self.res_settings_widget_columns["Width"]).setValue(
                float(r.get("Width", 0.0)))
            self.resonance_table.cellWidget(row, self.res_settings_widget_columns["# Seed Pixels"]).setValue(
                int(r.get("# Seed Pixels", 150)))

            sub_cb = self.resonance_table.cellWidget(row, self.res_settings_widget_columns["Use subtracted data"])
            if sub_cb is not None:
                sub_cb.setChecked(bool(r.get("Use subtracted data", True)))

            ga_cb = self.resonance_table.cellWidget(row, self.res_settings_widget_columns["Use Gaussian"])
            if ga_cb is not None:
                ga_cb.setChecked(bool(r.get("Use Gaussian", False)))

            self.resonance_table.cellWidget(row, self.res_settings_widget_columns["Amplitude"]).setValue(
                float(r.get("Amplitude", 65535)))

            del blockers

        # The component combobox is restored under signal blockers above, so the
        # usual currentIndexChanged path never gets a chance to sync the row color
        # button from the shared component color manager.
        self.reload_colors()

        # now propagate to analyzer + gaussian dummy ROIs + highlights
        self.update_spectral_info()
        self.highlight_all_resonances()

    def export_seed_init_state(self) -> dict:
        mode = self.mv_analyzer.w_seed_mode
        if self.w_seed_mode_dropdown is not None:
            mode = self.w_seed_mode_dropdown.itemData(self.w_seed_mode_dropdown.currentIndex())

        seed_pixel_metric = self._seed_pixel_mode
        if self.seed_pixel_mode_dropdown is not None:
            seed_pixel_metric = self.seed_pixel_mode_dropdown.currentText()

        return {
            "w_seed_mode": mode,
            "overwrite_existing_w_from_h": bool(self._overwrite_existing_W_from_H),
            "normalize_h_to_unity": bool(self._normalize_H_to_unity),
            "seed_pixel_metric": seed_pixel_metric,
            "fixed_h_nnls_mode": bool(self._fixed_h_mode_enabled()),
            "fixed_h_nnls_only": bool(self._use_fixed_h_nnls_only()),
            "fast_multislice_nnmf": bool(self._use_fast_multislice_nnmf()),
            "scale_results_to_16bit": bool(self.scale_w_to_16bit_enabled()),
        }

    def import_seed_init_state(self, state: dict | list | tuple | None):
        if state is None:
            return

        if isinstance(state, dict):
            settings = dict(state)
        elif isinstance(state, (list, tuple)) and len(state) >= 3:
            full, avg, h_weighted = [bool(v) for v in state[:3]]
            if h_weighted:
                mode = "H weights"
            elif full:
                mode = "Homogeneous (empty)"
            elif avg:
                mode = "Average image"
            else:
                mode = "NNLS abundance map"
            settings = {
                "w_seed_mode": mode,
                "overwrite_existing_w_from_h": False,
            }
        else:
            return

        mode = settings.get("w_seed_mode", "NNLS abundance map")
        if self.w_seed_mode_dropdown is not None:
            blocker = QtCore.QSignalBlocker(self.w_seed_mode_dropdown)
            for idx in range(self.w_seed_mode_dropdown.count()):
                if self.w_seed_mode_dropdown.itemData(idx) == mode:
                    self.w_seed_mode_dropdown.setCurrentIndex(idx)
                    break
            del blocker
        self.mv_analyzer.set_W_seed_mode(mode)

        overwrite_existing = bool(settings.get("overwrite_existing_w_from_h", False))
        self._set_overwrite_W_from_H(overwrite_existing)
        if self.overwrite_W_from_H_check is not None:
            blocker = QtCore.QSignalBlocker(self.overwrite_W_from_H_check)
            self.overwrite_W_from_H_check.setChecked(overwrite_existing)
            del blocker

        normalize_h_to_unity = bool(settings.get("normalize_h_to_unity", False))
        if self.normalize_H_to_unity_check is not None:
            blocker = QtCore.QSignalBlocker(self.normalize_H_to_unity_check)
            self.normalize_H_to_unity_check.setChecked(normalize_h_to_unity)
            del blocker
        self._set_normalize_H_to_unity(normalize_h_to_unity)

        seed_pixel_metric = settings.get("seed_pixel_metric")
        if seed_pixel_metric in {"Max Intensity", "Score"}:
            self._seed_pixel_mode = seed_pixel_metric
            if self.seed_pixel_mode_dropdown is not None:
                blocker = QtCore.QSignalBlocker(self.seed_pixel_mode_dropdown)
                self.seed_pixel_mode_dropdown.setCurrentText(seed_pixel_metric)
                del blocker

        fixed_h_mode = bool(
            settings.get(
                "fixed_h_nnls_mode",
                bool(settings.get("fixed_h_nnls_only", False)),
            )
        )
        if self.fixed_h_nnls_only_check is not None:
            blocker = QtCore.QSignalBlocker(self.fixed_h_nnls_only_check)
            self.fixed_h_nnls_only_check.setChecked(fixed_h_mode)
            del blocker
        self._sync_fixed_h_mode_seed_requirements()

        if self.fast_multislice_nnmf_check is not None:
            blocker = QtCore.QSignalBlocker(self.fast_multislice_nnmf_check)
            self.fast_multislice_nnmf_check.setChecked(bool(settings.get("fast_multislice_nnmf", False)))
            del blocker

        if self.scale_w_to_16bit_check is not None:
            blocker = QtCore.QSignalBlocker(self.scale_w_to_16bit_check)
            scale_results = bool(
                settings.get(
                    "scale_results_to_16bit",
                    settings.get("scale_w_to_16bit", settings.get("scale_nnmf_result_to_max", True)),
                )
            )
            self.scale_w_to_16bit_check.setChecked(scale_results)
            del blocker

    def _refresh_spectral_column_labels(self):
        # Header display text only; the internal column keys "Wavenumber"/"Width" stay stable.
        wn_col = self.res_settings_widget_columns.get("Wavenumber")
        wd_col = self.res_settings_widget_columns.get("Width")
        axis_labels = getattr(self, "axis_labels", None)
        unit = normalize_spectral_unit(getattr(self, "spectral_units", "cm⁻¹"))
        use_channels = axis_labels is not None or is_index_unit(unit)
        wn_label = "Channel" if use_channels else ("Wavelength (nm)" if unit == "nm" else "Wavenumber (cm⁻¹)")
        wd_label = "Width (channels)" if use_channels else ("Width (nm)" if unit == "nm" else "Width (cm⁻¹)")
        suffix = " ch" if use_channels else spectral_unit_suffix(unit)
        if wn_col is not None:
            item = self.resonance_table.horizontalHeaderItem(wn_col)
            if item:
                item.setText(wn_label)
        if wd_col is not None:
            item = self.resonance_table.horizontalHeaderItem(wd_col)
            if item:
                item.setText(wd_label)

        # Spinbox suffixes for existing rows
        for row in range(self.resonance_table.rowCount()):
            wn_sb = self.resonance_table.cellWidget(row, wn_col) if wn_col is not None else None
            wd_sb = self.resonance_table.cellWidget(row, wd_col) if wd_col is not None else None
            if hasattr(wn_sb, "setSuffix"):
                wn_sb.setSuffix(suffix)
            if hasattr(wd_sb, "setSuffix"):
                wd_sb.setSuffix(suffix)

    def set_axis_labels(self, labels):
        self.axis_labels = None if labels is None else [str(label) for label in labels]
        self._refresh_spectral_column_labels()

    def set_spectral_units(self, unit: str):
        unit = normalize_spectral_unit(unit)
        self.spectral_units = unit
        self.mv_analyzer.set_spectral_units(unit)
        self._refresh_spectral_column_labels()

        # If seed window is open, update its axis label too
        if getattr(self, "seed_window", None) is not None:
            self.seed_window.set_spectral_units(unit)

class SeedWidget(QtWidgets.QWidget):
    default_colors = CompositeImageViewWidget.colormap_colors
    def __init__(self, seed_W_3d: np.ndarray, seed_H: np.ndarray, wavenumbers,
                 seed_pixels: dict or None = None, color_getter=None, label_getter=None,
                 diagnostics_callback=None,):
        super(SeedWidget, self).__init__()
        self.diagnostics_callback = diagnostics_callback
        self.diagnostics_badge = None
        self.seed_W_3d = seed_W_3d
        self.seed_H = seed_H
        self.wavenumbers = wavenumbers
        self.spectral_units = "cm⁻¹"
        self.seed_H_plot = pg.PlotWidget()
        self.seed_H_plot.addLegend()
        self.seed_W_view = ImageViewYX()
        # Composite (false-color) view of all W seeds at once.
        self.composite_view = ImageViewYXC()
        self.seed_pixels = seed_pixels
        self.get_color = color_getter if color_getter is not None else lambda i: self.default_colors[i]
        self.get_label = label_getter if label_getter is not None else (lambda i: f'Component {i}')
        self.h_curves = []
        self.current_component_label = None
        self.scatters = []
        self.change_colormap_on_change = True
        self.seed_plot_signal = False
        self.colormap_signal = None
        self.setWindowTitle('Seed Visualization')
        self.init_ui()

    def init_ui(self):
        self.seed_W_view.setImage(self.seed_W_3d)

        # Curves are stored so they can be recolored and
        # highlighted later without rebuilding the whole plot.
        self._plot_h_curves()
        self.seed_H_plot.setLabel('left', 'Intensity')
        self.seed_H_plot.setLabel('bottom', spectral_axis_label(self.spectral_units))

        # The composite is an RGB image; hide the per-channel histogram, the ROI
        # button, and the menu button to keep it clean.
        self.composite_view.ui.histogram.hide()
        self.composite_view.ui.roiBtn.hide()
        self.composite_view.ui.menuBtn.hide()

        layout = QtWidgets.QVBoxLayout()

        # Top row: per-component W seed (left) and the false-color composite of
        # all W seeds (right), side by side.
        views_row = QtWidgets.QHBoxLayout()

        left_col = QtWidgets.QVBoxLayout()
        left_col.addWidget(QtWidgets.QLabel("<b>Per-component W seed</b>"))
        self.current_component_label = QtWidgets.QLabel("")
        left_col.addWidget(self.current_component_label)
        left_col.addWidget(self.seed_W_view)
        left_container = QtWidgets.QWidget()
        left_container.setLayout(left_col)

        right_col = QtWidgets.QVBoxLayout()
        right_col.addWidget(QtWidgets.QLabel("<b>Composite (all W seeds)</b>"))
        right_col.addWidget(self.composite_view)
        right_container = QtWidgets.QWidget()
        right_container.setLayout(right_col)

        views_row.addWidget(left_container)
        views_row.addWidget(right_container)
        layout.addLayout(views_row)

        # Can these spectra actually be unmixed? Sits directly above the H
        # curves, which is what the user is looking at when they ask.
        diag_row = QtWidgets.QHBoxLayout()
        diag_row.setContentsMargins(0, 0, 0, 0)
        self.diagnostics_badge = QtWidgets.QLabel("")
        self.diagnostics_badge.setWordWrap(True)
        self.diagnostics_badge.setToolTip(
            "Smallest eta among the displayed spectra: the fraction of the hardest\n"
            "component's fingerprint that no combination of the others can imitate.\n"
            "Small values mean noise and spectral errors are strongly amplified."
        )
        diag_row.addWidget(self.diagnostics_badge, stretch=1)
        if self.diagnostics_callback is not None:
            diag_button = QtWidgets.QPushButton("Diagnostics…")
            diag_button.setFixedWidth(120)
            diag_button.setToolTip("Open the unmixing diagnostics on the separability tab")
            diag_button.clicked.connect(lambda: self.diagnostics_callback())
            diag_row.addWidget(diag_button)
        layout.addLayout(diag_row)
        self._update_diagnostics_badge()

        layout.addWidget(self.seed_H_plot)
        self.setLayout(layout)
        self.seed_W_view.ui.roiPlot.setMinimumSize(QtCore.QSize(0, 60))
        axis = self.seed_W_view.ui.roiPlot.getAxis('bottom')
        axis.setLabel("W component")
        axis.setTicks([[(i, str(i)) for i in range(int(self.seed_W_3d.shape[2]))]])
        self.update_color_channel(0)

        # Scrolling through W components highlights the matching H curve and
        # updates the "current component" label.
        self.seed_W_view.timeLine.sigPositionChanged.connect(self._on_component_scrolled)

        # Build the false-color composite from all W seeds, then sync highlight + label.
        self.build_composite()
        self._on_component_scrolled()

        # add a new row with an HBox layout
        hbox = QtWidgets.QHBoxLayout()
        # add a label and a checkbox_colormap to the HBox
        label = QtWidgets.QLabel('Change color map with W component')
        checkbox_colormap = QtWidgets.QCheckBox()
        checkbox_colormap.setChecked(self.change_colormap_on_change)

        # connect the checkbox_colormap to the change_colormap_on_change attribute
        checkbox_colormap.stateChanged.connect(lambda state: setattr(self, 'change_colormap_on_change', state))
        checkbox_colormap.stateChanged.connect(self.callback_color_change)
        self.callback_color_change(self.change_colormap_on_change)

        # add the label and the checkbox to the HBox
        hbox.addWidget(label)
        hbox.addWidget(checkbox_colormap)

        # add checkbox for seed plotting
        seed_plot_checkbox = QtWidgets.QCheckBox('Plot all seed pixels')
        seed_plot_checkbox.stateChanged.connect(self.callback_seed_pixels)
        hbox.addWidget(seed_plot_checkbox)

        # add chechbox to toggle between plotting all seeds or only the selected channel
        seed_plot_checkbox = QtWidgets.QCheckBox('Plot seed pixels for current component')
        seed_plot_checkbox.stateChanged.connect(lambda state: self.callback_seed_pixels(state, self.seed_W_view.currentIndex))
        seed_plot_checkbox.setChecked(True)
        self.callback_seed_pixels(True, self.seed_W_view.currentIndex)
        hbox.addWidget(seed_plot_checkbox)

        # add buttons to save H & W seeds via a file dialog to a tif and csv file
        save_seeds_button = QtWidgets.QPushButton('Save seeds')
        save_seeds_button.clicked.connect(lambda x: self.save_seeds())
        hbox.addWidget(save_seeds_button)

        # add the HBox to the layout
        layout.addLayout(hbox)
        self.show()

    def _on_timeline_position_changed(self, *args):
        """Called when the timeLine position changes (for current-component plotting)."""
        self.plot_seed_pixels(self.seed_W_view.currentIndex)


    def set_data(
            self,
            seed_W_3d: np.ndarray,
            seed_H: np.ndarray,
            wavenumbers: np.ndarray,
            seed_pixels: dict | None,
    ):
        """Update all data in one go when reusing the window."""
        self.seed_W_3d = seed_W_3d
        self.wavenumbers = wavenumbers
        self.seed_pixels = seed_pixels

        # update W image and x-axis ticks (also rebuilds the composite)
        self.update_seed_W(seed_W_3d)

        # update H spectra (also re-applies the active-component highlight)
        self.update_seed_H(seed_H)

        # re-draw seed markers according to current checkbox state
        self._replot_seeds()

        # keep the current-component label in sync
        self._update_current_component_label(self._current_index())

    def save_seeds(self):
        time = datetime.now().strftime("%Y_%m_%d_%H-%M-%S")
        file_path = QtWidgets.QFileDialog.getSaveFileName(self, f'Save W & H seeds to path', f'{time}_W_seeds.tif', 'TIFF (*.tif)')[0]
        if not file_path:
            return
        if not file_path.endswith('.tif'):
            file_path += '.tif'
        w_stack = np.moveaxis(np.asarray(self.seed_W_3d), -1, 0)
        # uint16 only when that is lossless; float maps (unity-scaled seeds, a
        # random [0, 1) or SVD start) would otherwise truncate to zeros.
        fits_uint16 = (
            w_stack.size == 0
            or (np.all(np.isfinite(w_stack)) and float(np.min(w_stack)) >= 0.0
                and float(np.max(w_stack)) <= 65535.0 and np.array_equal(w_stack, np.round(w_stack)))
        )
        tifffile.imwrite(file_path, w_stack.astype(np.uint16 if fits_uint16 else np.float32))
        csv_path = file_path.replace('.tif', '.csv')
        csv_path.replace('W_seeds', 'H_seeds')
        H = np.vstack((self.wavenumbers, self.seed_H)).T
        header = spectral_csv_header(self.spectral_units) + ', ' + ', '.join([str(self.get_label(i)) for i in range(self.seed_H.shape[0])])
        # UTF-8: component names may hold characters the locale code page can't encode
        # (no BOM, so np.loadtxt still sees the '#' header line as a comment)
        np.savetxt(csv_path, H, delimiter=',', header=header, encoding="utf-8")
        logger.info(f'Saved seeds to {file_path} and {csv_path}')


    def callback_color_change(self, state):
        self.change_colormap_on_change = state
        if state:
            self.colormap_signal = self.seed_W_view.timeLine.sigPositionChanged.connect(
                                lambda line: self.update_color_channel(self.seed_W_view.currentIndex))
        else:
            if self.colormap_signal is not None:
                self.disconnect(self.colormap_signal)
                self.colormap_signal = None

    def update_color_channel(self, cmp: int):
        pen_color = self.get_color(cmp)
        cmap = pg.ColorMap(pos=np.linspace(0.0, 1.0, 2), color=np.array([[0, 0, 0, 255], pen_color]))
        self.seed_W_view.setColorMap(cmap)

    def callback_seed_pixels(self, state, cmp: int = None):
        """Handle both checkboxes:
           - state from 'all seed pixels' → cmp is None
           - state from 'current component' → cmp is an int
        """
        checked = bool(state)

        if checked:
            if cmp is not None:
                # 'current component' checkbox turned ON
                self.plot_seed_pixels(cmp)
                if not self.seed_plot_signal:
                    self.seed_W_view.timeLine.sigPositionChanged.connect(
                        self._on_timeline_position_changed
                    )
                    self.seed_plot_signal = True
            else:
                # 'all seed pixels' checkbox turned ON
                self.plot_all_seed_pixels()
        else:
            # checkbox turned OFF: clear current scatters
            for scatter in list(self.scatters):
                self.seed_W_view.removeItem(scatter)
            self.scatters.clear()

            # if this was the 'current component' checkbox, disconnect timeline
            if cmp is not None and self.seed_plot_signal:
                try:
                    self.seed_W_view.timeLine.sigPositionChanged.disconnect(
                        self._on_timeline_position_changed
                    )
                except TypeError:
                    # was already disconnected; ignore
                    pass
                self.seed_plot_signal = False

    def plot_all_seed_pixels(self, delete_previous=True):
        if self.seed_pixels is None:
            return

        if delete_previous:
            self.clear_scatters()

        for component, pixels in self.seed_pixels.items():
            self.add_scatter(pixels, component)

    def plot_seed_pixels(self, component: int, delete_previous=True):
        if delete_previous:
            self.clear_scatters()
        if self.seed_pixels is None or component not in self.seed_pixels:
            return
        pixels = self.seed_pixels[component]
        self.add_scatter(pixels, component)

    def add_scatter(self, pixels, component):
        vis_pixel_pos = np.array(pixels) + 0.5
        positions = np.array([[vis_pixel_pos[1][i], vis_pixel_pos[0][i]] for i in range(len(pixels[0]))])
        scatter = pg.ScatterPlotItem(
            pos=positions,
            size=8,
            brush=pg.mkBrush(self.get_color(component)[:3]),
            symbol='+',
            pen=pg.mkPen(self.get_color(component)[:3], width=1)
        )
        self.seed_W_view.addItem(scatter)
        self.scatters.append(scatter)
        return scatter

    def clear_scatters(self):
        for scatter in self.scatters:
            self.seed_W_view.removeItem(scatter)
        self.scatters.clear()

    def update_seed_W(self, seed_W: np.ndarray):
        self.seed_W_3d = seed_W
        self.seed_W_view.setImage(seed_W)

        # Update bottom axis ticks if the number of components changed
        axis = self.seed_W_view.ui.roiPlot.getAxis('bottom')
        axis.setTicks([[(i, str(i)) for i in range(int(self.seed_W_3d.shape[2]))]])

        # Rebuild the false-color composite for the new W seeds.
        self.build_composite()

    def _plot_h_curves(self):
        """(Re)draw the H spectra, one curve per component, and cache the curve
        items so they can be recolored and highlighted without a full rebuild."""
        self.seed_H_plot.clear()
        self.h_curves = []
        for i in range(self.seed_H.shape[0]):
            try:
                pen = pg.mkPen(self.get_color(i))
            except TypeError:
                logger.error('Error getting color for seed H plot; using white instead.')
                pen = pg.mkPen(self.default_colors[i % len(self.default_colors)])
            curve = self.seed_H_plot.plot(
                self.wavenumbers, self.seed_H[i, :], pen=pen, name=str(self.get_label(i))
            )
            self.h_curves.append(curve)

    def update_seed_H(self, seed_H):
        self.seed_H = seed_H
        self._plot_h_curves()
        self._highlight_h_curve(self._current_index())
        self._update_diagnostics_badge()

    def _update_diagnostics_badge(self):
        """Judge whether the displayed spectra can actually be unmixed.

        Cheap enough to redo on every H update: the spectral matrix is only
        (components x channels).
        """
        if self.diagnostics_badge is None:
            return
        sep = None
        H = np.asarray(self.seed_H) if self.seed_H is not None else None
        if H is not None and H.ndim == 2 and H.shape[0]:
            labels = [self.get_label(i) for i in range(H.shape[0])]
            sep = separability(H, labels=labels)
        apply_badge(self.diagnostics_badge, separability_badge(sep))

    def _current_index(self) -> int:
        try:
            return int(self.seed_W_view.currentIndex)
        except Exception:
            return 0

    def _on_component_scrolled(self, *args):
        """Scrolling the W component slider highlights the matching H curve and
        updates the current-component label."""
        idx = self._current_index()
        self._highlight_h_curve(idx)
        self._update_current_component_label(idx)

    def _highlight_h_curve(self, active_idx: int):
        """Bold the active component's H curve and dim the others."""
        for i, curve in enumerate(self.h_curves):
            try:
                r, g, b = self.get_color(i)[:3]
            except Exception:
                r, g, b = 255, 255, 255
            if i == active_idx:
                curve.setPen(pg.mkPen((r, g, b, 255), width=2.5))
                curve.setZValue(10)
            else:
                curve.setPen(pg.mkPen((r, g, b, 70), width=1))
                curve.setZValue(0)

    def _update_current_component_label(self, idx: int):
        if self.current_component_label is None:
            return
        try:
            r, g, b = self.get_color(idx)[:3]
        except Exception:
            r, g, b = 255, 255, 255
        self.current_component_label.setText(
            f"Current: <b><span style='color: rgb({r},{g},{b})'>{self.get_label(idx)}</span></b>"
        )

    def build_composite(self):
        """Build a false-color composite of all W seeds: each component's map,
        normalized to its own max, tinted by its color, and summed."""
        if self.seed_W_3d is None or np.ndim(self.seed_W_3d) != 3:
            return
        height, width, n_components = self.seed_W_3d.shape
        # float32 throughout (incl. the color vectors, so no broadcast
        # promotes back to float64): this is a display composite, and the
        # buffers scale with the full image size.
        rgb = np.zeros((height, width, 3), dtype=np.float32)
        for i in range(n_components):
            wmap = np.nan_to_num(
                np.asarray(self.seed_W_3d[..., i], dtype=np.float32),
                nan=0.0, posinf=0.0, neginf=0.0,
            )
            wmap = np.maximum(wmap, 0.0)
            peak = float(wmap.max())
            if peak > 0.0:
                wmap = wmap / peak
            try:
                color = np.asarray(self.get_color(i)[:3], dtype=np.float32) / 255.0
            except Exception:
                color = np.asarray(self.default_colors[i % len(self.default_colors)][:3], dtype=np.float32) / 255.0
            rgb += wmap[..., None] * color
        rgb = np.clip(rgb, 0.0, 1.0)
        rgb_u16 = (rgb * 65535.0).astype(np.uint16)
        self.composite_view.setImage(rgb_u16, autoLevels=False, levels=(0, 65535))

    def refresh_colors(self):
        """Re-apply the current component colors to every view. Called when the
        ROI-manager colors change while this window is open."""
        self._plot_h_curves()
        self.update_color_channel(self._current_index())
        self.build_composite()
        self._replot_seeds()
        self._highlight_h_curve(self._current_index())
        self._update_current_component_label(self._current_index())

    def set_spectral_units(self, units: str):
        self.spectral_units = normalize_spectral_unit(units)
        self.seed_H_plot.setLabel('bottom', spectral_axis_label(self.spectral_units))

    def _replot_seeds(self):
        """Re-draw the seed markers based on current checkboxes and data."""
        self.clear_scatters()
        if self.seed_pixels is None:
            return

        # If you want to respect your two checkboxes, store them as attributes
        # in init_ui, e.g. self.chk_all, self.chk_current.
        try:
            if getattr(self, "chk_all", None) is not None and self.chk_all.isChecked():
                self.plot_all_seed_pixels(delete_previous=False)
            elif getattr(self, "chk_current", None) is not None and self.chk_current.isChecked():
                self.plot_seed_pixels(self.seed_W_view.currentIndex, delete_previous=False)
            else:
                # Default: show current component
                self.plot_seed_pixels(self.seed_W_view.currentIndex, delete_previous=False)
        except Exception:
            # Fallback if checkboxes don't exist (first version)
            self.plot_seed_pixels(self.seed_W_view.currentIndex, delete_previous=False)

    def closeEvent(self, event: QtGui.QCloseEvent):
        # make sure internal graphics view & scene are cleaned up deterministically
        # self.seed_W_view.close()
        super().closeEvent(event)

if __name__ == '__main__':
    from tifffile import imread, tifffile

    image_file = imread(
        '/Users/mkunisch/Nextcloud/Manuel_BA/HS_CARS_Lung_cells_day_2_Vukosaljevic_et_al/2017_03_23_Lungcells_Day2_60mWBoth_2xZoom_16ms_Pos2_HS_CARS_ch-1_C.tif')
    show_raw_img = False



    analyzer = MultivariateAnalyzer(image_file, 4)
    analyzer.standardize_and_reshape_data()

    z, y, x = image_file.shape
    image_file_2d = image_file.reshape(-1, image_file.shape[0])
    image_file_reshaped = image_file.reshape(-1, y, x)
    print(f'{np.all(image_file == image_file_reshaped) = }')

    # analyzer.PCA()
    # analyzer.plot_PCA_mpl()

    # analyzer.seedFreeNNMF()
    # analyzer.plot_nnmf_mpl()

    analyzer.set_H_seed(0, np.zeros(50))
