"""Load reference spectra from text files and put them on the image's spectral axis.

The first column of a spectrum file is its spectral axis, and every further
column is one spectrum. The axis column holds channel labels such as
``470/40 - 525/50`` (as HS-MOSAIC exports them when the spectral axis uses
custom channel labels, header ``Channel Label``) or numbers (wavenumbers,
wavelengths or channel numbers).

How the spectra reach the image's channels depends on the image's axis:

* Labels that match the image's channel labels (ignoring case and spaces) put
  each row on the channel with that label, whatever the file's row order.
* A continuous axis of spectral positions (calculated from a range, or a
  custom axis of numbers only such as 800, 900, 950 nm) gets numeric spectra
  by linear interpolation, extrapolated flat at the edges.
* A discrete axis (``discrete_axis``; in the GUI a custom axis of channel
  labels or plain channel indices) is never interpolated. Rows whose axis
  values equal the image's channel values go to those channels; otherwise the
  file must have one row per channel and the rows are taken in file order.
  When only channel numbers or the file order place the rows (``mapping``
  "by_index" or "by_position"), the GUI warns the user.
"""
import csv
import locale
import logging
import os
import re
import unicodedata

import numpy as np

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

SPECTRUM_FILE_EXTENSIONS = (".csv", ".txt", ".asc")
# Mappings where nothing in the file confirms which channel a row belongs to.
UNCONFIRMED_MAPPINGS = ("by_index", "by_position")


def channel_label_key(label) -> str:
    """Comparison key for channel labels: ignores case, spaces and dash variants."""
    text = unicodedata.normalize("NFKC", str(label))
    text = text.replace("−", "-").replace("–", "-").replace("—", "-")
    return re.sub(r"\s+", "", text).casefold()


# Column headers that say nothing about the spectrum; the file name is used instead.
_GENERIC_NAME_KEYS = {channel_label_key(name) for name in ("", "rel. Intensity (a.u.)", "Intensity",
                                                           "Intensity (a.u.)")}
# Titles of the axis column (spectral_csv_header and common variants): a first
# row starting with one of these is a header even if its other cells are numbers.
_AXIS_TITLE_KEYS = {channel_label_key(name) for name in (
    "Channel Label", "Channel", "Channels", "Index", "Wavelength", "Wavelength (nm)", "Wavelength [nm]",
    "Wavenumber", "Wavenumber (1/cm)", "Wavenumber [cm⁻¹]", "Raman Shift", "Raman Shift (1/cm)",
    "Raman Shift [cm⁻¹]")}


def read_spectrum_text(path) -> str:
    """Text of a spectrum file: UTF-8 (with or without BOM), else the locale codec, else Latin-1."""
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            return f.read()
    except UnicodeDecodeError:
        pass
    try:
        with open(path, "r", encoding=locale.getpreferredencoding(False), newline="") as f:
            return f.read()
    except UnicodeDecodeError:
        with open(path, "r", encoding="latin-1", newline="") as f:
            return f.read()


def _to_float(text):
    """``float(text)`` or None. Accepts nan/inf; callers check finiteness."""
    try:
        return float(text)
    except ValueError:
        return None


def _is_finite_number(text) -> bool:
    value = _to_float(text)
    return value is not None and bool(np.isfinite(value))


def _preview(labels, limit: int = 3) -> str:
    shown = ", ".join(f"'{label}'" for label in labels[:limit])
    return shown + (", ..." if len(labels) > limit else "")


class SpectrumLoader:
    def __init__(self, target_wavenumbers, dtype=np.uint16, target_labels=None, discrete_axis=False):
        self.target_wavenumbers: np.ndarray or None = target_wavenumbers
        # Channel labels of the image's spectral axis (custom labels), or None.
        self.target_labels: list[str] | None = None if target_labels is None else [str(t) for t in target_labels]
        # True for an axis of named channels (labels / indices): match channels, never interpolate.
        self.discrete_axis = bool(discrete_axis)
        # Numeric axis of the file (None when its axis column holds text labels).
        self.wavenumbers: np.ndarray or None = None
        # The file's axis column as text (CSV files), matched to the image's channel labels.
        self.labels: list[str] | None = None

        # Changed to lists to hold multiple components
        self.spectra: list[np.ndarray] = []
        self.target_spectra: list[np.ndarray] = []
        self.names: list[str] = []

        self.dtype: np.dtype = dtype
        # How the last prepare_spectrum mapped the file onto the image's channels:
        # "interpolated", "by_label", "by_value", "by_index" (channel numbers on a
        # labels-only axis) or "by_position" (file order).
        self.mapping: str | None = None
        # For "by_index" / "by_position": why nothing confirms the channel assignment.
        self.position_note: str | None = None
        # File channels left out because the image has no matching channel.
        self.unused_labels: list[str] = []

    def update_wavenumbers(self, target_wavenumbers):
        self.target_wavenumbers = target_wavenumbers

    def update_target_axis(self, target_wavenumbers, target_labels=None, discrete_axis=False):
        """Point the loader at a new image axis (call ``prepare_spectrum`` afterwards)."""
        self.target_wavenumbers = target_wavenumbers
        self.target_labels = None if target_labels is None else [str(t) for t in target_labels]
        self.discrete_axis = bool(discrete_axis)

    def load_spectrum(self, path):
        # Clear previous data
        self.spectra = []
        self.names = []
        self.labels = None
        self.wavenumbers = None

        ext =os.path.splitext(str(path))[1].lower()
        if ext == '.txt':
            self.wavenumbers, self.spectra, self.names = self._load_txt_spectrum(path)
        elif ext == '.asc':
            self.wavenumbers, self.spectra, self.names = self._load_asc_spectrum(path)
        elif ext == '.csv':
            self._load_csv_spectrum(path)
        else:
            raise ValueError(f"Unsupported spectrum file type '{ext or os.path.basename(str(path))}'. "
                             f"Use a .csv, .txt or .asc file.")

        self.target_spectra = self.prepare_spectrum()
        return self.target_spectra

    def _load_two_column_text_spectrum(self, path):
        wavenumbers = []
        intensities = []
        skipped_lines = 0

        with open(path, 'r', encoding='utf-8-sig') as f:
            for line_number, raw_line in enumerate(f, start=1):
                line = raw_line.strip()
                if not line:
                    continue

                parts = line.split()
                if len(parts) < 2:
                    skipped_lines += 1
                    logger.debug("Skipping short spectrum line %s in %s: %r", line_number, path, raw_line.rstrip())
                    continue

                try:
                    wavenumbers.append(float(parts[0]))
                    intensities.append(float(parts[1]))
                except ValueError:
                    skipped_lines += 1
                    logger.debug("Skipping non-numeric spectrum line %s in %s: %r", line_number, path, raw_line.rstrip())
                    continue

        if not wavenumbers:
            raise ValueError(f"No numeric two-column spectrum data found in {path}.")

        if skipped_lines:
            logger.info("Ignored %s non-numeric/header line(s) while loading %s.", skipped_lines, path)

        name = os.path.splitext(os.path.basename(path))[0]
        # Return as lists to maintain consistency with multi-column CSV
        return np.array(wavenumbers), [np.array(intensities)], [name]

    def _load_txt_spectrum(self, path):
        return self._load_two_column_text_spectrum(path)

    def _load_asc_spectrum(self, path):
        return self._load_two_column_text_spectrum(path)

    def _load_csv_spectrum(self, path):
        """Parse a comma-separated spectrum file into the loader's fields.

        Leading lines that are not data (a header row, ``#`` comment lines as
        written by ``np.savetxt``) are skipped; the last of them names the
        columns. A data line has an axis value and one number per spectrum.
        """
        rows = []
        lines = read_spectrum_text(path).splitlines()
        for line_number, row in enumerate(csv.reader(lines, skipinitialspace=True), start=1):
            cells = [cell.strip() for cell in row]
            while cells and cells[-1] == "":
                cells.pop()
            if cells:
                rows.append((line_number, cells))

        header = None
        data_rows = []
        for k, (line_number, cells) in enumerate(rows):
            # Number-like value cells (nan/inf included) make a data row; a
            # non-finite one is reported below instead of hiding the row.
            values_are_numeric = len(cells) >= 2 and all(_to_float(cell) is not None for cell in cells[1:])
            if cells[0].startswith("#") and not values_are_numeric:
                # '#' comment line (np.savetxt header); the last one before the data names
                # the columns. A '#' row with numbers is data: a label may start with '#'.
                if not data_rows:
                    header = [cells[0].lstrip("#").strip()] + cells[1:]
                continue
            if not data_rows and _to_float(cells[0]) is None:
                if not values_are_numeric:
                    header = cells  # title / header lines before the data; the last one names the columns
                    continue
                # Text label with numbers: a header only if no header came before
                # (pandas' numeric column names). After a header it is the first
                # channel, even when the next label is a number ("BF", then "405").
                next_cells = rows[k + 1][1] if k + 1 < len(rows) else None
                if header is None and self._is_header_row(cells, values_are_numeric, next_cells):
                    header = cells
                    continue
            if _to_float(cells[0]) is not None and not _is_finite_number(cells[0]):
                raise ValueError(f"Line {line_number}: '{cells[0]}' is not a number.")
            data_rows.append((line_number, cells))

        if not data_rows:
            raise ValueError("No spectrum data found. Expected comma-separated columns: the spectral axis "
                             "(numbers or channel labels), then one intensity column per spectrum.")

        n_spectra = len(data_rows[0][1]) - 1
        axis_texts = []
        columns = [[] for _ in range(n_spectra)]
        for line_number, cells in data_rows:
            if len(cells) - 1 != n_spectra:
                raise ValueError(f"Line {line_number} has {len(cells) - 1} intensity values; "
                                 f"the first data line has {n_spectra}.")
            axis_texts.append(cells[0])
            for column, cell in zip(columns, cells[1:]):
                if not _is_finite_number(cell):
                    raise ValueError(f"Line {line_number}: '{cell}' is not a number.")
                column.append(float(cell))

        # The axis column is always kept as text, so it can be matched to the
        # image's channel labels by name. Only when every entry is a number is
        # it also a numeric axis (an export with a "Channel Label" header can
        # hold plain channel numbers 0, 1, 2, ...).
        self.labels = list(axis_texts)
        if all(_is_finite_number(text) for text in axis_texts):
            self.wavenumbers = np.array([float(text) for text in axis_texts])
        else:
            self.wavenumbers = None
        self.spectra = [np.array(column) for column in columns]

        stem = os.path.splitext(os.path.basename(str(path)))[0]
        names = []
        for j in range(n_spectra):
            name = header[j + 1] if header is not None and j + 1 < len(header) else ""
            if channel_label_key(name) in _GENERIC_NAME_KEYS:
                name = stem if n_spectra == 1 else f"{stem} {j + 1}"
            names.append(name)
        self.names = names
        return self.wavenumbers, self.spectra, self.names

    @staticmethod
    def _is_header_row(cells, values_are_numeric: bool, next_cells) -> bool:
        """Whether the first row of a CSV file is a column-header row.

        A row whose axis cell is number-like (nan included) is data. Otherwise
        it is a header when its axis cell is empty (pandas' unnamed index,
        ",0,1"), when its value cells are not numbers ("Channel Label, rel.
        Intensity"), when its axis cell is a known axis title ("Wavenumber
        (1/cm),1,2"), or when its value cells are pandas' default column names
        0, 1, 2, ... over a numeric axis ("Shift,0,1"). A text label with
        intensities ("BF,10.0") is the first row of a header-less label file.
        """
        axis = cells[0]
        if _to_float(axis) is not None:
            return False
        if axis == "" or not values_are_numeric:
            return True
        if channel_label_key(axis) in _AXIS_TITLE_KEYS:
            return True
        column_numbers = all(cell == str(i) for i, cell in enumerate(cells[1:]))
        return column_numbers and next_cells is not None and _is_finite_number(next_cells[0])

    def prepare_spectrum(self, scale_to_dtype=False) -> list[np.ndarray]:
        self._map_onto_target_axis()

        if scale_to_dtype:
            logger.info("Scaling spectra to dtype: %s", self.dtype)
            self.scale_to_dtype()

        return self.target_spectra

    def scale_to_dtype(self):
        # Scale each target spectrum individually
        scaled_spectra = []
        for spec in self.target_spectra:
            max_value = np.max(spec)
            if max_value > 0:
                scaled = (spec / max_value * np.iinfo(self.dtype).max).astype(self.dtype)
            else:
                scaled = spec.astype(self.dtype)
            scaled_spectra.append(scaled)
        self.target_spectra = scaled_spectra

    def _target_axis(self) -> np.ndarray:
        if self.target_wavenumbers is None:
            raise ValueError("Load an image first: imported spectra are put on the image's spectral axis.")
        target = np.asarray(self.target_wavenumbers, dtype=float).ravel()
        if target.size == 0:
            raise ValueError("The image has no spectral channels.")
        return target

    def _usable_target_labels(self, n_channels: int) -> list[str] | None:
        """The image's channel labels, if they describe all ``n_channels`` channels."""
        if self.target_labels is None or len(self.target_labels) != n_channels:
            return None
        return self.target_labels

    def _file_axis_names(self) -> list[str]:
        """The file's axis entries as text, for messages and ``unused_labels``."""
        if self.labels is not None:
            return list(self.labels)
        return [f"{value:g}" for value in np.asarray(self.wavenumbers, dtype=float)]

    def _map_onto_target_axis(self):
        """Put the loaded spectra on the image's spectral axis.

        1. The file's axis entries are the image's channel labels: matched by name.
        2. Discrete axis (``discrete_axis``; in the GUI a custom axis of channel
           labels or plain channel indices): no interpolation, because a named
           channel is not a point on a continuous spectrum.
           a. the file's axis values are the image's channel values (one row per
              channel): matched by value. When those values are only the channel
              numbers 0..N-1 (labels-only axis), ``mapping == "by_index"``;
           b. else the file needs one row per channel, taken in file order
              (``mapping == "by_position"``).
           For "by_index" and "by_position" ``position_note`` says why nothing
           confirms the channel assignment; the GUI warns the user.
        3. Continuous axis (calculated, or a custom axis of numbers only): a
           numeric file axis is interpolated; text labels fall back to file
           order as in 2b.
        """
        target = self._target_axis()
        if not self.spectra:
            raise ValueError("No spectrum data loaded.")
        self.unused_labels = []
        self.position_note = None
        targets = self._usable_target_labels(target.size)
        if targets is not None and self.labels is not None:
            order = self._label_order(self.labels, targets)
            if order is not None:
                self._apply_order(order, "by_label")
                return
        if self.wavenumbers is not None:
            if not self.discrete_axis:
                self.interpolate_and_cut_spectrum()
                return
            order = self._value_order(self.wavenumbers, target)
            if order is not None:
                if self._is_index_axis(target):
                    # A labels-only (or "Default: Indices") custom axis has the
                    # values 0..N-1, so this "value match" only matches channel
                    # numbers: nothing confirms which channel is which.
                    self._apply_order(order, "by_index")
                    self.position_note = (
                        "the file gives its channels by number (0, 1, 2, ...), not by the image's channel "
                        "labels" if targets is not None else
                        "the file gives its channels by number (0, 1, 2, ...) only")
                else:
                    self._apply_order(order, "by_value")
                return
        self._map_by_position(target, targets)

    @staticmethod
    def _is_index_axis(target: np.ndarray) -> bool:
        """Whether the axis values are just the channel numbers 0..N-1."""
        return bool(np.allclose(target, np.arange(target.size), rtol=0, atol=1e-6))

    @staticmethod
    def _label_order(file_labels, targets) -> list[int] | None:
        """Index into ``file_labels`` for each target label, or None if they don't all match once."""
        file_keys = [channel_label_key(label) for label in file_labels]
        target_keys = [channel_label_key(label) for label in targets]
        if len(set(file_keys)) != len(file_keys) or len(set(target_keys)) != len(target_keys):
            return None
        position = {key: i for i, key in enumerate(file_keys)}
        if any(key not in position for key in target_keys):
            return None
        return [position[key] for key in target_keys]

    @staticmethod
    def _value_order(file_values, target) -> list[int] | None:
        """Index into ``file_values`` equal to each target value, or None if they don't all match once.

        The file must have exactly one row per channel: a densely sampled
        spectrum that happens to contain the channel values is not a channel
        match (picking those points would be point-sampling, i.e. interpolation).
        """
        file_values = np.asarray(file_values, dtype=float)
        if file_values.size != len(target):
            return None
        target = np.asarray(target, dtype=float)
        if np.allclose(file_values, target, rtol=1e-5, atol=1e-6):
            return list(range(target.size))  # same values in the same order (repeats allowed)
        order = []
        for value in target:
            hits = np.flatnonzero(np.isclose(file_values, value, rtol=1e-5, atol=1e-6))
            if hits.size != 1:
                return None
            order.append(int(hits[0]))
        return order if len(set(order)) == len(order) else None

    def _apply_order(self, order: list[int], mapping: str):
        self.target_spectra = [np.asarray(spec, dtype=float)[order] for spec in self.spectra]
        used = set(order)
        self.unused_labels = [name for i, name in enumerate(self._file_axis_names()) if i not in used]
        if self.unused_labels:
            logger.info("Channels %s in the spectrum file have no matching image channel; left out.",
                        _preview(self.unused_labels))
        self.mapping = mapping

    def _map_by_position(self, target: np.ndarray, targets: list[str] | None):
        """Take the file's rows channel by channel, in file order (no interpolation)."""
        n_channels = target.size
        n_rows = len(self.spectra[0])
        file_axis = self._file_axis_names()
        if self.labels is not None and self.wavenumbers is None:
            if targets is None:
                note = (f"the file names its channels with labels ({_preview(file_axis)}), "
                        f"but the image's spectral axis has none")
            else:
                file_keys = {channel_label_key(label) for label in file_axis}
                missing = [label for label in targets if channel_label_key(label) not in file_keys]
                note = (f"the channel labels in the file don't match the image's "
                        f"(not in the file: {_preview(missing)})" if missing else
                        "some channel labels appear more than once, so they can't be matched by name")
        else:
            image_values = [f"{value:g}" for value in target]
            if len(set(np.round(target, 6))) < target.size:
                note = (f"the image's custom channel values repeat ({_preview(image_values)}), so the "
                        f"file's rows can't be matched to them by value")
            else:
                image_axis = targets if targets is not None else image_values
                note = (f"the image's spectral axis is made of named channels, and the file's axis "
                        f"values ({_preview(file_axis)}) are not the image's channels ({_preview(image_axis)})")
        if n_rows != n_channels:
            reason = ("An axis of channel labels or channel numbers is not interpolated" if self.discrete_axis
                      else "Channel labels can't be interpolated onto the image's axis")
            raise ValueError(f"The spectrum can't be matched to the image's channels: {note}, and the file "
                             f"has {n_rows} channels while the image has {n_channels}. {reason}, so the "
                             f"file needs one row per image channel.")
        self.target_spectra = [np.asarray(spec, dtype=float).copy() for spec in self.spectra]
        self.mapping = "by_position"
        self.position_note = note

    def interpolate_and_cut_spectrum(self):
        target = self._target_axis()
        if self.wavenumbers is None or not self.spectra:
            raise ValueError("No spectrum data loaded.")
        # Work on sorted copies: the loaded data keep the file's row order
        # (labels and later channel-order matching depend on it).
        wavenumbers = np.asarray(self.wavenumbers, dtype=float)
        spectra = [np.asarray(s, dtype=float) for s in self.spectra]

        # 1. Handle Wavenumber Sorting
        if wavenumbers.size > 1 and np.amin(np.diff(wavenumbers)) < 0:
            logger.info("Wavenumbers are not ordered. Sorting them.")
            sort_idx = np.argsort(wavenumbers)
            wavenumbers = wavenumbers[sort_idx]
            # Sort every loaded spectrum to match the new wavenumber order
            spectra = [s[sort_idx] for s in spectra]

        # 2. Check Range
        low, high = float(wavenumbers[0]), float(wavenumbers[-1])
        target_low, target_high = float(np.min(target)), float(np.max(target))
        if target_high < low or target_low > high:
            raise ValueError(f"The file's spectral axis ({low:g} to {high:g}) does not overlap the image's "
                             f"({target_low:g} to {target_high:g}). Check that both use the same unit.")
        if target_low < low or target_high > high:
            logger.warning("Wavenumbers are out of range. Extrapolating. This may cause artifacts.")

        # 3. Interpolate EVERY loaded spectrum
        self.target_spectra = []
        for spec in spectra:
            interp_spec = np.interp(target, wavenumbers, spec)
            self.target_spectra.append(interp_spec)
        self.unused_labels = []
        self.position_note = None
        self.mapping = "interpolated"


if __name__ == '__main__':
    import matplotlib.pyplot as plt

    wavenumbers = np.linspace(2600, 3100, 101)
    loader = SpectrumLoader(wavenumbers)
    # loader.load_spectrum("../example_data/Beads Spektren/09_02_2022/2022_02_09_polystyrene_3um_bads_glass_647nm_790nmcent_600gr_500nm_blz_10x10s_02.asc")
    loader.load_spectrum("../2025_03_17_12-38-30_W_seeds.csv")
    plt.subplot(2, 1, 1)
    plt.title("Original Spectrum")
    for spectrum in loader.spectra:
        plt.plot(loader.wavenumbers, spectrum)
    plt.subplot(2, 1, 2)
    plt.title("Interpolated Spectrum")
    for spectrum in loader.target_spectra:
        plt.plot(loader.target_wavenumbers, spectrum)
    plt.show()
