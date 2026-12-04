import json
import logging
import traceback
from pathlib import Path
from typing import List, Optional, Callable
import re

import numpy as np
from PyQt5 import QtCore, QtWidgets

from hs_mosaic.widgets.cross_correlation_stitcher import CrossCorrelationStitcher  # adjust import!

logger = logging.getLogger("StitchManager")


def _parse_int_list(text: str) -> Optional[List[int]]:
    """
    Accepts: "40, 41,42" or "40 41 42" or "" -> None
    """
    s = (text or "").strip()
    if not s:
        return None
    parts = [p for p in s.replace(",", " ").split() if p.strip()]
    out: List[int] = []
    for p in parts:
        out.append(int(p))
    return out


class _StitchWorker(QtCore.QObject):
    """
    Small helper worker to run stitching in a separate thread. Expects a callable that returns the stitched np.ndarray.
    """
    finished = QtCore.pyqtSignal(object)  # np.ndarray
    failed = QtCore.pyqtSignal(str)

    def __init__(self, run_fn: Callable[[], np.ndarray]):
        super().__init__()
        self._run_fn = run_fn

    @QtCore.pyqtSlot()
    def run(self):
        try:
            stitched = self._run_fn()
            self.finished.emit(stitched)
        except Exception:
            self.failed.emit(traceback.format_exc())


class StitchManager(QtCore.QObject):
    """
    Drop-in replacement for your old StitchManager:
    - has .stitch_data_widget
    - has .init_ui()
    - emits stitchedImageChanged(np.ndarray) (as object to be robust)
    """
    stitchedImageChanged = QtCore.pyqtSignal(object)  # np.ndarray

    def __init__(self):
        super().__init__()
        self.stitch_data_widget: Optional[QtWidgets.QWidget] = None
        self.stitcher: CrossCorrelationStitcher = CrossCorrelationStitcher()

        self._folder: Optional[Path] = None
        self._thread: Optional[QtCore.QThread] = None
        self._worker: Optional[_StitchWorker] = None
        # tile processing
        self._tile_preprocess_factory: Optional[Callable[[], Optional[Callable[[np.ndarray], np.ndarray]]]] = None
        self._tile_preprocess_fn_for_run: Optional[Callable[[np.ndarray], np.ndarray]] = None

    # ---------------- UI ----------------
    def init_ui(self):
        w = QtWidgets.QWidget()
        self.stitch_data_widget = w

        root = QtWidgets.QVBoxLayout(w)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        # --- top: drop/select ---
        top = QtWidgets.QHBoxLayout()
        root.addLayout(top)

        self.drop_label = QtWidgets.QLabel("📂 Drop a tile (or a folder) here, or choose a folder…")
        self.drop_label.setMinimumHeight(42)
        self.drop_label.setWordWrap(True)
        self.drop_label.setAcceptDrops(True)
        self.drop_label.dragEnterEvent = self._drag_enter
        self.drop_label.dropEvent = self._drop
        self.drop_label.setObjectName("DragDropLabel")  # styled by the app theme
        top.addWidget(self.drop_label, 1)

        self.choose_folder_btn = QtWidgets.QPushButton("Choose folder…")
        self.choose_folder_btn.clicked.connect(self._choose_folder)
        top.addWidget(self.choose_folder_btn)

        self.refresh_btn = QtWidgets.QPushButton("Refresh")
        self.refresh_btn.clicked.connect(self._refresh_table)
        top.addWidget(self.refresh_btn)

        # --- settings ---
        settings_grid = QtWidgets.QGridLayout()
        root.addLayout(settings_grid)

        # left: stitching params
        params_box = QtWidgets.QGroupBox("Stitch parameters")
        params = QtWidgets.QFormLayout(params_box)
        params.setLabelAlignment(QtCore.Qt.AlignRight)

        self.pattern_edit = QtWidgets.QLineEdit("*.tif")
        self.pattern_edit.setToolTip("Glob pattern, e.g. *.tif or *THG*.tif")
        params.addRow("Pattern", self.pattern_edit)

        self.binning_spin = QtWidgets.QSpinBox()
        self.binning_spin.setRange(1, 16)
        self.binning_spin.setValue(int(self.stitcher.binning))
        self.binning_spin.valueChanged.connect(self._update_overlap_labels)
        params.addRow("Binning", self.binning_spin)

        self.overlap_row_raw = QtWidgets.QSpinBox()
        self.overlap_row_raw.setRange(0, 5000)
        self.overlap_row_raw.setValue(self.stitcher.overlap_row)  # raw pixels default; adjust to your typical
        self.overlap_row_raw.valueChanged.connect(self._update_overlap_labels)

        self.overlap_col_raw = QtWidgets.QSpinBox()
        self.overlap_col_raw.setRange(0, 5000)
        self.overlap_col_raw.setValue(self.stitcher.overlap_col)
        self.overlap_col_raw.valueChanged.connect(self._update_overlap_labels)

        self.overlap_row_binned_lbl = QtWidgets.QLabel("")
        self.overlap_col_binned_lbl = QtWidgets.QLabel("")
        self._update_overlap_labels()

        row_wrap = QtWidgets.QHBoxLayout()
        row_wrap.addWidget(self.overlap_row_raw)
        row_wrap.addWidget(self.overlap_row_binned_lbl)
        params.addRow("Overlap row (raw px)", row_wrap)

        col_wrap = QtWidgets.QHBoxLayout()
        col_wrap.addWidget(self.overlap_col_raw)
        col_wrap.addWidget(self.overlap_col_binned_lbl)
        params.addRow("Overlap col (raw px)", col_wrap)

        self.use_corr_check = QtWidgets.QCheckBox("Use correlation (estimate shifts)")
        self.use_corr_check.setChecked(True)
        self.use_corr_check.toggled.connect(self._on_use_corr_toggled)
        params.addRow("", self.use_corr_check)

        self.sigma_spin = QtWidgets.QDoubleSpinBox()
        self.sigma_spin.setRange(0.05, 50.0)
        self.sigma_spin.setDecimals(2)
        self.sigma_spin.setSingleStep(0.1)
        self.sigma_spin.setValue(float(self.stitcher.sigma_interval))
        params.addRow("Sigma interval", self.sigma_spin)

        self.mode_combo = QtWidgets.QComboBox()
        self.mode_combo.addItems(["normal", "mean", "sigma", "sigma mean"])
        self.mode_combo.setCurrentText(str(self.stitcher.mode))
        params.addRow("Mode", self.mode_combo)

        # --- blending controls ---
        # Cosine ramp is smoother than the legacy linear ramp at the overlap
        # midpoint; intensity matching scales each incoming tile so vignetting
        # / exposure drift no longer leaves a soft brightness step at seams.
        self.blending_profile_combo = QtWidgets.QComboBox()
        self.blending_profile_combo.addItems(["Cosine (recommended)", "Linear"])
        current_profile = str(getattr(self.stitcher, "blending_profile", "cosine")).lower()
        self.blending_profile_combo.setCurrentIndex(1 if current_profile == "linear" else 0)
        self.blending_profile_combo.setToolTip(
            "Weight profile applied across the overlap region.\n"
            "Cosine (raised-cosine / Hann) is smoother at the midpoint than the linear ramp."
        )
        params.addRow("Blending profile", self.blending_profile_combo)

        self.match_intensity_check = QtWidgets.QCheckBox("Match tile intensities")
        self.match_intensity_check.setChecked(
            bool(getattr(self.stitcher, "match_tile_intensities", False))
        )
        self.match_intensity_check.setToolTip(
            "Scale each incoming tile so its mean intensity in the overlap region\n"
            "matches the existing stitched image before blending. Removes soft\n"
            "brightness steps from vignetting or exposure drift.\n\n"
            "Disable for quantitative work where absolute tile intensities must be\n"
            "preserved exactly."
        )
        params.addRow("", self.match_intensity_check)

        self.scan_combo = QtWidgets.QComboBox()
        self.scan_combo.addItems(["left", "right"])
        self.scan_combo.setCurrentText(str(self.stitcher.scan_x_direction))
        self.scan_combo.currentTextChanged.connect(self._on_scan_dir_changed)
        params.addRow("Scan X direction", self.scan_combo)

        # --- scan direction hint + live table update ---
        self.scan_hint_lbl = QtWidgets.QLabel()
        self.scan_hint_lbl.setStyleSheet("color: #aaa;")  # subtle
        params.addRow("", self.scan_hint_lbl)

        self.scan_row_combo = QtWidgets.QComboBox()
        self.scan_row_combo.addItems(["down", "up"])
        self.scan_row_combo.setCurrentText(str(self.stitcher.scan_y_direction))
        self.scan_row_combo.currentTextChanged.connect(self._on_scan_dir_changed)
        params.addRow("Scan Y direction", self.scan_row_combo)

        self.scan_y_hint_lbl = QtWidgets.QLabel("Layout: Y increases ↓ (higher y at bottom)")
        self.scan_y_hint_lbl.setStyleSheet("color: #aaa;")
        params.addRow("", self.scan_y_hint_lbl)

        # initial hint update
        self._on_scan_dir_changed(self.scan_row_combo.currentText())
        self._on_scan_dir_changed(self.scan_combo.currentText())


        self.input_order_combo = QtWidgets.QComboBox()
        self.input_order_combo.addItems(["zyx", "yxc", "cyx"])
        self.input_order_combo.setCurrentText(str(self.stitcher.input_channel_order))
        params.addRow("Input image order", self.input_order_combo)

        self.channel_list_edit = QtWidgets.QLineEdit()
        self.channel_list_edit.setPlaceholderText("e.g. 40, 41, 42  (empty = all)")
        params.addRow("Channels to correlate", self.channel_list_edit)

        self.display_channel_spin = QtWidgets.QSpinBox()
        self.display_channel_spin.setRange(0, 9999)
        self.display_channel_spin.setValue(int(self.stitcher.display_channel))
        # params.addRow("Display channel", self.display_channel_spin)

        self.plot_check = QtWidgets.QCheckBox("Debug plot")
        self.plot_check.setChecked(bool(self.stitcher.plot))
        # params.addRow("", self.plot_check)

        self.vmax_spin = QtWidgets.QDoubleSpinBox()
        self.vmax_spin.setRange(0, 1e9)
        self.vmax_spin.setValue(float(self.stitcher.vmax))
        # params.addRow("vmax (plot)", self.vmax_spin)

        settings_grid.addWidget(params_box, 0 , 0, 3, 1)

        # right: filename parsing
        parse_box = QtWidgets.QGroupBox("Filename parsing (x/y from filename)")
        parse = QtWidgets.QFormLayout(parse_box)
        parse.setLabelAlignment(QtCore.Qt.AlignRight)

        self.regex_edit = QtWidgets.QLineEdit(self.stitcher.filename_regex)
        self.regex_edit.setToolTip('Regex must contain named groups (?P<x>...) and (?P<y>...)')
        parse.addRow("Regex", self.regex_edit)

        self.ignorecase_check = QtWidgets.QCheckBox("IGNORECASE")
        self.ignorecase_check.setChecked(bool(self.stitcher.filename_regex_flags & re.IGNORECASE))
        parse.addRow("", self.ignorecase_check)

        btns = QtWidgets.QHBoxLayout()
        self.regex_helper_btn = QtWidgets.QPushButton("Regex helper…")
        self.regex_helper_btn.clicked.connect(self._open_regex_helper)
        # highlight button
        self.regex_helper_btn.setStyleSheet("font-weight: bold;")
        btns.addWidget(self.regex_helper_btn)


        self.apply_regex_btn = QtWidgets.QPushButton("Apply regex")
        self.apply_regex_btn.clicked.connect(self._apply_regex_from_ui)
        btns.addWidget(self.apply_regex_btn)

        self.save_preset_btn = QtWidgets.QPushButton("Save preset…")
        self.save_preset_btn.clicked.connect(self._save_preset)
        btns.addWidget(self.save_preset_btn)

        self.load_preset_btn = QtWidgets.QPushButton("Load preset…")
        self.load_preset_btn.clicked.connect(self._load_preset)
        btns.addWidget(self.load_preset_btn)

        parse.addRow(btns)
        settings_grid.addWidget(parse_box, 0 , 1, 1, 1)

        # --- table preview ---
        self.table = QtWidgets.QTableWidget()
        self.table.setMinimumHeight(220)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        settings_grid.addWidget(self.table, 1 , 1, 2, 1)

        # --- bottom: run/status ---
        bottom = QtWidgets.QHBoxLayout()
        root.addLayout(bottom)

        self.status_lbl = QtWidgets.QLabel("Ready.")
        bottom.addWidget(self.status_lbl, 1)

        self.progress = QtWidgets.QProgressBar()
        self.progress.setRange(0, 0)  # indeterminate
        self.progress.setVisible(False)
        self.progress.setMaximumWidth(200)
        bottom.addWidget(self.progress)

        self.stitch_btn = QtWidgets.QPushButton("Stitch now")
        self.stitch_btn.clicked.connect(self.stitch)
        # highlight button
        self.stitch_btn.setStyleSheet("font-weight: bold;")
        bottom.addWidget(self.stitch_btn)

        self.save_stitched_btn = QtWidgets.QPushButton("Save stitched image…")
        self.save_stitched_btn.clicked.connect(self._save_stitched_image)
        bottom.addWidget(self.save_stitched_btn)

    # ---------------- drag/drop ----------------
    @staticmethod
    def _is_json_url(url) -> bool:
        return url.toLocalFile().lower().endswith(".json")

    def _drag_enter(self, event):
        urls = event.mimeData().urls() if event.mimeData().hasUrls() else []
        if urls and not self._is_json_url(urls[0]):
            event.acceptProposedAction()
        else:
            # A preset is not a tile: leave it to the main window, which
            # loads stitch presets into this tab (load_state_from_path).
            event.ignore()

    def _drop(self, event):
        urls = event.mimeData().urls()
        if not urls or self._is_json_url(urls[0]):
            event.ignore()
            return

        p = Path(urls[0].toLocalFile())
        if p.is_dir():
            self.set_folder(p)
        elif p.is_file():
            self.set_folder(p.parent)
        else:
            self.status_lbl.setText("Drop failed: invalid path.")

    def _choose_folder(self):
        folder = QtWidgets.QFileDialog.getExistingDirectory(None, "Select folder with tiles")
        if folder:
            self.set_folder(Path(folder))

    def set_folder(self, folder: Path):
        self._folder = Path(folder)
        self.drop_label.setText(f"📁 Folder: {self._folder}")
        self._refresh_table()

    # ---------------- table ----------------
    def _apply_regex_from_ui(self):
        try:
            flags = 0
            if self.ignorecase_check.isChecked():
                flags |= re.IGNORECASE
            self.stitcher.set_filename_regex(self.regex_edit.text(), flags=flags)
            self.status_lbl.setText("Regex applied.")
            self._refresh_table()
        except Exception as e:
            self.status_lbl.setText(f"Regex error: {e}")

    def _open_regex_helper(self):
        dlg = RegexHelperDialog(
            parent=self.stitch_data_widget,
            initial_regex=self.regex_edit.text(),
            ignorecase=self.ignorecase_check.isChecked(),
        )
        if dlg.exec_() == QtWidgets.QDialog.Accepted:
            self.regex_edit.setText(dlg.regex_pattern)
            self.ignorecase_check.setChecked(bool(dlg.ignorecase))
            self._apply_regex_from_ui()

    def _refresh_table(self):
        self.table.clear()
        self.table.setRowCount(0)
        self.table.setColumnCount(0)

        if self._folder is None:
            self.status_lbl.setText("Choose/drop a folder first.")
            return

        pattern = self.pattern_edit.text().strip() or "*.tif"
        files = sorted(self._folder.glob(pattern))
        if not files and pattern.lower().endswith(".tif"):
            files = sorted(self._folder.glob(pattern + "f"))  # crude help for .tiff if user typed *.tif

        parsed = []
        skipped = 0
        xs = set()
        ys = set()
        file_map = {}  # (x,y)->name

        for f in files:
            x, y = self.stitcher.parse_xy_from_name(f)
            if x is None or y is None:
                skipped += 1
                continue
            xs.add(x)
            ys.add(y)
            file_map[(x, y)] = f.name
            parsed.append((x, y))

        if not xs or not ys:
            self.status_lbl.setText(f"Found {len(files)} files, parsed 0 tiles. (skipped={skipped})")
            return


        scan_x = self.scan_combo.currentText() if hasattr(self, "scan_combo") else "left"
        if scan_x == "left":
            lookup_x = sorted(xs, reverse=True)  # mirror layout
        else:
            lookup_x = sorted(xs)  # normal layout

        scan_y = self.scan_row_combo.currentText() if hasattr(self, "scan_row_combo") else "down"
        if scan_y == "up":
            lookup_y = sorted(ys, reverse=True)
        else:
            lookup_y = sorted(ys)

        self.table.setColumnCount(len(lookup_x))
        self.table.setRowCount(len(lookup_y))
        self.table.setHorizontalHeaderLabels([str(x) for x in lookup_x])
        self.table.setVerticalHeaderLabels([str(y) for y in lookup_y])

        missing = 0
        for r, y in enumerate(lookup_y):
            for c, x in enumerate(lookup_x):
                name = file_map.get((x, y))
                if name is None:
                    missing += 1
                    item = QtWidgets.QTableWidgetItem("—")
                    item.setFlags(item.flags() & ~QtCore.Qt.ItemIsSelectable)
                    item.setForeground(QtCore.Qt.gray)
                else:
                    item = QtWidgets.QTableWidgetItem("✓")
                    item.setToolTip(name)
                item.setTextAlignment(QtCore.Qt.AlignCenter)
                self.table.setItem(r, c, item)

        self.status_lbl.setText(
            f"Found {len(files)} files, parsed {len(parsed)} tiles (skipped={skipped}, missing={missing})."
        )

    def _update_overlap_labels(self):
        N = max(1, int(self.binning_spin.value()))
        r_raw = int(self.overlap_row_raw.value())
        c_raw = int(self.overlap_col_raw.value())
        r_bin = r_raw // N
        c_bin = c_raw // N
        self.overlap_row_binned_lbl.setText(f"→ binned: {r_bin}px")
        self.overlap_col_binned_lbl.setText(f"→ binned: {c_bin}px")

    def _on_use_corr_toggled(self, checked: bool):
        # correlation-only controls
        for w in (
                self.sigma_spin,
                self.mode_combo,
                self.channel_list_edit,
                self.display_channel_spin,
                self.plot_check,
                self.vmax_spin,
        ):
            if w is not None:
                w.setEnabled(checked)

    def _on_scan_dir_changed(self, direction: str):
        # "right": higher x goes to the right (normal)
        # "left" : higher x goes to the left (mirrored display)
        if direction == "right":
            self.scan_hint_lbl.setText("Layout: X increases → (higher x on the right)")
        elif direction == "left":
            self.scan_hint_lbl.setText("Layout: X increases ← (higher x on the left)")
        elif direction == "up":
            self.scan_y_hint_lbl.setText("Layout: Y increases ↑ (higher y at the top)")
        else:  # down
            self.scan_y_hint_lbl.setText("Layout: Y increases ↓ (higher y at the bottom)")
        # update visualization immediately
        try:
            self._refresh_table()
        except Exception:
            pass

    # ---------------- presets ----------------
    def _collect_settings(self) -> dict:
        return {
            "pattern": self.pattern_edit.text().strip(),
            "binning": int(self.binning_spin.value()),
            "overlap_row_raw": int(self.overlap_row_raw.value()),
            "overlap_col_raw": int(self.overlap_col_raw.value()),
            "sigma_interval": float(self.sigma_spin.value()),
            "mode": self.mode_combo.currentText(),
            "scan_x_direction": self.scan_combo.currentText(),
            "scan_y_direction": self.scan_row_combo.currentText(),
            "input_channel_order": self.input_order_combo.currentText(),
            "channel_list": self.channel_list_edit.text().strip(),
            "display_channel": int(self.display_channel_spin.value()),
            "plot": bool(self.plot_check.isChecked()),
            "vmax": float(self.vmax_spin.value()),
            "filename_regex": self.regex_edit.text(),
            "ignorecase": bool(self.ignorecase_check.isChecked()),
            "blending_profile": (
                "linear" if self.blending_profile_combo.currentIndex() == 1 else "cosine"
            ),
            "match_tile_intensities": bool(self.match_intensity_check.isChecked()),
        }

    def export_state(self) -> dict:
        return self._collect_settings()

    def _apply_settings(self, d: dict):
        self.pattern_edit.setText(d.get("pattern", "*.tif"))
        self.binning_spin.setValue(int(d.get("binning", 1)))
        self.overlap_row_raw.setValue(int(d.get("overlap_row_raw", 180)))
        self.overlap_col_raw.setValue(int(d.get("overlap_col_raw", 180)))
        self.sigma_spin.setValue(float(d.get("sigma_interval", 2.0)))
        self.mode_combo.setCurrentText(d.get("mode", "sigma mean"))
        self.scan_combo.setCurrentText(d.get("scan_x_direction", "left"))
        self.scan_row_combo.setCurrentText(d.get("scan_y_direction", "down"))
        self.input_order_combo.setCurrentText(d.get("input_channel_order", "zyx"))
        self.channel_list_edit.setText(d.get("channel_list", ""))
        self.display_channel_spin.setValue(int(d.get("display_channel", 0)))
        self.plot_check.setChecked(bool(d.get("plot", False)))
        self.vmax_spin.setValue(float(d.get("vmax", 2500.0)))
        self.regex_edit.setText(d.get("filename_regex", self.stitcher.filename_regex))
        self.ignorecase_check.setChecked(bool(d.get("ignorecase", True)))
        profile = str(d.get("blending_profile", "cosine")).lower()
        self.blending_profile_combo.setCurrentIndex(1 if profile == "linear" else 0)
        self.match_intensity_check.setChecked(bool(d.get("match_tile_intensities", False)))
        self._apply_regex_from_ui()
        self._update_overlap_labels()

    def import_state(self, state: dict) -> None:
        if not isinstance(state, dict):
            raise TypeError("StitchManager state must be a dict.")
        self._apply_settings(state)
        try:
            self._refresh_table()
        except Exception:
            pass

    def _save_preset(self):
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            None, "Save stitch preset", "", "JSON (*.json)"
        )
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(self.export_state(), f, indent=2)
            self.status_lbl.setText(f"Saved preset: {Path(path).name}")
        except Exception as e:
            self.status_lbl.setText(f"Save preset failed: {e}")

    def _load_preset(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            None, "Load stitch preset", "", "JSON (*.json)"
        )
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                d = json.load(f)
        except Exception as e:
            self.status_lbl.setText(f"Load preset failed: {e}")
            return
        self.apply_preset(d, path)

    def apply_preset(self, state: dict, path: str = "") -> bool:
        """Apply already-parsed stitch preset settings (also used for dropped files)."""
        try:
            self.import_state(state)
        except Exception as e:
            self.status_lbl.setText(f"Load preset failed: {e}")
            return False
        self.status_lbl.setText(f"Loaded preset: {Path(path).name}" if path else "Loaded preset.")
        return True

    def _save_stitched_image(self):
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            None, "Save stitched image", "", "TIFF (*.tif *.tiff)"
        )
        if not path:
            return
        try:
            stitched = self._last_stitched_image
            if stitched is None:
                self.status_lbl.setText("No stitched image to save.")
                return
            # Save using tifffile
            import tifffile
            tifffile.imwrite(path, stitched.astype(np.uint16))
            self.status_lbl.setText(f"Saved stitched image: {Path(path).name}")
        except Exception as e:
            self.status_lbl.setText(f"Save stitched image failed: {e}")

    # tile preprocessing factory
    def set_tile_preprocess_factory(
            self,
            factory: Optional[Callable[[], Optional[Callable[[np.ndarray], np.ndarray]]]]
    ) -> None:
        """
        Provide a function that returns a per-run tile preprocessing function.
        IMPORTANT: factory should return a thread-safe callable (e.g. rb_ctrl.snapshot().apply).
        """
        self._tile_preprocess_factory = factory

    # ---------------- stitching ----------------
    def stitch(self):
        if self._folder is None:
            self.status_lbl.setText("Choose/drop a folder first.")
            return

        # Apply GUI → stitcher
        N = max(1, int(self.binning_spin.value()))
        self.stitcher.binning = N

        # convert raw overlaps → binned overlaps (stitcher expects binned)
        self.stitcher.overlap_row = int(self.overlap_row_raw.value()) // N
        self.stitcher.overlap_col = int(self.overlap_col_raw.value()) // N

        self.stitcher.sigma_interval = float(self.sigma_spin.value())
        self.stitcher.mode = self.mode_combo.currentText()
        self.stitcher.scan_x_direction = self.scan_combo.currentText()
        self.stitcher.scan_y_direction = self.scan_row_combo.currentText()
        self.stitcher.input_channel_order = self.input_order_combo.currentText()
        self.stitcher.channel_list = _parse_int_list(self.channel_list_edit.text())
        self.stitcher.display_channel = int(self.display_channel_spin.value())
        self.stitcher.plot = bool(self.plot_check.isChecked())
        self.stitcher.vmax = float(self.vmax_spin.value())
        self.stitcher.blending_profile = (
            "linear" if self.blending_profile_combo.currentIndex() == 1 else "cosine"
        )
        self.stitcher.match_tile_intensities = bool(self.match_intensity_check.isChecked())

        print(f"Starting stitching with binning={self.stitcher.binning}, "
              f"overlap_row={self.stitcher.overlap_row}, overlap_col={self.stitcher.overlap_col},"
              f" sigma_interval={self.stitcher.sigma_interval}, mode={self.stitcher.mode}, "
              f"scan_x_direction={self.stitcher.scan_x_direction}, "
              f"scan_y_direction={self.stitcher.scan_y_direction}, "
              f"input_channel_order={self.stitcher.input_channel_order}, "
              f"channel_list={self.stitcher.channel_list}, "
              f"blending_profile={self.stitcher.blending_profile}, "
              f"match_tile_intensities={self.stitcher.match_tile_intensities}")

        # basic sanity
        if self.stitcher.overlap_row < 0 or self.stitcher.overlap_col < 0:
            self.status_lbl.setText("Overlap must be >= 0.")
            return

        pattern = self.pattern_edit.text().strip() or "*.tif"

        # Capture a stable, thread-safe tile preprocessor for THIS stitching run
        self._tile_preprocess_fn_for_run = None
        if self._tile_preprocess_factory is not None:
            self._tile_preprocess_fn_for_run = self._tile_preprocess_factory()

        # start worker thread
        self._set_busy(True, "Stitching…")
        self._thread = QtCore.QThread()
        self._thread.setPriority(QtCore.QThread.HighPriority)
        if self.use_corr_check.isChecked():
            run_fn = lambda: self.stitcher.stitch_folder(
                str(self._folder),
                pattern=pattern,
                tile_preprocess_fn=self._tile_preprocess_fn_for_run,
            )
            self._set_busy(True, "Stitching (correlation)…")
        else:
            run_fn = lambda: self._stitch_no_corr(
                str(self._folder),
                pattern,
                tile_preprocess_fn=self._tile_preprocess_fn_for_run,
            )
            self._set_busy(True, "Stitching (grid / linear blend)…")

        self._worker = _StitchWorker(run_fn)

        self._thread.started.connect(self._worker.run)
        self._worker.finished.connect(self._on_stitch_done)
        self._worker.failed.connect(self._on_stitch_failed)

        self._worker.finished.connect(self._thread.quit)
        self._worker.failed.connect(self._thread.quit)
        self._thread.finished.connect(self._thread.deleteLater)
        self._worker.finished.connect(self._worker.deleteLater)
        self._worker.failed.connect(self._worker.deleteLater)

        self._thread.start()

    def _on_stitch_done(self, stitched: np.ndarray):
        self._set_busy(False, f"Done. Stitched shape: {getattr(stitched, 'shape', None)}")
        self.stitchedImageChanged.emit(stitched)
        self._last_stitched_image = stitched

    def _on_stitch_failed(self, tb: str):
        logger.error("Stitch failed:\n%s", tb)
        self._set_busy(False, "Stitch failed (see log / traceback).")
        QtWidgets.QMessageBox.critical(None, "Stitching failed", tb)

    def _set_busy(self, busy: bool, status: str):
        self.status_lbl.setText(status)
        self.progress.setVisible(busy)
        self.stitch_btn.setEnabled(not busy)
        self.choose_folder_btn.setEnabled(not busy)
        self.refresh_btn.setEnabled(not busy)
        self.apply_regex_btn.setEnabled(not busy)

    def _stitch_grid_linear(
            self,
            data: dict,
            lookup_x: List[int],
            lookup_y: List[int],
            overlap_row: int,
            overlap_col: int,
    ) -> np.ndarray:
        # build each column (stitch along y)
        cols = []
        for x in lookup_x:
            if x not in data:
                raise KeyError(f"Missing x={x} in data")
            col = data[x][lookup_y[0]]["img"]
            for y in lookup_y[1:]:
                if y not in data[x]:
                    raise KeyError(f"Missing tile at (x={x}, y={y})")
                col = self._blend_vertical(col, data[x][y]["img"], overlap_row)
            cols.append(col)

        # stitch columns along x
        out = cols[0]
        for col in cols[1:]:
            out = self._blend_horizontal(out, col, overlap_col)

        return out

    def _stitch_no_corr(
            self, folder: str, pattern: str,
            tile_preprocess_fn: Optional[Callable[[np.ndarray], np.ndarray]] = None
    ) -> np.ndarray:
        folder = Path(folder)
        files = sorted(folder.glob(pattern or "*.tif"))
        if not files:
            raise FileNotFoundError(f"No files matching '{pattern}' in '{folder}'")

        # load + bin + reorder to (y,x,c)
        data, lookup_x, lookup_y = self.stitcher.build_dataset_from_files(
            files,
            tile_preprocess_fn
        )

        # IMPORTANT: respect scan dir meaning (your visualization flips columns accordingly)
        if self.scan_combo.currentText() == "left":
            lookup_x = sorted(lookup_x, reverse=True)
        else:
            lookup_x = sorted(lookup_x)

        if self.scan_row_combo.currentText() == "up":
            lookup_y = sorted(lookup_y, reverse=True)
        else:
            lookup_y = sorted(lookup_y)

        stitched_yxc = self._stitch_grid_linear(
            data=data,
            lookup_x=list(lookup_x),
            lookup_y=list(lookup_y),
            overlap_row=int(self.stitcher.overlap_row),
            overlap_col=int(self.stitcher.overlap_col),
        )

        # match CrossCorrelationStitcher output conventions:
        if getattr(self.stitcher, "_added_channel_dim", False):
            return stitched_yxc[:, :, 0]

        if self.stitcher.input_channel_order.lower() in ("zyx", "cyx"):
            return np.moveaxis(stitched_yxc, 2, 0)  # (y,x,c)->(c,y,x)

        return stitched_yxc

    @staticmethod
    def _blend_vertical(top: np.ndarray, bottom: np.ndarray, ov: int) -> np.ndarray:
        """
        Blend two tiles vertically with linear alpha blending in the overlap region.
        Parameters
        ----------
        top: np.ndarray - top tile
        bottom : np.ndarray - bottom tile
        ov  : int - overlap in rows

        Returns
        -------
        np.ndarray - blended and stitched tile
        """
        if ov <= 0:
            return np.concatenate([top, bottom], axis=0)
        if ov >= top.shape[0] or ov >= bottom.shape[0]:
            raise ValueError(f"overlap_row={ov} too large for tile height {top.shape[0]}")
        if top.shape[1:] != bottom.shape[1:]:
            raise ValueError(f"Tile shape mismatch: {top.shape} vs {bottom.shape}")

        a = np.linspace(1.0, 0.0, ov, dtype=np.float32)[:, None, None]  # top weight
        blend = top[-ov:].astype(np.float32, copy=False) * a + bottom[:ov].astype(np.float32, copy=False) * (1.0 - a)
        return np.concatenate([top[:-ov], blend, bottom[ov:]], axis=0)

    @staticmethod
    def _blend_horizontal(left: np.ndarray, right: np.ndarray, ov: int) -> np.ndarray:
        if ov <= 0:
            return np.concatenate([left, right], axis=1)
        if ov >= left.shape[1] or ov >= right.shape[1]:
            raise ValueError(f"overlap_col={ov} too large for tile width {left.shape[1]}")
        if left.shape[0] != right.shape[0] or left.shape[2] != right.shape[2]:
            raise ValueError(f"Tile shape mismatch: {left.shape} vs {right.shape}")

        a = np.linspace(1.0, 0.0, ov, dtype=np.float32)[None, :, None]  # left weight
        blend = left[:, -ov:].astype(np.float32, copy=False) * a + right[:, :ov].astype(np.float32, copy=False) * (
                    1.0 - a)
        return np.concatenate([left[:, :-ov], blend, right[:, ov:]], axis=1)

class RegexHelperDialog(QtWidgets.QDialog):
    def __init__(self, parent=None, initial_regex: str = "", ignorecase: bool = True):
        super().__init__(parent)
        self.setWindowTitle("Regex helper (x/y from filename)")
        self.setModal(True)
        self.resize(720, 260)

        self.regex_pattern = initial_regex or r".*[_-]x(?P<x>-?\d+)[_-]y(?P<y>-?\d+).*"
        self.ignorecase = bool(ignorecase)

        layout = QtWidgets.QVBoxLayout(self)

        # --- templates ---
        tpl_box = QtWidgets.QGroupBox("Quick templates")
        tpl_layout = QtWidgets.QFormLayout(tpl_box)

        self.template_combo = QtWidgets.QComboBox()
        self.templates = {
            "x<num>_y<num>  (tile_x3_y7.tif)": r".*[_-]x(?P<x>-?\d+)[_-]y(?P<y>-?\d+).*",
            "X<num> ... Y<num>  (scanX-1_Y-2.tif)": r".*X(?P<x>-?\d+).*Y(?P<y>-?\d+).*",
            "pos_<x>_<y>  (pos_3_7.tif)": r".*pos[_-](?P<x>-?\d+)[_-](?P<y>-?\d+).*",
            "pos_<y>_<x>  (pos_7_3.tif)": r".*pos[_-](?P<y>-?\d+)[_-](?P<x>-?\d+).*",
            "xyz-Table[y] - xyz-Table[x]": r".*xyz-Table\[(?P<y>\d+)\]\s*-\s*xyz-Table\[(?P<x>\d+)\].*",
        }
        self.template_combo.addItems(self.templates.keys())
        tpl_layout.addRow("Template", self.template_combo)

        # --- simple builder (covers your 'pos_x_y' style easily) ---
        builder_box = QtWidgets.QGroupBox("Simple builder")
        b = QtWidgets.QGridLayout(builder_box)

        self.prefix_edit = QtWidgets.QLineEdit("pos")
        self.sep_edit = QtWidgets.QLineEdit("_")
        self.order_combo = QtWidgets.QComboBox()
        self.order_combo.addItems(["x then y", "y then x"])
        self.include_markers_check = QtWidgets.QCheckBox("Include x/y letters (x12_y7)")
        self.include_markers_check.setChecked(False)

        b.addWidget(QtWidgets.QLabel("Prefix"), 0, 0)
        b.addWidget(self.prefix_edit, 0, 1)
        b.addWidget(QtWidgets.QLabel("Separator"), 0, 2)
        b.addWidget(self.sep_edit, 0, 3)
        b.addWidget(QtWidgets.QLabel("Order"), 1, 0)
        b.addWidget(self.order_combo, 1, 1)
        b.addWidget(self.include_markers_check, 1, 2, 1, 2)

        # --- preview + test ---
        preview_box = QtWidgets.QGroupBox("Preview / test")
        p = QtWidgets.QFormLayout(preview_box)

        self.ignorecase_check = QtWidgets.QCheckBox("IGNORECASE")
        self.ignorecase_check.setChecked(self.ignorecase)
        p.addRow("", self.ignorecase_check)

        self.regex_preview = QtWidgets.QLineEdit(self.regex_pattern)
        self.regex_preview.setReadOnly(False)  # user may still tweak
        p.addRow("Regex", self.regex_preview)

        self.sample_edit = QtWidgets.QLineEdit("tile_x3_y7.tif")
        p.addRow("Sample filename", self.sample_edit)

        self.test_lbl = QtWidgets.QLabel("—")
        self.test_lbl.setStyleSheet("color:#aaa;")
        p.addRow("Parsed (x,y)", self.test_lbl)

        # buttons
        btns = QtWidgets.QHBoxLayout()
        self.use_btn = QtWidgets.QPushButton("Use this regex")
        self.cancel_btn = QtWidgets.QPushButton("Cancel")
        btns.addStretch(1)
        btns.addWidget(self.cancel_btn)
        btns.addWidget(self.use_btn)

        layout.addWidget(tpl_box)
        layout.addWidget(builder_box)
        layout.addWidget(preview_box)
        layout.addLayout(btns)

        # wiring
        self.template_combo.currentTextChanged.connect(self._apply_template)
        for w in (self.prefix_edit, self.sep_edit, self.order_combo, self.include_markers_check):
            if hasattr(w, "textChanged"):
                w.textChanged.connect(self._rebuild_from_builder)
            if hasattr(w, "currentTextChanged"):
                w.currentTextChanged.connect(self._rebuild_from_builder)
            if hasattr(w, "toggled"):
                w.toggled.connect(self._rebuild_from_builder)

        self.regex_preview.textChanged.connect(self._test_regex)
        self.sample_edit.textChanged.connect(self._test_regex)
        self.ignorecase_check.toggled.connect(self._test_regex)

        self.use_btn.clicked.connect(self._accept)
        self.cancel_btn.clicked.connect(self.reject)

        # init
        self._apply_template(self.template_combo.currentText())
        self._test_regex()

    def _apply_template(self, name: str):
        self.regex_preview.setText(self.templates[name])

    def _rebuild_from_builder(self):
        prefix = re.escape(self.prefix_edit.text().strip())
        sep = re.escape(self.sep_edit.text().strip() or "_")
        order = self.order_combo.currentText()
        include_markers = self.include_markers_check.isChecked()

        # signed ints by default
        num = r"(?P<{}>-?\d+)"

        if include_markers:
            if order == "x then y":
                pat = rf".*{prefix}{sep}x{num.format('x')}{sep}y{num.format('y')}.*"
            else:
                pat = rf".*{prefix}{sep}y{num.format('y')}{sep}x{num.format('x')}.*"
        else:
            if order == "x then y":
                pat = rf".*{prefix}{sep}{num.format('x')}{sep}{num.format('y')}.*"
            else:
                pat = rf".*{prefix}{sep}{num.format('y')}{sep}{num.format('x')}.*"

        self.regex_preview.setText(pat)

    def _test_regex(self):
        pat = self.regex_preview.text()
        flags = re.IGNORECASE if self.ignorecase_check.isChecked() else 0
        try:
            rx = re.compile(pat, flags)
            m = rx.search(self.sample_edit.text().strip())
            if not m:
                self.test_lbl.setText("no match")
                return
            x = m.group("x") if "x" in m.groupdict() else "?"
            y = m.group("y") if "y" in m.groupdict() else "?"
            self.test_lbl.setText(f"({x}, {y})")
        except Exception as e:
            self.test_lbl.setText(f"invalid regex: {e}")

    def _accept(self):
        self.regex_pattern = self.regex_preview.text()
        self.ignorecase = self.ignorecase_check.isChecked()
        self.accept()



if __name__ == '__main__':
    # plot the 2 different weights next to each other in a 2,1 subplot
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(1, 2, sharey=True)
    # linear weights
    from cross_correlate import _blend_weights
    lin_w = _blend_weights(100, profile="linear")
    ax[0].plot(lin_w, label="linear")
    # cosine weights
    cos_w = _blend_weights(100,  profile="cosine")
    ax[1].plot(cos_w, label="cosine")
    ax[1].set_xlabel("overlap pixel")
    ax[0].set_xlabel("overlap pixel")
    ax[0].set_ylabel("weight")
    
    ax[0].set_title("Linear blending weights")
    ax[1].set_title("Cosine blending weights")  

    plt.show()
