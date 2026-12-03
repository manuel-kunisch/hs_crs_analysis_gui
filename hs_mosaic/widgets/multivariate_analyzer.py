import hashlib
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

import numpy as np
from matplotlib import pyplot as plt
from scipy.ndimage import gaussian_filter1d, gaussian_filter, zoom as ndi_zoom
from scipy.optimize import nnls
from skimage.restoration import rolling_ball
from sklearn.decomposition import PCA, NMF

from hs_mosaic.widgets.custom_pyqt_objects import ImageViewYX
from hs_mosaic.widgets import nnls_pytorch
from hs_mosaic.widgets import torch_devices
from hs_mosaic.widgets import torch_nmf
from hs_mosaic.widgets.spectral_axis import normalize_spectral_unit, spectral_axis_label
from hs_mosaic.widgets.unmixing_diagnostics import ETA_CRITICAL, RankEstimate, estimate_noise_sigma, separability

d_type = '16bit'

logger = logging.getLogger(__name__)

# Seed-free NNMF initializations, named as scikit-learn's ``NMF(init=...)``.
# 'custom' (the user's seeds) is controlled separately by ``custom_nnmf_init``.
SEED_FREE_INIT_METHODS: tuple[str, ...] = ('random', 'nndsvd', 'nndsvda', 'nndsvdar')
SVD_INIT_METHODS: frozenset[str] = frozenset({'nndsvd', 'nndsvda', 'nndsvdar'})

# How components without a seed get their H spectrum in seeded (custom) NNMF
# and when Fixed-H NNLS completes missing spectra:
#   'residual'     - per component, the average of the worst-explained pixels
#                    after fitting the other seeds (the pre-v0.9.11 behaviour)
#   'residual_svd' - the leading directions of the whole residual (data minus
#                    what all seeds explain), NNDSVD sign rule
UNSEEDED_FILL_METHODS: tuple[str, ...] = ('residual', 'residual_svd')
# Extra residual directions the SVD fill may move on to when a leading one is
# already described by the existing spectra.
RESIDUAL_SVD_EXTRA_CANDIDATES = 3
# Zero channels of an SVD fill spectrum are lifted to this fraction of its
# maximum: multiplicative updates cannot grow an exact zero.
RESIDUAL_SVD_FLOOR = 0.01


def nndsvd_spectrum(u: np.ndarray, v: np.ndarray) -> tuple[np.ndarray | None, float]:
    """Non-negative spectrum from one singular pair, by the NNDSVD sign rule.

    The pair's sign is arbitrary, so the positive and the negative part are
    both candidates and the part with the larger ``||u_part|| * ||v_part||``
    wins (Boutsidis & Gallopoulos 2008). Returns the unit-norm spectrum (the
    ``v`` part) and that norm product (1.0 for a single-signed pair), or
    ``(None, 0.0)`` when both parts are empty.
    """
    u = np.asarray(u, dtype=np.float64)
    v = np.asarray(v, dtype=np.float64)
    u_p, v_p = np.maximum(u, 0.0), np.maximum(v, 0.0)
    u_n, v_n = np.maximum(-u, 0.0), np.maximum(-v, 0.0)
    m_p = float(np.linalg.norm(u_p) * np.linalg.norm(v_p))
    m_n = float(np.linalg.norm(u_n) * np.linalg.norm(v_n))
    part, weight = (v_p, m_p) if m_p >= m_n else (v_n, m_n)
    norm = float(np.linalg.norm(part))
    if weight <= 0.0 or norm <= 0.0:
        return None, 0.0
    return part / norm, weight


def leading_singular_directions(matrix: np.ndarray, n_directions: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Exact leading singular triplets of a tall (pixels, channels) matrix.

    Uses the eigen-decomposition of the small ``channels x channels`` Gram
    matrix, so memory stays at ``pixels x n_directions`` and the result is
    deterministic (no randomized SVD). Accurate for the leading directions,
    which are the only ones this is used for. Returns ``U`` (pixels, n),
    ``S`` (n,) and ``Vt`` (n, channels), ordered by decreasing ``S``.
    """
    m = np.asarray(matrix, dtype=np.float64)
    n_directions = int(max(0, min(n_directions, m.shape[1])))
    gram = m.T @ m
    eigenvalues, eigenvectors = np.linalg.eigh(gram)
    order = np.argsort(eigenvalues)[::-1][:n_directions]
    singular = np.sqrt(np.maximum(eigenvalues[order], 0.0))
    vt = eigenvectors[:, order].T
    u = m @ vt.T
    nonzero = singular > 0.0
    u[:, nonzero] /= singular[nonzero]
    u[:, ~nonzero] = 0.0
    return u, singular, vt


def singular_values_chunked(matrix: np.ndarray, chunk_rows: int = 65536) -> np.ndarray:
    """All singular values (decreasing) of a tall matrix, via a float64 Gram
    matrix accumulated in row chunks, so a large float32 image never needs a
    full float64 copy. Rank-deficient directions come out as (near) zeros."""
    m = np.asarray(matrix)
    n_channels = m.shape[1]
    gram = np.zeros((n_channels, n_channels), dtype=np.float64)
    for start in range(0, m.shape[0], chunk_rows):
        block = np.asarray(m[start:start + chunk_rows], dtype=np.float64)
        block = np.nan_to_num(block, nan=0.0, posinf=0.0, neginf=0.0)
        gram += block.T @ block
    eigenvalues = np.linalg.eigvalsh(gram)
    return np.sqrt(np.maximum(eigenvalues[::-1], 0.0))


def _sanitize_nmf_input(data: np.ndarray) -> np.ndarray:
    """float32, finite, >= 0: the same sanitizing the torch solver applies.

    Clean data (the usual case) is returned without the two full-size copies
    the repair needs.
    """
    x = np.asarray(data, dtype=np.float32)
    if x.size == 0 or (np.isfinite(x).all() and float(x.min()) >= 0.0):
        return x
    return np.maximum(np.nan_to_num(x, nan=0.0, posinf=0.0, neginf=0.0), 0.0)


def compute_random_nmf_init(
        data: np.ndarray,
        n_components: int,
        backend: str,
        random_state: int = 0,
) -> tuple[np.ndarray, np.ndarray]:
    """The random (W, H) start each NNMF backend uses on its own.

    ``backend='torch'``: uniform [0, 1) from ``torch_nmf.random_nmf_init``.
    ``backend='sklearn'``: ``abs(normal) * sqrt(mean(X) / k)`` from
    scikit-learn's ``_initialize_nmf(init='random')``. Passing either start
    back to its backend as a custom init reproduces the backend's own random
    run, so seed-free random results are unchanged by making the start explicit.
    """
    x = np.asarray(data)
    n_components = int(n_components)
    if backend == 'torch':
        return torch_nmf.random_nmf_init(x.shape[0], x.shape[1], n_components, seed=random_state)
    if backend != 'sklearn':
        raise ValueError(f"Unknown NNMF backend '{backend}' for a random start. Expected 'torch' or 'sklearn'.")
    from sklearn.decomposition._nmf import _initialize_nmf

    w, h = _initialize_nmf(_sanitize_nmf_input(x), n_components, init='random', random_state=random_state)
    return np.asarray(w, dtype=np.float32), np.asarray(h, dtype=np.float32)


def compute_svd_nmf_init(
        data: np.ndarray,
        n_components: int,
        init: str,
        random_state: int = 0,
) -> tuple[np.ndarray, np.ndarray]:
    """Build an NNDSVD-family start (W, H) for ``data ≈ W @ H``.

    Wraps scikit-learn's ``_initialize_nmf`` so the start is exactly what
    ``NMF(init='nndsvd' | 'nndsvda' | 'nndsvdar')`` would use. The init is
    computed once here and handed to the solver as a custom init, so the
    PyTorch MU path and the scikit-learn path start from the same matrices.
    ``_initialize_nmf`` is private but its signature has been stable across
    every supported scikit-learn release (1.2 through 1.9).
    """
    from sklearn.decomposition._nmf import _initialize_nmf

    init = str(init).strip().lower()
    if init not in SVD_INIT_METHODS:
        raise ValueError(f"Unsupported SVD init '{init}'. Expected one of {sorted(SVD_INIT_METHODS)}.")
    x = _sanitize_nmf_input(data)
    n_components = int(n_components)
    max_rank = min(x.shape)
    if n_components > max_rank:
        raise ValueError(
            f"{init.upper()} initialization needs at most {max_rank} components for this data "
            f"(limited by {x.shape[1]} spectral channels), but {n_components} were requested. "
            "Reduce the component count or use Random initialization."
        )
    w, h = _initialize_nmf(x, n_components, init=init, random_state=random_state)
    return np.asarray(w, dtype=np.float32), np.asarray(h, dtype=np.float32)


@dataclass(frozen=True)
class HSeedScaleState:
    absolute: np.ndarray | None
    scale_factors: np.ndarray | None


class MultivariateAnalyzer(object):
    def __init__(self, data, n_components, wavenumbers, method='NNMF'):
        self.resonance_data_zyx = None
        self.full_W_seed = False
        self.H_weighted_W_seed = False
        self.avg_W_seed = False
        self.w_seed_mode = 'nnls'
        self.custom_nnmf_init:bool = False
        # Start used when custom_nnmf_init is False: one of SEED_FREE_INIT_METHODS.
        self.seed_free_init: str = 'random'
        # Last seed-free start (W0, H0), cached so the seed window and the run
        # share one computation; see build_seed_free_start().
        self._seed_free_start: dict | None = None
        # The start the last seedFreeNNMF run actually used ({'init',
        # 'random_backend', 'W', 'H'}); set by the run itself, so GUI changes
        # made while a run is in progress cannot alter it.
        self.last_seed_free_start: dict | None = None
        # Optional hook, called with that record as soon as a seed-free run has
        # built its start (from the analysis thread); the GUI uses it to show
        # the start in the seed window without computing it a second time.
        self.seed_free_start_callback: Callable[[dict], None] | None = None
        # How H spectra of components without a seed are filled (UNSEEDED_FILL_METHODS).
        self.unseeded_fill: str = 'residual'
        # component -> how its H row was filled since the last reset_seeds()
        # ({'method', ...}); read by review_component_spectra().
        self.unseeded_fill_log: dict[int, dict] = {}
        # (id, shape) of the cube / data the cached noise sigma / rank belongs to
        self._noise_sigma_cache: tuple[tuple, float] | None = None
        self._rank_cache: tuple[tuple, RankEstimate] | None = None
        self.spectral_info = None
        self.spectral_units = "cm⁻¹"
        self.wavenumbers = None
        self.seed_W = None
        self.seed_H = None
        self.seed_H_absolute = None
        self.seed_H_unity_scale_factors = None
        self.seed_H_background_flag = None
        self.pca_ready = None
        self.PCs = None
        self.pca_2DX = None
        self.pca_X = None
        self._n_components = None
        self.pca_data_std = None
        self.seed_pixels = None
        self.fixed_W_2D = None
        self.fixed_W = None
        self.fixed_H = None
        self._W_prepared = False
        self.raw_data_3d = None
        self.data_2d = None
        self.prepared = None
        self.resonance_data_2d = None
        self.analysis_method = method
        self.nnmf_solver = 'mu'
        # Backend selection for the PyTorch MU NMF path. Two functional modes:
        #   'gpu' (default) - try GPU (CUDA > MPS > XPU), silently fall back
        #                     to CPU torch if none available.
        #   'cpu'           - skip the PyTorch path entirely; the caller falls
        #                     back to the scikit-learn MU NMF (NOT torch CPU).
        # 'auto' is kept as a backwards-compat alias for 'gpu' so v0.9.3 and
        # earlier presets keep loading correctly.
        self.nnmf_backend_preference = 'gpu'
        self.prefer_torch_nmf = True
        self.nnmf_max_iter = 500
        self.torch_nmf_max_iter = self.nnmf_max_iter
        self.torch_nmf_tol = 1e-4
        # Early-stopping patience: declare convergence only after this many
        # consecutive below-tolerance error checks. Default 1 matches the
        # pre-v0.9.4 behavior (exit at the first below-tol check)
        self.torch_nmf_patience = 1
        # If True, wrap the MU update body in torch.compile() to fuse ops
        # into single kernels.
        self.torch_nmf_use_compile = False
        self.w_seed_downsample_factor = 4
        self.prefer_torch_nnls = True
        self.nnls_max_iter = 500
        self.torch_nnls_max_iter = self.nnls_max_iter
        self.torch_nnls_tol = 1e-4
        self.torch_nnls_chunk_size = 32768
        self._nnls_abundance_cache = {}
        self.last_nnls_info: dict | None = None
        self.last_nnmf_info: dict | None = None
        self.responsiveness_callback = None
        self.update_image_data(data, n_components, wavenumbers)

    def set_responsiveness_callback(self, callback):
        self.responsiveness_callback = callback

    def _maybe_yield_to_ui(self):
        callback = self.responsiveness_callback
        if callback is None:
            return
        try:
            callback()
        except Exception:
            logger.debug("Responsiveness callback failed.", exc_info=True)

    def update_spectral_info(self, spectral_info: list[dict[str, float | int]]):
        self.spectral_info = spectral_info
        logger.info(f'MV Anaylzer: Updated spectral info: {self.spectral_info}')
        self._W_prepared = False

    def _clear_nnls_abundance_cache(self):
        self._nnls_abundance_cache = {}
        self.last_nnls_info = None

    @staticmethod
    def _matrix_fro_norm(data: np.ndarray) -> float:
        working_data = np.asarray(data, dtype=np.float64)
        working_data = np.nan_to_num(working_data, nan=0.0, posinf=0.0, neginf=0.0)
        return float(np.linalg.norm(working_data, ord='fro'))

    def _finalize_fit_info(self, info: dict, data: np.ndarray) -> dict:
        info = dict(info)
        final_error = info.get("final_error")
        data_norm = self._matrix_fro_norm(data)
        info["data_norm"] = data_norm
        if final_error is None:
            info["relative_error"] = None
            return info
        if data_norm <= np.finfo(np.float64).eps:
            info["relative_error"] = 0.0 if abs(float(final_error)) <= np.finfo(np.float64).eps else None
            return info
        info["relative_error"] = float(final_error) / data_norm
        return info

    """
    Bookkeeping of unity scaling for NNMF/NNLS
    """
    @staticmethod
    def scale_H_rows_to_unity(seed_H: np.ndarray | None, eps: float = 1e-8) -> tuple[np.ndarray | None, np.ndarray | None]:
        if seed_H is None:
            return None, None
        H = np.asarray(seed_H, dtype=np.float64)
        if H.ndim != 2:
            return np.array(H, copy=True), None

        H_scaled = np.nan_to_num(H, nan=0.0, posinf=0.0, neginf=0.0)
        H_scaled = np.maximum(H_scaled, 0.0)
        scale_factors = np.ones(H_scaled.shape[0], dtype=np.float64)
        for component_index in range(H_scaled.shape[0]):
            row_scale = float(np.max(H_scaled[component_index]))
            if row_scale > eps:
                H_scaled[component_index] = H_scaled[component_index] / row_scale
                scale_factors[component_index] = row_scale
        return H_scaled, scale_factors

    def clear_H_seed_scale_reference(self):
        """
        Clears the references to the original absolute scale of the seed H and the unity normalization factors.
        """
        self.seed_H_absolute = None
        self.seed_H_unity_scale_factors = None

    def capture_H_seed_scale_state(self) -> HSeedScaleState:
        return HSeedScaleState(
            absolute=None if self.seed_H_absolute is None else np.array(self.seed_H_absolute, copy=True),
            scale_factors=(
                None
                if self.seed_H_unity_scale_factors is None
                else np.array(self.seed_H_unity_scale_factors, copy=True)
            ),
        )

    def restore_H_seed_scale_state(self, state: HSeedScaleState | None):
        """

        """
        if state is None:
            self.clear_H_seed_scale_reference()
            return
        self.seed_H_absolute = None if state.absolute is None else np.array(state.absolute, copy=True)
        self.seed_H_unity_scale_factors = (
            None if state.scale_factors is None else np.array(state.scale_factors, copy=True)
        )

    def _annotate_H_seed_scale_info(self, info: dict) -> dict:
        info = dict(info)
        if self.seed_H_unity_scale_factors is not None:
            info["h_seed_normalized_to_unity"] = True
            info["h_seed_unity_scale_factors"] = np.asarray(self.seed_H_unity_scale_factors, dtype=float).tolist()
        return info

    def apply_H_seed_unity_normalization(self, eps: float = 1e-8) -> np.ndarray | None:
        if self.seed_H is None:
            self.clear_H_seed_scale_reference()
            return None

        existing_absolute = None if self.seed_H_absolute is None else np.asarray(self.seed_H_absolute, dtype=np.float64).copy()
        existing_scale_factors = (
            None
            if self.seed_H_unity_scale_factors is None
            else np.asarray(self.seed_H_unity_scale_factors, dtype=np.float64).copy()
        )
        current_seed_H = np.asarray(self.seed_H, dtype=np.float64).copy()
        normalized_H, scale_factors = self.scale_H_rows_to_unity(self.seed_H, eps=eps)
        if normalized_H is None:
            self.seed_H_unity_scale_factors = None
            return None

        self.seed_H = normalized_H
        if (
                existing_absolute is not None
                and existing_scale_factors is not None
                and existing_absolute.shape == normalized_H.shape
                and existing_scale_factors.shape == scale_factors.shape
        ):
            self.seed_H_absolute = existing_absolute
            self.seed_H_unity_scale_factors = existing_scale_factors
        else:
            self.seed_H_absolute = current_seed_H
            self.seed_H_unity_scale_factors = scale_factors
        self._clear_nnls_abundance_cache()
        return self.seed_H_unity_scale_factors

    def update_image_data(self, data: np.ndarray, n_components: int, wavenumbers: np.ndarray):
        self.prepared = False
        self.raw_data_3d = data
        if data is not None:
            self.resonance_data_zyx = data[...]
        self.fixed_H = None
        self.fixed_W = None
        # 2D equivalent with spectral slices at axis 0
        self.fixed_W_2D = None
        self.seed_pixels = None
        self.pca_data_std = None
        self._n_components = n_components
        self.pca_X = None
        self.pca_2DX = None  # reshaped 2D PCA image data
        self.PCs = None
        self.pca_ready = False
        self.seed_H = None
        self.seed_H_absolute = None
        self.seed_H_unity_scale_factors = None
        self.seed_H_background_flag = None
        self.seed_W = None
        self._W_prepared = False
        self.avg_W_seed = False
        self.full_W_seed = False
        self.H_weighted_W_seed = False
        self.w_seed_mode = 'nnls'
        self._clear_nnls_abundance_cache()
        self._seed_free_start = None
        self.last_seed_free_start = None
        self.last_nnmf_info = None
        self.unseeded_fill_log = {}
        # keyed on id(): drop them so a new array that reuses an old id cannot hit
        self._noise_sigma_cache = None
        self._rank_cache = None
        self.wavenumbers = wavenumbers
        if self.raw_data_3d is not None:
            logger.info(f'{self.raw_data_3d.shape=}')
            self.standardize_and_reshape_data()
        else:
            logger.warning('No data provided to the MV analyzer')

    def update_wavenumbers(self, wavenumbers):
        # TODO: in future also update the results then? If analysis is fast enough
        self.wavenumbers = wavenumbers

    def set_spectral_units(self, unit: str):
        self.spectral_units = normalize_spectral_unit(unit)

    def update_resonance_image_data(self, data: np.ndarray):
        logger.info('Updated resonance/subtracted data in the MV analyzer')
        self._clear_nnls_abundance_cache()
        self.last_nnmf_info = None
        # check if the emitted data is non-empty
        if data.size:
            self.resonance_data_zyx = data
            if self.resonance_data_zyx.ndim == 3:
                # (bands, y, x) -> (pixels, bands), C-contiguous (see
                # _cube_to_pixel_matrix for why the layout matters).
                self.resonance_data_2d = self._cube_to_pixel_matrix(self.resonance_data_zyx)
            return
        logger.warning('No subtraction data available, restoring original data')
        self.resonance_data_2d = self.data_2d
        self.resonance_data_zyx = self.raw_data_3d
        # recalc seeds?

    def get_n_components(self):
        return self._n_components

    def update_components(self, n_components):
        self._n_components = n_components
        self._clear_nnls_abundance_cache()
        self._seed_free_start = None
        if self.seed_H is not None:
            if self.seed_H.shape[0] < n_components:
                # Add rows of ones to the seed matrix
                new_rows = n_components - self.seed_H.shape[0]
                self.seed_H = np.vstack((self.seed_H, np.zeros((new_rows, self.raw_data_3d.shape[0])))
                                        )
                self.seed_H_background_flag = np.hstack((self.seed_H_background_flag, np.zeros(new_rows, dtype=bool)))
            else:
                self.seed_H = self.seed_H[:n_components, ...]
                self.seed_H_background_flag = self.seed_H_background_flag[:n_components]

    def set_custom_nnmf_init(self, state):
        self.custom_nnmf_init = state

    def set_seed_free_init(self, init: str):
        """Choose the NNMF start used when custom (seeded) init is off."""
        init = (init or 'random').strip().lower()
        if init not in SEED_FREE_INIT_METHODS:
            raise ValueError(
                f"Unsupported seed-free NNMF init '{init}'. Expected one of {SEED_FREE_INIT_METHODS}."
            )
        self.seed_free_init = init
        logger.info("Seed-free NNMF init updated to %s", self.seed_free_init)

    def set_unseeded_fill(self, method: str):
        """Choose how H spectra of components without a seed are filled (UNSEEDED_FILL_METHODS)."""
        method = (method or 'residual').strip().lower()
        if method not in UNSEEDED_FILL_METHODS:
            raise ValueError(
                f"Unsupported unseeded-component fill '{method}'. Expected one of {UNSEEDED_FILL_METHODS}."
            )
        self.unseeded_fill = method
        logger.info("Unseeded-component fill updated to %s", self.unseeded_fill)

    def set_nnmf_solver(self, solver: str):
        solver = (solver or 'mu').strip().lower()
        if solver not in {'cd', 'mu'}:
            raise ValueError(f"Unsupported NMF solver '{solver}'. Expected 'cd' or 'mu'.")
        self.nnmf_solver = solver
        logger.info("NNMF solver updated to %s", self.nnmf_solver)

    def set_nnmf_backend_preference(self, mode: str):
        mode = (mode or 'gpu').strip().lower()
        # 'auto' is a legacy alias from v0.9.3 and earlier. Map it to 'gpu' (legacy behavior)
        if mode == 'auto':
            mode = 'gpu'
        if mode not in {'cpu', 'gpu'}:
            raise ValueError(f"Unsupported NMF backend preference '{mode}'. Expected 'cpu' or 'gpu'.")
        self.nnmf_backend_preference = mode
        logger.info("NNMF backend preference updated to %s", self.nnmf_backend_preference)

    def set_nnmf_max_iter(self, max_iter: int):
        max_iter = max(1, int(max_iter))
        self.nnmf_max_iter = max_iter
        self.torch_nmf_max_iter = max_iter
        logger.info("NNMF max_iter updated to %s", self.nnmf_max_iter)

    def set_nnls_max_iter(self, max_iter: int):
        max_iter = max(1, int(max_iter))
        self.nnls_max_iter = max_iter
        self.torch_nnls_max_iter = max_iter
        logger.info("NNLS max_iter updated to %s", self.nnls_max_iter)

    def set_nnmf_tol(self, tol: float):
        """Set the relative-improvement tolerance for the PyTorch MU NMF solver.

        Smaller values run more iterations before declaring convergence;
        larger values stop sooner. Default 1e-4. Affects only the PyTorch
        backend; the scikit-learn NMF path uses its own internal tol.
        """
        tol = max(0.0, float(tol))
        self.torch_nmf_tol = tol
        logger.info("PyTorch MU NMF tolerance updated to %g", self.torch_nmf_tol)

    def set_nnls_tol(self, tol: float):
        """Set the relative-step tolerance for the PyTorch FISTA NNLS solver.

        Smaller values run more iterations per pixel chunk; larger values
        stop sooner. Default 1e-4. Affects only the PyTorch backend; the
        SciPy NNLS path has no tol parameter.
        """
        tol = max(0.0, float(tol))
        self.torch_nnls_tol = tol
        logger.info("PyTorch FISTA NNLS tolerance updated to %g", self.torch_nnls_tol)

    def set_nnmf_patience(self, patience: int):
        """Set the consecutive-below-tol patience count for MU early stopping."""
        patience = max(1, int(patience))
        self.torch_nmf_patience = patience
        logger.info("NNMF MU early-stopping patience updated to %s", self.torch_nmf_patience)

    def set_nnmf_use_compile(self, enabled: bool):
        """Toggle torch.compile() on the MU update body."""
        self.torch_nmf_use_compile = bool(enabled)
        logger.info("NNMF MU torch.compile %s.", "ENABLED" if self.torch_nmf_use_compile else "disabled")

    def set_w_seed_downsample_factor(self, factor: int):
        """Set the spatial downsample factor for NNLS/selective-score W-seed estimation.

        1 = no downsampling (full resolution, matches pre-v0.9.4 behaviour).
        2, 4, … = compute on a 1/factor^2 smaller image, then bilinear-upsample.
        """
        factor = max(1, int(factor))
        old = self.w_seed_downsample_factor
        self.w_seed_downsample_factor = factor
        if factor != old:
            # Invalidate any cached NNLS abundance results that were computed
            # at a different downsample factor.
            self._clear_nnls_abundance_cache()
        logger.info("W-seed downsample factor updated to %s.", factor)

    def _resolve_torch_nmf_device(self) -> str | None:
        """
        Resolve the PyTorch NMF device from the backend preference.
        Returns None when the torch backend should not be used at all
        (i.e., scikit-learn CD or sklearn MU on CPU is selected upstream).

        Behavior per preference:
          * 'cpu' -> None (caller falls back to scikit-learn CPU path).
          * 'gpu' (default) -> first available GPU in priority order
            CUDA > MPS > XPU > DirectML (``torch_devices``), with silent
            fallback to CPU torch when no GPU is detected. The environment
            variable ``HS_MOSAIC_TORCH_DEVICE`` can force a device.
        """
        if not self.prefer_torch_nmf:
            return None

        if self.nnmf_backend_preference == 'cpu':
            return None

        if not torch_nmf.torch_available():
            return None

        # GPU-preferred path: take the best accelerator in the priority chain
        # CUDA > MPS > XPU > DirectML (see torch_devices), then fall back to
        # CPU torch if none is detected. Every torch solve logs the device it
        # runs on, so users can verify in the log whether the GPU was used.
        accelerators = torch_devices.available_accelerators()
        if accelerators:
            return accelerators[0]
        logger.info(
            "NNMF backend is set to prefer GPU, but no GPU accelerator "
            "(CUDA / MPS / XPU / DirectML) is available. Falling back to CPU torch."
        )
        return 'cpu'

    def _run_torch_mu_nmf(
            self,
            data: np.ndarray,
            *,
            w_init: np.ndarray | None = None,
            h_init: np.ndarray | None = None,
            device: str | None = None,
    ) -> tuple[np.ndarray, np.ndarray, dict]:
        """
        Run multiplicative updates NMF using the PyTorch backend
        """
        device = device or self._resolve_torch_nmf_device()
        if device is None:
            raise RuntimeError("PyTorch NMF backend is not available.")
        logger.info("Running PyTorch MU-NMF on %s.", device)
        return torch_nmf.solve_nmf_multiplicative_updates(
            data,
            n_components=self._n_components,
            w_init=w_init,
            h_init=h_init,
            device=device,
            max_iter=self.torch_nmf_max_iter,
            tol=self.torch_nmf_tol,
            eps=getattr(self, "nnmf_epsilon", 1e-8),
            seed=0,
            patience=self.torch_nmf_patience,
            use_compile=self.torch_nmf_use_compile,
        )

    def _fit_nmf_backend(
            self,
            data: np.ndarray,
            *,
            init: str,
            w_init: np.ndarray | None = None,
            h_init: np.ndarray | None = None,
    ) -> tuple[np.ndarray, np.ndarray, dict]:
        """
        Fit NMF with the configured solver and backend preference.
        For MU, the torch backend is tried first when enabled.
        CD always uses the scikit-learn implementation.
        """
        data_f32 = np.asarray(data, dtype=np.float32)

        # Multiplicative-update NMF cannot escape exact zeros in the init: the
        # W *= ... and H *= ... rules multiply any zero entry by zero forever.
        # Lift custom inits to >= eps right at the solver boundary so zeros in
        # the analyzer's stored seed_W / seed_H stay valid input, but never
        # reach MU as exact zeros. CD does not have this issue and is left
        # untouched. The torch backend re-clamps internally; the lift here is
        # what protects the sklearn-MU custom-init path.
        if self.nnmf_solver == 'mu':
            eps = getattr(self, "nnmf_epsilon", 1e-8)
            if w_init is not None:
                w_init = np.maximum(np.asarray(w_init, dtype=np.float32), eps)
            if h_init is not None:
                h_init = np.maximum(np.asarray(h_init, dtype=np.float32), eps)

        torch_device = self._resolve_torch_nmf_device() if self.nnmf_solver == 'mu' else None
        if self.nnmf_solver == 'mu' and torch_device is not None:
            # Use the torch MU path when available; otherwise continue with sklearn below.
            try:
                fixed_W, fixed_H, info = self._run_torch_mu_nmf(
                    data_f32,
                    w_init=w_init,
                    h_init=h_init,
                    device=torch_device,
                )
                info = self._finalize_fit_info(info, data_f32)
                info["backend"] = f"torch-{torch_device}"
                info["solver"] = self.nnmf_solver
                return fixed_W, fixed_H, info
            except Exception as exc:
                if torch_nmf.import_error() is not None and not torch_nmf.torch_available():
                    logger.info("PyTorch NMF unavailable; using scikit-learn MU fallback. Reason: %s", torch_nmf.import_error())
                else:
                    logger.warning("PyTorch NMF failed; falling back to scikit-learn MU. Error: %s", exc)
        elif self.nnmf_solver == 'mu' and self.nnmf_backend_preference == 'cpu':
            logger.info("NNMF backend preference is CPU only; using scikit-learn MU backend.")
        # scikit-learn backend for CD and for the MU fallback path
        nnmf_model = NMF(
            n_components=self._n_components,
            init=init,
            random_state=0,
            max_iter=self.nnmf_max_iter,
            solver=self.nnmf_solver,
        )
        if init == 'custom':
            fixed_W = nnmf_model.fit_transform(
                data_f32,
                H=np.asarray(h_init, dtype=np.float32),
                W=np.asarray(w_init, dtype=np.float32),
            )
        else:
            fixed_W = nnmf_model.fit_transform(data_f32)
        fixed_H = nnmf_model.components_
        info = self._finalize_fit_info({
            "backend": "sklearn",
            "algorithm": f"{self.nnmf_solver}_nmf",
            "solver": self.nnmf_solver,
            "n_iter": int(nnmf_model.n_iter_),
            "max_iter": int(self.nnmf_max_iter),
            "final_error": float(getattr(nnmf_model, "reconstruction_err_", torch_nmf.reconstruction_error(data_f32, fixed_W, fixed_H))),
            "params": nnmf_model.get_params(),
        }, data_f32)
        return fixed_W, fixed_H, info

    @staticmethod
    def _column_seeded_mask(matrix: np.ndarray) -> np.ndarray:
        """Boolean per-column: True iff the column is a valid NMF seed,
        i.e. every entry is >= 0 and at least one entry is strictly > 0.
        Zeros inside a populated column are fine; any negative entry
        disqualifies that column."""
        arr = np.asarray(matrix)
        nonnegative = np.all(arr >= 0, axis=0)
        has_signal = np.any(arr > 0, axis=0)
        return nonnegative & has_signal

    @staticmethod
    def _all_columns_seeded(matrix: np.ndarray | None) -> bool:
        if matrix is None:
            return False
        return bool(np.all(MultivariateAnalyzer._column_seeded_mask(matrix)))

    def _seed_problem_report(self) -> tuple[list[str], list[str]]:
        """Why the current seeds cannot (or only badly) start a seeded NNMF.

        Returns ``(fatal, warnings)``. Fatal and aborting the run: a missing
        matrix, any non-finite entry (NaN/Inf — comparisons cannot see them,
        scikit-learn would return an all-NaN result and the torch backend
        would silently zero the seed), or any negative entry — NMF requires
        finite values >= 0 everywhere; zeros are always legal. Warnings do
        not abort: a component whose entire W column / H row is zero
        converges to an empty component under the multiplicative update
        (the run works, the component comes out blank).
        """
        fatal: list[str] = []
        seed_warnings: list[str] = []

        if self.seed_W is None:
            fatal.append('the W seed matrix is not set')
        else:
            W = np.asarray(self.seed_W)
            w_nonfinite = ~np.isfinite(W)
            for component in np.flatnonzero(np.any(w_nonfinite, axis=0)):
                fatal.append(
                    f'the W seed of component {component + 1} contains '
                    f'{int(np.count_nonzero(w_nonfinite[:, component]))} non-finite values (NaN/Inf)'
                )
            for component in np.flatnonzero(np.any(W < 0, axis=0)):
                fatal.append(
                    f'the W seed of component {component + 1} contains negative values '
                    f'(min {W[:, component].min():.4g})'
                )
            for component in np.flatnonzero(~np.any(W > 0, axis=0) & ~np.any(w_nonfinite, axis=0)):
                seed_warnings.append(
                    f'the W seed of component {component + 1} is all zeros; '
                    'the MU update keeps it at zero, so this component will come out empty'
                )

        if self.seed_H is None:
            fatal.append('the H seed matrix is not set')
        else:
            H = np.asarray(self.seed_H)
            h_nonfinite = ~np.isfinite(H)
            for component in np.flatnonzero(np.any(h_nonfinite, axis=1)):
                fatal.append(
                    f'the H seed of component {component + 1} contains '
                    f'{int(np.count_nonzero(h_nonfinite[component]))} non-finite values (NaN/Inf) '
                    '— re-extract that seed spectrum (does the seed ROI cover NaN pixels?)'
                )
            for component in np.flatnonzero(np.any(H < 0, axis=1)):
                fatal.append(
                    f'the H seed of component {component + 1} contains negative values '
                    f'(min {H[component].min():.4g}) — clip or re-extract that seed spectrum'
                )
            for component in np.flatnonzero(~np.any(H > 0, axis=1) & ~np.any(h_nonfinite, axis=1)):
                seed_warnings.append(
                    f'the H seed of component {component + 1} is all zeros; '
                    'the MU update keeps it at zero, so this component will come out empty'
                )
        return fatal, seed_warnings

    def _check_seeds_or_raise(self) -> None:
        """Validate the seed matrices before a seeded NNMF run.

        Logs non-fatal seed warnings and raises ``ValueError`` with every
        fatal problem, so the GUI's analysis-failed dialog names the exact
        component and cause instead of silently keeping the old result.
        """
        fatal, seed_warnings = self._seed_problem_report()
        for warning in seed_warnings:
            logger.warning('NNMF seed check: %s', warning)
        if fatal:
            message = 'NNMF aborted by the seed check: ' + '; '.join(fatal)
            logger.error(message)
            raise ValueError(message)

    @staticmethod
    def _has_seed_signal(spectrum: np.ndarray | None, eps: float = 1e-8) -> bool:
        if spectrum is None:
            return False
        arr = np.asarray(spectrum, dtype=float)
        if arr.size == 0:
            return False
        finite = np.isfinite(arr)
        if not np.any(finite):
            return False
        return np.any(np.abs(arr[finite]) > eps)

    def _component_prefers_subtracted_data(self, component_index: int, bgd: bool = False) -> bool:
        if bgd:
            return False
        info_list = self.get_sepctral_info_component(component_index)
        if not info_list:
            return True
        return any(bool(info.get('Use subtracted data', True)) for info in info_list)

    def _get_image_data_for_component(self, component_index: int, bgd: bool = False) -> np.ndarray:
        image_data, _ = self._get_image_data_and_source_key(component_index, bgd=bgd)
        return image_data

    def _get_image_data_and_source_key(self, component_index: int, bgd: bool = False) -> tuple[np.ndarray, str]:
        if not self._component_prefers_subtracted_data(component_index, bgd=bgd):
            logger.info('Component %s uses raw data for W seed estimation.', component_index)
            return self.data_2d, 'raw'
        if bgd:
            logger.info('Background component! Using raw data for W seed estimation.')
            return self.data_2d, 'raw'
        logger.info('Using subtracted data for W seed estimation from H.')
        return self.resonance_data_2d, 'subtracted'

    def _get_seed_basis(self, eps: float = 1e-8) -> tuple[np.ndarray, dict[int, int]]:
        if self.seed_H is None:
            return np.empty((self.raw_data_3d.shape[0], 0), dtype=np.float64), {}

        basis_columns = []
        component_to_basis = {}
        for component_index in range(self.seed_H.shape[0]):
            spectrum = self.seed_H[component_index]
            if not self._has_seed_signal(spectrum, eps=eps):
                continue
            prepared = self._prepare_fixed_h_component(spectrum, eps=eps)
            if prepared is None:
                continue
            component_to_basis[component_index] = len(basis_columns)
            basis_columns.append(prepared)

        if not basis_columns:
            return np.empty((self.raw_data_3d.shape[0], 0), dtype=np.float64), {}
        return np.column_stack(basis_columns), component_to_basis

    @staticmethod
    def _prepare_fixed_h_component(spectrum: np.ndarray, eps: float = 1e-8) -> np.ndarray | None:
        """
        Prepare a fixed-H component for direct NNLS without renormalizing its scale.

        This keeps the magnitude of the spectrum so a reference NNMF result can be
        reused as-is across slices while only W is updated.
        """
        arr = np.asarray(spectrum, dtype=np.float64)
        arr = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
        min_val = float(np.min(arr))
        if min_val < 0:
            arr = arr - min_val
        arr = np.maximum(arr, 0.0)
        if not np.any(arr > eps):
            return None
        return arr

    def has_complete_H_seed_set(self, spectra: np.ndarray | None = None, eps: float = 1e-8) -> bool:
        target = self.seed_H if spectra is None else np.asarray(spectra)
        if target is None or target.ndim != 2 or target.shape[0] < self._n_components:
            return False
        for component_index in range(self._n_components):
            if not self._has_seed_signal(target[component_index], eps=eps):
                return False
            if self._prepare_fixed_h_component(target[component_index], eps=eps) is None:
                return False
        return True

    @staticmethod
    def _project_target_strength(image_data: np.ndarray, prepared_target: np.ndarray) -> np.ndarray:
        working_data = np.asarray(image_data, dtype=np.float64)
        working_data = np.nan_to_num(working_data, nan=0.0, posinf=0.0, neginf=0.0)
        working_data = np.maximum(working_data, 0.0)
        return np.maximum(working_data @ prepared_target, 0.0)

    @staticmethod
    def _scale_w_seed_to_unity(w_seed: np.ndarray, eps: float = 1e-8) -> np.ndarray:
        working_seed = np.asarray(w_seed, dtype=np.float64)
        working_seed = np.nan_to_num(working_seed, nan=0.0, posinf=0.0, neginf=0.0)
        working_seed = np.maximum(working_seed, eps)
        seed_max = float(np.max(working_seed))
        if seed_max <= eps:
            return np.full_like(working_seed, eps, dtype=np.float64)
        return working_seed / seed_max

    @staticmethod
    def _make_nnls_cache_key(
            basis: np.ndarray,
            component_to_basis: dict[int, int],
            source_key: str,
            n_pixels: int,
            backend_name: str,
    ) -> tuple:
        basis_components = tuple(
            component for component, _ in sorted(component_to_basis.items(), key=lambda item: item[1])
        )
        basis_bytes = np.ascontiguousarray(basis, dtype=np.float64).view(np.uint8)
        basis_hash = hashlib.sha1(basis_bytes).hexdigest()
        return source_key, n_pixels, basis.shape, basis_components, basis_hash, backend_name

    def _nnls_backend_name(self) -> str:
        if self.prefer_torch_nnls and nnls_pytorch.torch_available():
            # Report which device class is being used so logs/cache keys are
            # unambiguous across CUDA / MPS / XPU / DirectML / CPU machines.
            return f"torch-{nnls_pytorch.default_device()}"
        return 'scipy-cpu'

    def _build_scipy_nnls_abundance_matrix(
            self,
            image_data: np.ndarray,
            basis: np.ndarray,
            eps: float,
    ) -> tuple[np.ndarray, dict]:
        """
        Solve a SciPy NNLS abundance fit for every active pixel.

        Each pixel spectrum is modeled as a non-negative linear combination of
        the seeded component spectra in `basis`. The result is an abundance
        matrix whose entry abundance[p, j] is the fitted coefficient of basis
        spectrum j at pixel p.

        SciPy solves this pixel by pixel. For each pixel spectrum x_p, it computes the
        non-negative abundance vector w_p from

            w_p = argmin_{w_p >= 0} ||x_p - w_p H||_2^2 .

        In the implementation, ``basis`` stores the seeded spectra as columns, so
        ``basis = H^T`` and SciPy is called on the equivalent problem

            w_p = argmin_{w_p >= 0} ||basis @ w_p - x_p||_2^2 .
        """
        working_data = np.asarray(image_data, dtype=np.float64)
        working_data = np.nan_to_num(working_data, nan=0.0, posinf=0.0, neginf=0.0)
        working_data = np.maximum(working_data, 0.0)

        abundance = np.zeros((working_data.shape[0], basis.shape[1]), dtype=np.float32)
        active_pixels = np.where(np.any(working_data > eps, axis=1))[0]
        logger.info(
            'Running SciPy NNLS abundance solve on %s active pixels with %s seed spectra.',
            active_pixels.size,
            basis.shape[1],
        )
        residual_sq = 0.0
        for loop_index, pixel_index in enumerate(active_pixels):
            if loop_index % 32 == 0:
                self._maybe_yield_to_ui()
            try:
                coeffs, _ = nnls(basis, working_data[pixel_index], maxiter=self.nnls_max_iter)
            except TypeError:
                coeffs, _ = nnls(basis, working_data[pixel_index])
            coeffs = np.maximum(coeffs, 0.0)
            abundance[pixel_index] = coeffs
            residual = working_data[pixel_index] - (basis @ coeffs)
            residual_sq += float(np.dot(residual, residual))
        info = {
            "algorithm": "scipy_nnls",
            "backend": "scipy-cpu",
            "n_pixels": int(working_data.shape[0]),
            "active_pixels": int(active_pixels.size),
            "n_components": int(basis.shape[1]),
            "tol": None,
            "n_iter": None,
            "max_iter": int(self.nnls_max_iter),
            "final_error": float(residual_sq ** 0.5),
        }
        self._maybe_yield_to_ui()
        return abundance, self._finalize_fit_info(info, working_data)

    def build_nnls_abundance_matrix(
            self,
            image_data: np.ndarray,
            basis: np.ndarray,
            eps: float,
            source_key: str,
    ) -> tuple[np.ndarray, dict]:
        """
        Solve the fixed-H NNMF subproblem for W via a non-negative least-squares formulation.

        With the hyperspectral data matrix X and seeded spectra H kept fixed, we estimate
        the non-negative abundance matrix W by solving

            W = argmin_{W >= 0} ||X - W H||_F^2 .

        This method is the general NNLS entry point for that solve. Depending on the
        number of seeded spectra and the available backend, it either

        - uses the closed-form one-component solution,
        - solves the NNLS problem with SciPy, or
        - uses the optional PyTorch/CUDA NNLS backend.

        For each pixel spectrum x_p, the corresponding abundance vector w_p is obtained from

            w_p = argmin_{w_p >= 0} ||x_p - w_p H||_2^2 .

        In the implementation, ``basis`` stores the seed spectra as columns, so
        ``basis = H^T`` and the backend solves the equivalent form

            w_p = argmin_{w_p >= 0} ||basis @ w_p - x_p||_2^2 .
        """
        if basis.shape[1] == 1:
            working_data = np.asarray(image_data, dtype=np.float64)
            working_data = np.nan_to_num(working_data, nan=0.0, posinf=0.0, neginf=0.0)
            working_data = np.maximum(working_data, 0.0)
            denom = float(np.dot(basis[:, 0], basis[:, 0])) + eps
            abundance = np.zeros((working_data.shape[0], 1), dtype=np.float32)
            abundance[:, 0] = np.maximum((working_data @ basis[:, 0]) / denom, 0.0).astype(np.float32)
            residual = working_data - abundance[:, [0]] @ basis[:, [0]].T
            info = {
                "algorithm": "closed_form_nnls",
                "backend": "closed-form",
                "n_pixels": int(working_data.shape[0]),
                "n_components": 1,
                "tol": None,
                "n_iter": 1,
                "final_error": float(np.linalg.norm(residual, ord="fro")),
            }
            return abundance, self._finalize_fit_info(info, working_data)

        if self.prefer_torch_nnls and nnls_pytorch.torch_available():
            # Pick the best available device; nnls_pytorch.default_device()
            # already implements the CUDA > MPS > XPU > DirectML > CPU
            # priority. The torch path is used on GPU-less machines too:
            # the batched FISTA solve on torch-CPU is ~40x faster than the
            # per-pixel SciPy loop below with identical results, so SciPy is
            # only the fallback when PyTorch is not installed (or failed).
            torch_device = nnls_pytorch.default_device()
            backend_label = f"torch-{torch_device}"
            try:
                logger.info('Using PyTorch %s NNLS solver for %s data.', torch_device.upper(), source_key)
                abundance, info = nnls_pytorch.solve_batched_nnls_projected_gradient(
                    image_data,
                    basis,
                    device=torch_device,
                    max_iter=self.nnls_max_iter,
                    tol=self.torch_nnls_tol,
                    eps=eps,
                    chunk_size=self.torch_nnls_chunk_size,
                    progress_callback=self._maybe_yield_to_ui,
                )
                info = self._finalize_fit_info(info, image_data)
                info["backend"] = backend_label
                return np.maximum(abundance, 0.0).astype(np.float32, copy=False), info
            except Exception as exc:
                logger.warning('PyTorch %s NNLS solver failed; falling back to SciPy NNLS. Error: %s', torch_device.upper(), exc)

        if self.prefer_torch_nnls and not nnls_pytorch.torch_available() and nnls_pytorch.import_error() is not None:
            logger.debug('PyTorch import unavailable: %s', nnls_pytorch.import_error())

        return self._build_scipy_nnls_abundance_matrix(image_data, basis, eps)

    def _get_cached_nnls_abundance_matrix(
            self,
            image_data: np.ndarray,
            basis: np.ndarray,
            component_to_basis: dict[int, int],
            eps: float,
            source_key: str,
    ) -> np.ndarray:
        backend_name = self._nnls_backend_name()
        cache_key = self._make_nnls_cache_key(
            basis,
            component_to_basis,
            source_key,
            image_data.shape[0],
            backend_name,
        )
        cached = self._nnls_abundance_cache.get(cache_key)
        if cached is not None and cached.shape == (image_data.shape[0], basis.shape[1]):
            logger.info('Reusing cached NNLS abundance matrix for %s data (%s).', source_key, backend_name)
            if self.last_nnls_info is not None:
                self.last_nnls_info = dict(self.last_nnls_info)
                self.last_nnls_info["source"] = source_key
                self.last_nnls_info["cache_hit"] = True
            return cached

        abundance, info = self.build_nnls_abundance_matrix(image_data, basis, eps, source_key)
        info = self._annotate_H_seed_scale_info(info)
        info["source"] = source_key
        info["cache_hit"] = False
        self.last_nnls_info = info
        self._nnls_abundance_cache[cache_key] = abundance
        return abundance

    def _maybe_downsample_for_w_seed(self, image_data: np.ndarray) -> tuple[np.ndarray, tuple[int, int] | None]:
        """If ``self.w_seed_downsample_factor > 1``, return a spatially
        downsampled copy of ``image_data`` (shape (n_pixels, n_bands))
        together with the small spatial shape for later upsampling.

        Returns (small_image_data, small_shape). small_shape is None if
        no downsampling is applied; callers must skip upsampling in that case.

        Uses a fast block-mean reshape (rows are cropped to the nearest
        multiple of factor if necessary, which loses at most ``factor-1``
        rows/cols at the right/bottom edge). Faster than calling
        ``scipy.ndimage.zoom`` because it is implemented as a single
        contiguous reshape + reduction in NumPy C code.
        """
        factor = int(self.w_seed_downsample_factor)
        if factor <= 1 or self.raw_data_3d is None:
            return image_data, None

        n_pixels, n_bands = image_data.shape
        rows, cols = int(self.raw_data_3d.shape[1]), int(self.raw_data_3d.shape[2])
        if n_pixels != rows * cols:
            # Unexpected shape (e.g. tile-stitched data with extra masking);
            # silently skip the optimisation so correctness is preserved.
            logger.debug(
                "W-seed downsample skipped: n_pixels=%s does not match rows*cols=%s.",
                n_pixels, rows * cols,
            )
            return image_data, None

        new_rows = (rows // factor) * factor
        new_cols = (cols // factor) * factor
        if new_rows < factor or new_cols < factor:
            # Image too small to downsample at this factor; skip.
            return image_data, None

        # (n_pixels, n_bands) -> (rows, cols, n_bands) -> block-mean -> (rs, cs, n_bands)
        image_3d = image_data.reshape(rows, cols, n_bands)
        if new_rows != rows or new_cols != cols:
            image_3d = image_3d[:new_rows, :new_cols]
        small_rows = new_rows // factor
        small_cols = new_cols // factor
        # Reshape into (small_rows, factor, small_cols, factor, n_bands) and mean over
        # the two factor axes. This is the canonical fast block-reduce in NumPy.
        image_3d_small = image_3d.reshape(small_rows, factor, small_cols, factor, n_bands).mean(axis=(1, 3))
        logger.info(
            "W-seed downsample: %dx%d -> %dx%d (factor=%s, %dx fewer pixels).",
            rows, cols, small_rows, small_cols, factor,
            (rows * cols) // max(small_rows * small_cols, 1),
        )
        return (
            np.ascontiguousarray(image_3d_small.reshape(-1, n_bands), dtype=image_data.dtype),
            (small_rows, small_cols),
        )

    def _upsample_w_column(self, w_col_small: np.ndarray, small_shape: tuple[int, int]) -> np.ndarray:
        """Bilinear-upsample a small W column back to the original spatial
        shape. ``w_col_small`` is shape (small_rows*small_cols,), ``small_shape``
        is (small_rows, small_cols). Returns a (rows*cols,) array."""
        rows, cols = int(self.raw_data_3d.shape[1]), int(self.raw_data_3d.shape[2])
        small_rows, small_cols = small_shape
        w_2d_small = w_col_small.reshape(small_rows, small_cols)
        # linearly upscale
        w_2d = ndi_zoom(
            w_2d_small,
            (rows / max(small_rows, 1), cols / max(small_cols, 1)),
            order=1, prefilter=False,
        )
        # zoom can be off-by-one on rounding; crop/pad to exact (rows, cols).
        if w_2d.shape != (rows, cols):
            out = np.zeros((rows, cols), dtype=w_2d.dtype)
            r = min(w_2d.shape[0], rows)
            c = min(w_2d.shape[1], cols)
            out[:r, :c] = w_2d[:r, :c]
            w_2d = out
        return np.ascontiguousarray(w_2d.reshape(-1))

    def _estimate_selective_score_map(
            self,
            image_data: np.ndarray,
            component_index: int,
            prepared_target: np.ndarray,
            eps: float
    ) -> np.ndarray:
        """
        Estimate a positive score map for component i from its prepared seed spectrum by projection of the spectrum.

        For each pixel, compute the non-negative projection onto the prepared target
        spectrum. If competing seeded spectra exist, down-weight that projection by a
        selectivity factor so pixels that also match other components receive a lower
        score.

        Returned score:
            score = target_strength * target_strength / (target_strength + competitor_strength + eps)

        This is used as the W seed in `selective_score` mode.
        """
        # Optionally compute on a spatially-downsampled copy of image_data,
        # then bilinear-upsample the resulting W column back.
        image_data, small_shape = self._maybe_downsample_for_w_seed(image_data)

        working_data = np.asarray(image_data, dtype=np.float64)
        working_data = np.nan_to_num(working_data, nan=0.0, posinf=0.0, neginf=0.0)
        working_data = np.maximum(working_data, 0.0)
        basis, component_to_basis = self._get_seed_basis(eps=eps)
        target_strength = np.maximum(working_data @ prepared_target, 0.0)

        if basis.shape[1] <= 1 or component_index not in component_to_basis:
            logger.info('Selective score map for component %s falls back to target projection (no competitors).',
                        component_index)
            score_map = np.maximum(target_strength, eps)
        else:
            target_basis_index = component_to_basis[component_index]
            competitor_indices = [idx for idx in range(basis.shape[1]) if idx != target_basis_index]
            competitor_strength = np.max(working_data @ basis[:, competitor_indices], axis=1)
            selectivity = target_strength / (target_strength + competitor_strength + eps)
            score_map = target_strength * selectivity
            score_map = np.maximum(score_map, eps)

        if small_shape is not None:
            # upsample a potential downsampled score map to the initial data shape
            score_map = self._upsample_w_column(score_map, small_shape)
        return score_map

    def _estimate_nnls_abundance_map(
            self,
            image_data: np.ndarray,
            component_index: int,
            prepared_target: np.ndarray,
            eps: float,
            source_key: str,
            normalize_w_seed: bool = True,
    ) -> np.ndarray:
        basis, component_to_basis = self._get_seed_basis(eps=eps)
        if component_index not in component_to_basis:
            logger.info('NNLS abundance map for component %s falls back to target projection (target basis missing).',
                        component_index)
            w_map = np.maximum(self._project_target_strength(image_data, prepared_target), eps)
            return self._scale_w_seed_to_unity(w_map, eps=eps) if normalize_w_seed else w_map

        target_basis_index = component_to_basis[component_index]

        # Optionally compute the NNLS abundance on a spatially-downsampled copy
        # of the data, then bilinear-upsample. The factor is appended to the
        # source key so the abundance cache differentiates downsampled vs full
        # entries. Switching the factor invalidates stale cache entries.
        ds_image_data, small_shape = self._maybe_downsample_for_w_seed(image_data)
        if small_shape is not None:
            ds_source_key = f"{source_key}_ds{int(self.w_seed_downsample_factor)}"
        else:
            ds_source_key = source_key

        abundance = self._get_cached_nnls_abundance_matrix(
            ds_image_data,
            basis,
            component_to_basis,
            eps,
            ds_source_key,
        )
        w_map = np.maximum(abundance[:, target_basis_index], eps)
        if small_shape is not None:
            w_map = self._upsample_w_column(w_map, small_shape)
        return self._scale_w_seed_to_unity(w_map, eps=eps) if normalize_w_seed else w_map

    def solve_fixed_H_nnls(
            self,
            H_matrix: np.ndarray | None = None,
            *,
            use_processed_data: bool = True,
            source_key: str | None = None,
            eps: float = 1e-8,
    ) -> dict:
        """
        Solve only W with fixed spectra H via NNLS and store the result as the current outcome.

        This is the fixed-H subproblem

            W = argmin_{W >= 0} ||X - W H||_F^2

        using either the provided `H_matrix` or the current `seed_H`.
        """
        target_H = self.seed_H if H_matrix is None else np.asarray(H_matrix, dtype=np.float64)
        if target_H is None or target_H.ndim != 2 or target_H.shape[0] < self._n_components:
            raise ValueError("A complete H matrix is required for fixed-H NNLS.")

        fixed_h_rows = []
        for component_index in range(self._n_components):
            prepared = self._prepare_fixed_h_component(target_H[component_index], eps=eps)
            if prepared is None:
                raise ValueError(f"Component {component_index} has no usable fixed-H spectrum for NNLS.")
            fixed_h_rows.append(prepared)

        fixed_h = np.vstack(fixed_h_rows).astype(np.float32, copy=False)
        use_subtracted = bool(use_processed_data and self.resonance_data_2d is not None)
        image_data = self.resonance_data_2d if use_subtracted else self.data_2d
        resolved_source_key = source_key or ("fixed-h-subtracted" if use_subtracted else "fixed-h-raw")
        abundance, info = self.build_nnls_abundance_matrix(image_data, fixed_h.T.astype(np.float64, copy=False), eps,
                                                           resolved_source_key)

        self.fixed_W = np.asarray(abundance, dtype=np.float32)
        self.fixed_H = fixed_h
        self.fixed_W_2D = self.reshape_2d_3d_mv_data(self.fixed_W)
        info = self._annotate_H_seed_scale_info(info) if H_matrix is None else dict(info)
        info["algorithm"] = "fixed_h_nnls"
        info["source"] = resolved_source_key
        info["use_processed_data"] = use_subtracted
        self.last_nnls_info = dict(info)
        logger.info("Fixed-H NNLS outcome: backend=%s, source=%s", info["backend"], info["source"])
        return info

    @staticmethod
    def _cube_to_pixel_matrix(cube: np.ndarray, dtype=None) -> np.ndarray:
        """
        Reorder a (bands, y, x) cube into the (pixels, bands) matrix the solvers
        work on, as a **C-contiguous** array.

        Why the layout matters: ``np.moveaxis(cube, 0, -1).reshape(-1, bands)``
        returns the same numbers without copying, but as a column-major
        (Fortran-ordered) view, strides ``(4, 4 * n_pixels)``. NumPy/BLAS and
        scikit-learn do not mind, and CUDA tolerates it, but the CPU build of
        PyTorch hits massive performance penalty for ``X @ H.T`` on such a matrix:
        measured 6.9 s instead of 11 ms per product for 1024x1024x32 (about
        600x slower), which made every torch-CPU NNMF iteration take seconds.
        The DirectML backend also has to reorder the array on every upload.

        The transposing copy itself is done with PyTorch, whose blocked and
        multi-threaded transpose kernel needs ~0.1 s for 1024x1024x32; NumPy's
        strided copy needs ~3 s for the same array on this platform however it
        is blocked. Without PyTorch the layout is irrelevant to every consumer
        (BLAS, scikit-learn and SciPy accept either), so the zero-copy view is
        returned as before and no time is spent at all.
        """
        cube = np.asarray(cube)
        if cube.ndim != 3:
            raise ValueError(f"Expected a (bands, y, x) cube, got shape {cube.shape}.")
        n_bands = int(cube.shape[0])
        flat = np.ascontiguousarray(cube).reshape(n_bands, -1)  # view for C-ordered cubes
        if dtype is not None and flat.dtype != np.dtype(dtype):
            flat = flat.astype(dtype)
        transposed_view = flat.T  # (pixels, bands), Fortran-ordered, no copy
        if not torch_devices.torch_available():
            return transposed_view
        try:
            torch = torch_devices.torch
            matrix = torch.from_numpy(flat).t().contiguous().numpy()
        except Exception as exc:  # e.g. a dtype torch cannot wrap (uint16 on older builds)
            logger.debug("torch transpose of the data cube failed (%s); using the strided view.", exc)
            return transposed_view
        return matrix

    def standardize_and_reshape_data(self):
        """
        Perform  standardization on the (3D) imaging data for mean and standard deviation.
        Sets the mean value of each frame to 0 and the std to unity as required by many algorithms (e.g. PCA)
        """
        # Reshape the 3D hyperspectral array to a 2D array where the spatial info
        # is stored along the first axis and spectral info along the last...

        # Important: Spectral slices must always be in the last axis... This is contrary to what normal HS tiff files
        # are ordered. The helper moves the axes, flattens the spatial axes and returns a C-contiguous float32
        # matrix (the memory layout is performance-critical for the PyTorch CPU backend, see the helper).
        self.data_2d = self._cube_to_pixel_matrix(self.raw_data_3d, dtype=np.float32)
        self.resonance_data_2d = self.data_2d
        logger.info(f'{self.data_2d.shape = }')
        # Standardize each image slice (each frame taken at a specific wavenumber)
        # to zero mean and unit standard deviation, vectorized over the frames:
        # with the row-major (pixels, bands) layout a per-frame loop would read
        # every column with a stride of n_bands, several times slower than the
        # axis-0 reductions below
        frame_mean = np.nanmean(self.data_2d, axis=0, keepdims=True)
        centered = self.data_2d - frame_mean
        frame_std = np.std(centered, axis=0, keepdims=True)
        self.pca_data_std = centered / frame_std
        self.prepared = True

    def start_analysis(self):
        if self.analysis_method == 'PCA':
            logger.info('Starting PCA')
            self.PCA()
        elif self.analysis_method == 'NNMF':
            logger.info('Starting NNMF')
            logger.info(f'{self.custom_nnmf_init = }')
            if self.custom_nnmf_init:
                self.NNMF(skip_seed_fining=True)
            else:
                self.seedFreeNNMF()

    def PCA(self):
        pca = PCA()
        nans = np.isnan(self.pca_data_std).any(axis=0)  # Check for NaN values along columns
        nan_cols = np.where(nans)[0]  # Get the indices of columns containing NaN values

        if nan_cols.size > 0:
            logger.info("PCA: NaN values in standardized data matrix in columns {}!".format(nan_cols))
            # Remove columns containing NaN values
            pca_data_cleared = self.pca_data_std[:, ~nans]

            # Update other relevant attributes if needed
            # self.wavenumber_cleared = np.delete(self.wavenumber_range, nan_cols)

            logger.info("PCA: Data matrix cleared of columns with NaN values. Ready for PCA analysis!")
        else:
            pca_data_cleared = self.pca_data_std
            logger.info("PCA: No NaN values found in the data matrix.")

        self.pca_X = pca.fit_transform(pca_data_cleared)  # data in subroom with reduced dimension
        logger.info(f'PCA finished with {pca.get_params()}')
        self.pca_X = np.ascontiguousarray(self.pca_X)
        self.PCs = pca.components_
        # remove negative values from the PCA data by adding the inverse of the minimum to each column
        for i, _ in enumerate(self.pca_X[0, :]):
            pca_min = np.min(self.pca_X[:, i])
            if pca_min < 0:
                self.pca_X[:, i] = np.subtract(self.pca_X[:, i], pca_min)
        self.pca_X = self.pca_X * self.normalization_constant(self.pca_X)
        # TODO save all PCA components to update the result view whenever a change of _n_components is traced
        self.pca_2DX = self.reshape_2d_3d_mv_data(self.pca_X)[0:self._n_components, ...]
        logger.info(f"PCA: reshaped data has shape {self.pca_2DX.shape}")
        self.pca_ready = True

    def _seed_free_random_backend(self) -> str:
        """Which backend's random start a seed-free random run uses: the one that will fit it."""
        if self.nnmf_solver == 'mu' and self._resolve_torch_nmf_device() is not None:
            return 'torch'
        return 'sklearn'

    def build_seed_free_start(self, init: str | None = None,
                              random_backend: str | None = None) -> tuple[np.ndarray, np.ndarray]:
        """The (W0, H0) start a seed-free NNMF run begins from, for the current data and settings.

        W0 is (pixels, k), H0 is (k, bands). The result is cached (keyed on the
        init, the random backend, k and the data), so the seed window shown
        before a run and the run itself use the very same matrices without
        computing the SVD twice. Treat the returned arrays as read-only.
        Raises ValueError for an NNDSVD init with more components than channels.
        """
        if self.data_2d is None:
            raise RuntimeError("No data loaded; cannot build a seed-free NNMF start.")
        init = (init or self.seed_free_init or 'random').strip().lower()
        if init not in SEED_FREE_INIT_METHODS:
            raise ValueError(f"Unsupported seed-free NNMF init '{init}'. Expected one of {SEED_FREE_INIT_METHODS}.")
        if init in SVD_INIT_METHODS:
            random_backend = None
        elif random_backend is None:
            random_backend = self._seed_free_random_backend()
        key = (init, random_backend, int(self._n_components), tuple(self.data_2d.shape), id(self.data_2d))
        cached = self._seed_free_start
        if cached is not None and cached["key"] == key:
            return cached["W"], cached["H"]
        if init in SVD_INIT_METHODS:
            w0, h0 = compute_svd_nmf_init(self.data_2d, self._n_components, init, random_state=0)
        else:
            w0, h0 = compute_random_nmf_init(self.data_2d, self._n_components, random_backend, random_state=0)
        self._seed_free_start = {"key": key, "init": init, "random_backend": random_backend, "W": w0, "H": h0}
        logger.info("Built seed-free NNMF start: init=%s%s, W0=%s, H0=%s", init,
                    f" ({random_backend} random)" if random_backend else "", w0.shape, h0.shape)
        return w0, h0

    def get_seed_free_start(self) -> dict | None:
        """The last built seed-free start: {'init', 'random_backend', 'W', 'H'}, or None."""
        cached = self._seed_free_start
        if cached is None:
            return None
        return {name: cached[name] for name in ("init", "random_backend", "W", "H")}

    def _publish_seed_free_start(self, init: str, random_backend: str | None,
                                 w0: np.ndarray, h0: np.ndarray) -> None:
        self.last_seed_free_start = {"init": init, "random_backend": random_backend, "W": w0, "H": h0}
        callback = self.seed_free_start_callback
        if callback is None:
            return
        try:
            callback(self.last_seed_free_start)
        except Exception:
            logger.debug("Seed-free start callback failed.", exc_info=True)

    def seedFreeNNMF(self, init: str | None = None) -> None:
        """NNMF without user seeds, started from ``init`` (default: ``self.seed_free_init``).

        Callers on the analysis thread pass the init they captured at the start
        of the run, so a GUI change of ``seed_free_init`` during the run cannot
        reach a fit halfway through a series.

        'random' runs exactly as before: the backend draws its own random start
        (``init='random'``), including the scikit-learn fallback when the torch
        solver fails. The start is rebuilt only to show it (same generator,
        same seed). The NNDSVD variants are computed once (cached, see
        build_seed_free_start) and passed to the solver as a custom init, so
        both backends start from the same matrices.
        """
        init = (init or self.seed_free_init or 'random').strip().lower()
        if init not in SEED_FREE_INIT_METHODS:
            init = 'random'
        logger.info(f'{self.data_2d.shape =}, seed-free init={init}')
        self.clear_H_seed_scale_reference()
        self.last_seed_free_start = None
        if init == 'nndsvd' and self.nnmf_solver == 'mu':
            logger.warning(
                "NNDSVD init with the multiplicative-update solver: the exact zeros of the "
                "NNDSVD start are only lifted to eps and are released slowly by MU, so the "
                "result stays sparse and close to its start; raise the iteration limit or "
                "use the cd solver for a less start-bound fit."
            )
        if init == 'random':
            predicted_backend = self._seed_free_random_backend()
            w0, h0 = self.build_seed_free_start(init, random_backend=predicted_backend)
            self._publish_seed_free_start(init, predicted_backend, w0, h0)
            self.fixed_W, self.fixed_H, fit_info = self._fit_nmf_backend(self.data_2d, init='random')
            used_backend = 'sklearn' if fit_info.get("backend") == "sklearn" else 'torch'
            if used_backend != predicted_backend:
                # the torch solver failed and scikit-learn drew its own start
                w0, h0 = self.build_seed_free_start(init, random_backend=used_backend)
                self._publish_seed_free_start(init, used_backend, w0, h0)
        else:
            w_init, h_init = self.build_seed_free_start(init)
            self._publish_seed_free_start(init, None, w_init, h_init)
            # Copies: scikit-learn's CD solver updates a custom W in place, and the
            # cached start must stay the start (the seed window shows it).
            self.fixed_W, self.fixed_H, fit_info = self._fit_nmf_backend(
                self.data_2d, init='custom', w_init=w_init.copy(), h_init=h_init.copy(),
            )
        self.last_nnmf_info = dict(fit_info)
        self.last_nnmf_info["mode"] = f"{init}_nnmf"
        self.last_nnmf_info["init"] = init
        self.fixed_W_2D = self.reshape_2d_3d_mv_data(self.fixed_W)

        logger.info("Seed-free NNMF (%s init) outcome:", init)
        logger.info("Backend: %s", fit_info.get("backend"))
        logger.info("#Iter: %s", fit_info.get("n_iter"))
        if fit_info.get("backend") == "sklearn":
            logger.info("Parameter: \n %s", fit_info.get("params"))
        else:
            logger.info("Torch info: %s", fit_info)

    def reset_seeds(self):
        self.seed_H = np.zeros((self._n_components, self.raw_data_3d.shape[0]))
        self.clear_H_seed_scale_reference()
        self.seed_H_background_flag = np.zeros(self._n_components, dtype=bool)
        self.seed_W = np.zeros((self.data_2d.shape[0], self._n_components))
        self._clear_nnls_abundance_cache()
        self.unseeded_fill_log = {}

    def set_H_seed(self, component: int, spectrum: np.array, flag_background:bool=False) -> None:
        if self.seed_H is None:
            # instantiate placeholder
            self.seed_H = np.zeros((self._n_components, self.raw_data_3d.shape[0]))
            self.seed_H_background_flag = np.zeros(self._n_components, dtype=bool)
        if spectrum.shape[0] == self.raw_data_3d.shape[0]:
            self.seed_H[component] = spectrum
            self.seed_H_background_flag[component] = flag_background
            # a user seed replaces any automatic fill of this row
            self.unseeded_fill_log.pop(int(component), None)
        else:
            raise ShapeError(self.raw_data_3d.shape[0], spectrum.shape)

        self._W_prepared = False
        self.clear_H_seed_scale_reference()
        self._clear_nnls_abundance_cache()


    def set_W_seed_mode(self, mode: str):
        aliases = {
            'H weights': 'h_weighted',
            'H-weighted average': 'h_weighted',
            'None': 'average',
            'Average image': 'average',
            'Empty': 'empty',
            'Homogeneous (empty)': 'empty',
            'Selective score map': 'selective_score',
            'NNLS abundance map': 'nnls',
            'NNLS abundance map (recommended)': 'nnls',
        }
        canonical_mode = aliases.get(mode, mode)
        self.w_seed_mode = canonical_mode
        self.full_W_seed = canonical_mode == 'empty'
        self.avg_W_seed = canonical_mode == 'average'
        self.H_weighted_W_seed = canonical_mode == 'h_weighted'
        self._W_prepared = False
        logger.info(
            'W seed mode updated: %s (canonical=%s, avg=%s, h_weighted=%s, empty=%s)',
            mode,
            canonical_mode,
            self.avg_W_seed,
            self.H_weighted_W_seed,
            self.full_W_seed,
        )

    def set_W_seed_matrix(self, W: np.ndarray):
        # check if W has the correct shape
        self._W_prepared = False
        if W.shape[1] != self._n_components:
            raise ShapeError(self._n_components, W.shape[1])
        if W.shape[0] != self.data_2d.shape[0]:
            raise ShapeError(self.data_2d.shape[0], W.shape[0])
        self.seed_W = W
        # A column is "prepared" once it carries any signal; exact zeros inside an
        # otherwise populated column are legal for NMF (constraint is >= 0).
        self._W_prepared = self._all_columns_seeded(self.seed_W)
        logger.info(f'Set W seed matrix, prepared={self._W_prepared}')

    def create_background_component_from_reference(
            self,
            ref_2d: np.ndarray,
            background_component: int,
            radius_px: int,
            smooth_sigma: float = 10.0,
            downsample: int = 1,
            eps: float = 1e-6,
            write_into_seeds: bool = True
    ) -> tuple[np.ndarray, np.ndarray]:
        """
        Create a *new* background component from a reference image

        W_bg = rolling_ball(W_signal_image)
        H_bg = weighted mean spectrum (raw data) with weights=W_bg

        Returns
        -------
        W_bg : (n_pixels,) float32
        H_bg : (n_bands,) float32
        """

        # optional downsample for speed
        ds = max(int(downsample), 1)
        ny, nx = ref_2d.shape
        if ds > 1:
            ref_ds = ref_2d[::ds, ::ds]
            rad_ds = max(int(radius_px // ds), 1)
            bg_ds = rolling_ball(ref_ds, radius=rad_ds).astype(np.float32)
            bg = np.repeat(np.repeat(bg_ds, ds, axis=0), ds, axis=1)[:ny, :nx]
        else:
            bg = rolling_ball(ref_2d, radius=int(radius_px)).astype(np.float32)

        W_bg = np.maximum(bg.reshape(-1), eps).astype(np.float32)

        # smoothen the W_bg spatially
        W_bg_3d = W_bg.reshape(self.raw_data_3d.shape[1], self.raw_data_3d.shape[2])
        W_bg_3d = gaussian_filter(W_bg_3d, sigma=smooth_sigma).astype(np.float32)
        W_bg = W_bg_3d.reshape(-1)

        # --- background spectrum from RAW data (more stable than subtracted) ---
        H_bg = np.average(self.data_2d.astype(np.float32), axis=0, weights=W_bg)
        if smooth_sigma and smooth_sigma > 0:
            H_bg = gaussian_filter1d(H_bg, smooth_sigma).astype(np.float32)

        # add small epsilon to avoid zeros
        H_bg = np.maximum(H_bg, eps).astype(np.float32)

        if write_into_seeds:
            # write into seeds (+ mark background)
            if self.seed_H is None or self.seed_W is None:
                self.reset_seeds()

            # Unit-normalize the background W so it matches the [eps, 1] scale of
            # the H-derived W columns. The raw rolling-ball map is on the image
            # count scale and would otherwise dominate the seed_W initialization.
            self.seed_W[:, background_component] = self._scale_w_seed_to_unity(W_bg)
            self.set_H_seed(background_component, H_bg, flag_background=True)

        return W_bg, H_bg

    def _estimate_residual_H_seed(self, component_index: int, bgd: bool = False) -> np.ndarray | None:
        eps = getattr(self, "nnmf_epsilon", 1e-8)
        image_data = self._get_image_data_for_component(component_index, bgd=bgd)
        if image_data is None or image_data.size == 0:
            return None

        # Reuse the W-seed spatial downsampling to speed up the residual NNLS
        # below on large full-frame data. The residual seed is a spectrum (the
        # spatial axis is collapsed by the top-k averaging), so no upsampling
        # is needed and block-mean preserves the spectral axis.
        image_data, small_shape = self._maybe_downsample_for_w_seed(image_data)
        downsampled = small_shape is not None

        working_data = np.asarray(image_data, dtype=np.float64)
        working_data = np.nan_to_num(working_data, nan=0.0, posinf=0.0, neginf=0.0)
        working_data = np.maximum(working_data, 0.0)

        basis_columns = []
        if self.seed_H is not None:
            for seed_index in range(min(self.seed_H.shape[0], self._n_components)):
                if seed_index == component_index:
                    continue
                prepared = self._prepare_fixed_h_component(self.seed_H[seed_index], eps=eps)
                if prepared is not None:
                    basis_columns.append(prepared)

        residual = working_data
        if basis_columns:
            basis = np.column_stack(basis_columns).astype(np.float64, copy=False)
            abundance, _ = self.build_nnls_abundance_matrix(working_data, basis, eps, f'missing-h-{component_index}')
            residual = np.maximum(
                working_data - np.asarray(abundance, dtype=np.float64) @ basis.T,
                0.0,
            )

        residual_strength = np.linalg.norm(residual, axis=1)
        active_pixels = np.flatnonzero(residual_strength > eps)
        if active_pixels.size == 0:
            return None

        top_k = min(16, active_pixels.size)
        if active_pixels.size > top_k:
            top_indices = active_pixels[np.argpartition(residual_strength[active_pixels], -top_k)[-top_k:]]
        else:
            top_indices = active_pixels

        candidate_spectra = residual[top_indices]
        row_scale = np.max(candidate_spectra, axis=1)
        valid_rows = row_scale > eps
        if not np.any(valid_rows):
            return None

        candidate_spectra = candidate_spectra[valid_rows] / row_scale[valid_rows, None]
        candidate = np.mean(candidate_spectra, axis=0)
        candidate = gaussian_filter1d(candidate, 5)
        candidate = np.maximum(candidate, eps)
        reference_scale = self._get_reference_H_seed_scale(
            exclude_component=component_index,
            # top_indices index the (possibly downsampled) pixel array, but
            # _get_reference_H_seed_scale indexes full-res self.data_2d — so
            # only pass them when no downsampling was applied. (This fallback
            # only fires when there are no other seeds; unlikely for residual fallback)
            fallback_pixels=None if downsampled else top_indices,
            eps=eps,
        )
        candidate = candidate * reference_scale / max(float(np.mean(candidate, axis=None)), eps)
        return np.asarray(candidate, dtype=np.float64)

    def _get_reference_H_seed_scale(
            self,
            exclude_component: int | None = None,
            fallback_pixels: np.ndarray | None = None,
            eps: float = 1e-8,
    ) -> float:
        seed_means = []
        if self.seed_H is not None:
            for seed_index in range(min(self.seed_H.shape[0], self._n_components)):
                if exclude_component is not None and seed_index == exclude_component:
                    continue
                prepared = self._prepare_fixed_h_component(self.seed_H[seed_index], eps=eps)
                if prepared is not None:
                    seed_means.append(float(np.mean(prepared, axis=None)))

        if seed_means:
            return max(float(np.median(seed_means)), eps)

        if fallback_pixels is not None and fallback_pixels.size > 0:
            raw_reference = np.asarray(self.data_2d[fallback_pixels], dtype=np.float64)
            raw_reference = np.nan_to_num(raw_reference, nan=0.0, posinf=0.0, neginf=0.0)
            raw_reference = np.maximum(raw_reference, 0.0)
            if raw_reference.size > 0:
                return max(float(np.mean(raw_reference, axis=None)), eps)

        return max(float(np.mean(self.data_2d, axis=None)), eps)

    def set_up_residual_or_random_H_seed(self, i) -> str:
        """
        Tries to estimate the residual or random seed.
        Returns 'residual' or 'random', whichever filled the row.
        """
        if self.seed_H is None:
            self.seed_H = np.zeros((self._n_components, self.raw_data_3d.shape[0]))

        is_background = bool(
            self.seed_H_background_flag is not None
            and i < len(self.seed_H_background_flag)
            and self.seed_H_background_flag[i]
        )
        residual_seed = self._estimate_residual_H_seed(i, bgd=is_background)
        if residual_seed is not None and residual_seed.shape == self.seed_H[i].shape:
            self.seed_H[i] = residual_seed
            logger.info('Created residual-based H seed for component %s', i)
            self._clear_nnls_abundance_cache()
            return 'residual'

        avg_intensity = np.mean(self.data_2d, axis=None)
        self.seed_H[i] = np.full_like(self.seed_H[i], avg_intensity)
        self.seed_H[i] += np.abs(np.random.normal(0, 0.5 * np.amax(self.data_2d), self.seed_H[i].shape))
        self.seed_H[i] = gaussian_filter1d(self.seed_H[i], 10)
        logger.info(f'added jitter to average component {i}')
        # rescale the curve such that its average equals the average of the data
        self.seed_H[i] = self.seed_H[i] * avg_intensity / np.mean(self.seed_H[i], axis=None)
        self._clear_nnls_abundance_cache()
        return 'random'


    def set_up_missing_W_seeds(
            self,
            skip_spectral_info=False,
            fill_H_seed: bool = True,
            normalize_w_seed: bool = True,
            h_seed_finalizer: Callable[[], None] | None = None,
    ) -> bool:
        """
        Sets up W seeds from spectral info or as fallback from H.
        Can skip spectral info and in case H seeds come from residual data the H seed is normalized with h_seed_finalizer.
        """
        # First step: process all spectral info to create the W seeds
        if not skip_spectral_info:
            self.make_W_seeds_from_spectral_info()
        # first try to initialize from H seeds....
        if not self._W_prepared:
            logger.warning('W seeds not prepared. Trying to set up from H')
            self.estimate_W_seed_matrix_from_H(overwrite=False, normalize_w_seed=normalize_w_seed)
        if fill_H_seed and not self._W_prepared:
            logger.warning('W seeds still not prepared. Creating missing H seeds before W fallback.')
            self._maybe_yield_to_ui()
            # find H seed from residual data
            self.set_up_missing_H_seeds()
            # apply scaling if necessary
            if h_seed_finalizer is not None:
                h_seed_finalizer()
            self._maybe_yield_to_ui()
            # estimate new W seed from this H
            self.estimate_W_seed_matrix_from_H(overwrite=False, normalize_w_seed=normalize_w_seed)
        if not self._W_prepared:
            logger.warning('W seeds still not prepared, using average intensity for remaining components')
            self._maybe_yield_to_ui()
            self.set_up_random_W_seed(overwrite=False)
        return self._W_prepared
        # W seed estimation should be done by now, time for H

    def set_up_missing_H_seeds(self) -> bool:
        # 1) use ROIs, this has been done by the analysis manager or by the user manually
        # 2) find seed pixels from spectral info

        # step 1 and 2 have to be done by the analysis manager or the user manually, i.e. the H seeds are filled manually

        # 3) if no seed pixels are found, use the residual data or random fallback
        # check if H already exists and which components still must be filled
        if self.seed_H is None:
            self.seed_H = np.zeros((self._n_components, self.data_2d.shape[1]))
        if self.seed_H_background_flag is None or len(self.seed_H_background_flag) < self._n_components:
            self.seed_H_background_flag = np.zeros(self._n_components, dtype=bool)

        remaining_components = np.array(
            [idx for idx in range(self.seed_H.shape[0]) if not self._has_seed_signal(self.seed_H[idx])]
        )
        logger.info('H components without a usable seed: %s', remaining_components)
        if remaining_components.size > 0:
            self.clear_H_seed_scale_reference()

        method = self.unseeded_fill if self.unseeded_fill in UNSEEDED_FILL_METHODS else 'residual'
        if method == 'residual_svd' and remaining_components.size > 0:
            # Background components first (mean spectrum, as below), so the SVD
            # fill models what is left beyond the seeds AND the background.
            svd_components = []
            for cmp in remaining_components:
                if self.seed_H_background_flag[cmp]:
                    self._fill_background_H_with_mean(int(cmp))
                else:
                    svd_components.append(int(cmp))
            leftover = self._fill_unseeded_H_with_residual_svd(svd_components) if svd_components else []
            if leftover:
                logger.warning(
                    'Residual SVD could not fill components %s; using the residual heuristic for them.', leftover
                )
            remaining_components = np.asarray(leftover, dtype=int)

        # iterate over all components and create the H seeds
        for cmp in remaining_components:
            self._maybe_yield_to_ui()
            logger.info(f'Creating H seed for component {cmp}')
            if self.seed_H_background_flag[cmp]:
                self._fill_background_H_with_mean(int(cmp))
                continue
            filled_by = self.set_up_residual_or_random_H_seed(cmp)
            self.unseeded_fill_log[int(cmp)] = {"method": filled_by}
        return True

    def _fill_background_H_with_mean(self, component: int) -> None:
        # background components are not initialized from NNLS residual data
        logger.info(f'Component {component} is marked as background, using raw data for H seed estimation')
        self.seed_H[component] = np.mean(self.data_2d, axis=0)
        self._clear_nnls_abundance_cache()
        self.unseeded_fill_log[int(component)] = {"method": "background_mean"}

    def _cube_noise_sigma(self) -> float:
        """Per-pixel noise sigma of the loaded cube (Immerkaer), cached per cube.

        The same estimate the Diagnostics dialog uses without a noise ROI. It
        is conservative on finely textured data (too high), which makes the
        effective rank, and so the component-count check, err towards
        reporting fewer supported components.
        """
        cube = self.raw_data_3d
        if cube is None or np.ndim(cube) != 3:
            return float('nan')
        key = (id(cube), tuple(np.shape(cube)))
        cached = self._noise_sigma_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        try:
            sigma = float(estimate_noise_sigma(cube))
        except Exception:
            logger.debug("Noise estimate of the cube failed.", exc_info=True)
            sigma = float('nan')
        self._noise_sigma_cache = (key, sigma)
        return sigma

    def estimate_effective_rank(self) -> RankEstimate | None:
        """Effective rank of the analysis data (``data_2d``), cached per data.

        Same rule as ``unmixing_diagnostics.effective_rank_from_cube``: the
        number of singular values above the Marchenko-Pastur noise edge
        ``sigma * (sqrt(pixels) + sqrt(channels))`` with the Immerkaer sigma
        of the cube. The singular values come from a chunked Gram matrix, so a
        large image costs one pass and no float64 copy. Independent of the
        seeds, so seed errors cannot pass for signal. None without data.
        """
        if self.data_2d is None or np.ndim(self.data_2d) != 2 or self.data_2d.size == 0:
            return None
        key = (id(self.data_2d), tuple(self.data_2d.shape))
        cached = self._rank_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        n_pixels, n_channels = self.data_2d.shape
        sv = singular_values_chunked(self.data_2d)[:min(n_pixels, n_channels)]
        total = float(np.sum(sv ** 2))
        ratio = (sv ** 2) / total if total > 0 else np.zeros_like(sv)
        cumulative = np.cumsum(ratio)
        k_variance = {
            float(level): int(min(int(np.searchsorted(cumulative, level) + 1), sv.size))
            for level in (0.99, 0.999)
        }
        sigma = self._cube_noise_sigma()
        if np.isfinite(sigma) and sigma > 0:
            threshold = sigma * (np.sqrt(n_pixels) + np.sqrt(n_channels))
            k_noise = int(np.count_nonzero(sv > threshold))
        else:
            sigma, threshold, k_noise = float('nan'), float('nan'), 0
        estimate = RankEstimate(
            singular_values=sv,
            explained_variance_ratio=ratio,
            cumulative_variance=cumulative,
            n_pixels=int(n_pixels),
            n_channels=int(n_channels),
            noise_sigma=float(sigma),
            noise_threshold=float(threshold),
            k_noise=k_noise,
            k_variance=k_variance,
        )
        self._rank_cache = (key, estimate)
        return estimate

    def review_component_count(self, rank: RankEstimate | None = None) -> dict | None:
        """Report when automatically filled components exceed what the data supports.

        Compares the component count with the data's effective rank (``rank``,
        e.g. the Diagnostics dialog's estimate with a noise ROI, or
        ``estimate_effective_rank()`` when None). Only reported when some
        component was filled automatically (not background-mean fills): those
        are the components that may have nothing real to describe. Returns
        ``{'n_components', 'k_eff', 'filled'}`` or None.
        """
        filled = sorted(
            index for index, log in self.unseeded_fill_log.items()
            if index < self._n_components and log.get("method") != "background_mean"
        )
        if not filled:
            return None
        if rank is None:
            try:
                rank = self.estimate_effective_rank()
            except Exception:
                logger.debug("Effective-rank estimate failed.", exc_info=True)
                return None
        if rank is None or not rank.has_noise_estimate or rank.k_noise <= 0:
            return None
        if self._n_components <= rank.k_eff:
            return None
        return {"n_components": int(self._n_components), "k_eff": int(rank.k_eff), "filled": filled}

    def _fill_unseeded_H_with_residual_svd(self, components: list[int]) -> list[int]:
        """Fill the H rows of ``components`` from the data the existing seeds leave unexplained.

        Components are grouped by the data they use (raw or background-subtracted,
        as for the residual heuristic), and each group is filled from that data.
        Returns the components that could not be filled.
        """
        groups: dict[str, tuple[np.ndarray, list[int]]] = {}
        for component in components:
            image_data, source_key = self._get_image_data_and_source_key(component, bgd=False)
            groups.setdefault(source_key, (image_data, []))[1].append(int(component))
        leftover: list[int] = []
        for source_key, (image_data, group) in groups.items():
            self._maybe_yield_to_ui()
            leftover.extend(self._residual_svd_fill_group(image_data, source_key, group))
        return leftover

    @staticmethod
    def select_residual_candidates(
            reference_rows: list[np.ndarray],
            candidates: list[np.ndarray | None],
            n_needed: int,
            eta_threshold: float = ETA_CRITICAL,
    ) -> list[tuple[int, float, bool]]:
        """Pick ``n_needed`` candidate spectra that add something new.

        Candidates are visited in order (strongest residual direction first). A
        candidate is accepted when its separability ``eta`` against the
        reference spectra plus the candidates accepted so far is at least
        ``eta_threshold``, i.e. the existing spectra cannot imitate it.
        Candidates below the threshold are skipped, and only used, flagged as
        duplicates and still in order, when too few others are left.
        Returns ``(candidate_index, eta, duplicate)`` per pick, at most n_needed.
        """
        accepted: list[tuple[int, float, bool]] = []
        skipped: list[tuple[int, float]] = []
        rows = [np.asarray(r, dtype=np.float64) for r in reference_rows]
        for index, candidate in enumerate(candidates):
            if len(accepted) >= n_needed:
                break
            if candidate is None:
                continue
            if rows:
                eta = float(separability(np.vstack(rows + [candidate])).eta[-1])
            else:
                eta = 1.0
            if eta >= eta_threshold:
                accepted.append((index, eta, False))
                rows.append(np.asarray(candidate, dtype=np.float64))
            else:
                skipped.append((index, eta))
        while len(accepted) < n_needed and skipped:
            index, eta = skipped.pop(0)
            accepted.append((index, eta, True))
        return accepted

    def _residual_directions(self, image_data: np.ndarray, source_key: str,
                             targets: list[int], n_directions: int) -> dict | None:
        """SVD of what the existing H seeds leave unexplained in ``image_data``.

        Every H row with signal that is not in ``targets`` is fitted by NNLS (on
        the W-seed-downsampled data, as the residual heuristic does), and the
        leading ``n_directions`` of the residual are returned. None when there
        is no data.
        """
        eps = getattr(self, "nnmf_epsilon", 1e-8)
        if image_data is None or np.size(image_data) == 0:
            return None
        # The fill is a spectrum, so nothing has to be upsampled afterwards.
        small, _ = self._maybe_downsample_for_w_seed(image_data)
        X = np.asarray(small, dtype=np.float64)
        X = np.maximum(np.nan_to_num(X, nan=0.0, posinf=0.0, neginf=0.0), 0.0)

        target_set = set(int(t) for t in targets)
        basis_components: list[int] = []
        basis_columns: list[np.ndarray] = []
        for index in range(min(self.seed_H.shape[0], self._n_components)):
            if index in target_set:
                continue
            prepared = self._prepare_fixed_h_component(self.seed_H[index], eps=eps)
            if prepared is not None:
                basis_components.append(index)
                basis_columns.append(prepared)

        if basis_columns:
            basis = np.column_stack(basis_columns)
            abundance, _ = self.build_nnls_abundance_matrix(X, basis, eps, f'residual-svd-{source_key}')
            # NOT clipped at zero: clipping turns zero-mean noise into a positive
            # offset that the SVD would report as a strong flat "component".
            residual = X - np.asarray(abundance, dtype=np.float64) @ basis.T
        else:
            residual = X

        n_pixels, n_channels = residual.shape
        n_directions = int(max(0, min(n_directions, n_pixels, n_channels)))
        u, singular, vt = leading_singular_directions(residual, n_directions)
        x_norm = float(np.linalg.norm(X))
        return {
            "u": u, "singular": singular, "vt": vt,
            "residual_fraction": float(np.linalg.norm(residual) / x_norm) if x_norm > 0 else float('nan'),
            "basis_components": basis_components,
            "basis_columns": basis_columns,
        }

    def _residual_svd_fill_group(self, image_data: np.ndarray, source_key: str, components: list[int]) -> list[int]:
        eps = getattr(self, "nnmf_epsilon", 1e-8)
        if not components:
            return []
        stats = self._residual_directions(
            image_data, source_key, components, len(components) + RESIDUAL_SVD_EXTRA_CANDIDATES,
        )
        if stats is None or stats["singular"].size == 0:
            return list(components)
        u, singular, vt = stats["u"], stats["singular"], stats["vt"]
        candidates = [nndsvd_spectrum(u[:, j], vt[j])[0] for j in range(singular.size)]

        # Fills are checked against the user's seeds and earlier fills, but not
        # against mean-spectrum background fills: the data mean is a mix of
        # every species by construction and would make each of them look known.
        reference_rows = [
            column for index, column in zip(stats["basis_components"], stats["basis_columns"])
            if self.unseeded_fill_log.get(index, {}).get("method") != "background_mean"
        ]
        picks = self.select_residual_candidates(reference_rows, candidates, len(components))
        reference_scale = self._get_reference_H_seed_scale(eps=eps)

        for component, (candidate_index, eta, duplicate) in zip(components, picks):
            spectrum = np.asarray(candidates[candidate_index], dtype=np.float64)
            spectrum = np.maximum(spectrum, RESIDUAL_SVD_FLOOR * float(np.max(spectrum)))
            spectrum = spectrum * reference_scale / max(float(np.mean(spectrum)), eps)
            self.seed_H[component] = spectrum
            s_value = float(singular[candidate_index])
            self.unseeded_fill_log[int(component)] = {
                "method": "residual_svd",
                "direction": int(candidate_index),
                "singular_value": s_value,
                "eta_at_fill": float(eta),
                "skipped_as_duplicate": bool(duplicate),
                "residual_fraction": stats["residual_fraction"],
                "source": source_key,
            }
            logger.info(
                'Residual SVD fill: component %s <- residual direction %s (s=%.4g, eta=%.3f%s)',
                component, candidate_index, s_value, eta,
                ', duplicate of existing spectra' if duplicate else '',
            )
        self._clear_nnls_abundance_cache()
        return list(components[len(picks):])

    def review_component_spectra(self, eta_threshold: float = ETA_CRITICAL) -> list[dict]:
        """Check the current H seeds for components that add nothing new.

        Two kinds of entries, one per affected component:

        * every component filled automatically since the last reset
          (``unseeded_fill_log``): ``status`` is ``'duplicate'`` when its eta
          against all other spectra is below ``eta_threshold`` (the others can
          imitate it), ``'no_signal'`` when the residual heuristic found nothing
          left at all and used a random spectrum, else ``'ok'``;
        * user seeds that are near-duplicates of other user seeds
          (eta below the threshold among the seeds alone): ``status 'duplicate'``,
          ``method 'seed'``.

        Mean-spectrum background fills are left out of both checks (the data
        mean is a mix of every species by construction). Each entry carries
        ``component``, ``method``, ``status``, ``eta``, ``max_cosine`` and
        ``partner`` (component index of the most similar other spectrum, or None).
        """
        if self.seed_H is None:
            return []
        eps = getattr(self, "nnmf_epsilon", 1e-8)
        n = min(self.seed_H.shape[0], self._n_components)
        rows: dict[int, np.ndarray] = {}
        for index in range(n):
            if self.unseeded_fill_log.get(index, {}).get("method") == "background_mean":
                continue
            prepared = self._prepare_fixed_h_component(self.seed_H[index], eps=eps)
            if prepared is not None:
                rows[index] = prepared
        if not rows:
            return []

        def _scores(indices: list[int]) -> dict[int, tuple[float, float, int | None]]:
            if len(indices) < 2:
                return {i: (1.0, 0.0, None) for i in indices}
            sep = separability(np.vstack([rows[i] for i in indices]))
            out = {}
            for pos, i in enumerate(indices):
                partner_pos = int(sep.worst_partner[pos])
                out[i] = (
                    float(sep.eta[pos]),
                    float(sep.max_cosine[pos]),
                    indices[partner_pos] if partner_pos >= 0 else None,
                )
            return out

        all_indices = sorted(rows)
        filled = [i for i in all_indices if i in self.unseeded_fill_log]
        seeded = [i for i in all_indices if i not in self.unseeded_fill_log]
        all_scores = _scores(all_indices)
        seed_scores = _scores(seeded)

        report: list[dict] = []
        for index in filled:
            log = self.unseeded_fill_log[index]
            eta, max_cosine, partner = all_scores[index]
            if eta < eta_threshold:
                status = 'duplicate'
            elif log.get("method") == 'random':
                status = 'no_signal'
            else:
                status = 'ok'
            report.append({
                "component": index, "method": log.get("method"), "status": status,
                "eta": eta, "max_cosine": max_cosine, "partner": partner,
            })
        for index in seeded:
            eta, max_cosine, partner = seed_scores[index]
            if eta < eta_threshold:
                report.append({
                    "component": index, "method": "seed", "status": 'duplicate',
                    "eta": eta, "max_cosine": max_cosine, "partner": partner,
                })
        return sorted(report, key=lambda entry: entry["component"])

    def make_W_seeds_from_spectral_info(self, reset_old_seed=True, debug_mode=True):
        """ testing function if the spectal info is correctly interpreted """
        shape_W = (self.data_2d.shape[0], self._n_components)
        eps = getattr(self, "nnmf_epsilon", 1e-8)
        if reset_old_seed or self.seed_W is None:
            self.seed_W = np.zeros(shape_W)

        # shape check
        if self.seed_W.shape != shape_W:
            logger.error(f'Invalid shape for W seed matrix: {self.seed_W.shape} != {shape_W}')
            self.seed_W = np.zeros(shape_W)

        # iterate over all components and create the W seeds
        for i in range(self._n_components):
            # find all entries in the self.spectral_info that belong to the current component
            info_list = self.get_sepctral_info_component(i)
            if not info_list:
                logger.info('No spectral info available for component %s in legacy W seed estimation.', i)
                continue
            if len(info_list) > 1:
                logger.warning(f'Multiple spectral info entries found for component {i}, using the first one')
            info = info_list[0]
            logger.info(f'Estimating seed for component {i} with spectral info {info}')
            frames = self.return_resonance_indices(info)
            weights = np.ones(frames.size)
            if self.H_weighted_W_seed:
                if self.seed_H is not None:
                    if self._has_seed_signal(self.seed_H[i]):
                        logger.info(f'Using H weights for W seed estimation for component {i}')
                        weights = self.seed_H[i][frames]

            data = self.resonance_data_2d
            # check if data is background
            if self.seed_H_background_flag[i]:
                logger.info(f'Component {i} is marked as background, using raw data for W seed estimation')
                data = self.data_2d

            res_frames = data[..., frames]
            seed = np.average(res_frames, axis=1, weights=weights)
            self.seed_W[:, i] = self._scale_w_seed_to_unity(seed, eps=eps)

        if self._all_columns_seeded(self.seed_W):
            self._W_prepared = True

        if debug_mode:
            seed_W_2d = self.seed_W.reshape(self.raw_data_3d.shape[1], self.raw_data_3d.shape[2], -1)
            self.seed_W_view = ImageViewYX()
            self.seed_W_view.setImage(seed_W_2d)
            self.seed_W_view.show()

    def get_sepctral_info_component(self, component: int) -> list[dict[str, float | int]]:
        if self.spectral_info is None:
            logger.warning('No spectral info available')
            return []
        return [info for info in self.spectral_info if info and info.get('Component') == component]

    def return_resonance_indices(self, spectral_info: dict) -> np.ndarray:
        """
        Return the indices of the spectral slices that belong to the defined resonance.
        If the resonance is out of bounds, an array containing the nearest valid index is returned.
        """
        wavenumber = spectral_info['Wavenumber']
        width = spectral_info['Width']

        # Sort wavenumbers but keep track of original indices
        sorted_indices = np.argsort(self.wavenumbers)
        sorted_wavenumbers = self.wavenumbers[sorted_indices]

        # Find the valid range in the sorted wavenumbers
        w_min_sorted = np.searchsorted(sorted_wavenumbers, wavenumber - width, side='left')
        w_max_sorted = np.searchsorted(sorted_wavenumbers, wavenumber + width, side='right') - 1

        logger.debug('Initial sorted resonance bounds for %.3f ± %.3f: [%s, %s]',
                     wavenumber, width, w_min_sorted, w_max_sorted)
        # Ensure valid index bounds
        w_max_sorted = min(w_max_sorted, len(sorted_wavenumbers) - 1)
        w_min_sorted = max(w_min_sorted, 0)

        if w_max_sorted < w_min_sorted:
            # take nearest index
            nearest_idx = (np.abs(sorted_wavenumbers - wavenumber)).argmin()
            w_min_sorted = nearest_idx
            w_max_sorted = nearest_idx
            logger.warning(f'Resonance {wavenumber} ± {width} out of bounds, using nearest index {nearest_idx}, i.e. wavenumber {sorted_wavenumbers[nearest_idx]}')

        # Convert back to original indices
        selected_indices_sorted = np.arange(w_min_sorted, w_max_sorted + 1)
        resonance_indices = sorted_indices[selected_indices_sorted]  # Map back to original order

        logger.info(f"Resonance wavenumbers for {wavenumber} ± {width}: {sorted_wavenumbers[selected_indices_sorted]}")
        # logger.info(f'Selecting indices {resonance_indices}, Info: {spectral_info}')
        return np.sort(resonance_indices)  # Return indices in ascending order of original wavenumbers

    def estimate_W_seed_matrix_from_H(
            self,
            spectral_info=None,
            overwrite=False,
            skip_components=None,
            normalize_w_seed: bool = True,
    ):
        """
        Estimate the W seed matrix from the H seed matrix.
        If overwrite is False, only components whose column is entirely zero
        (i.e. not yet seeded) are estimated.
        """
        eps = getattr(self, "nnmf_epsilon", 1e-8)
        if self.seed_H is None:
            # shape: (n_components, n_bands)
            self.seed_H = np.zeros((self._n_components, self.raw_data_3d.shape[0]))

        if self.seed_W is None:
            # shape: (n_pixels, n_components)
            self.seed_W = np.zeros((self.data_2d.shape[0], self._n_components))

        # which components need seeding / reseeding?
        if overwrite:
            seed_indices = np.arange(self._n_components)
        else:
            # columns that are not yet valid NMF seeds (all-zero, all-negative,
            # or containing any negative entry)
            seed_indices = np.where(~self._column_seeded_mask(self.seed_W))[0]

        skip_components = set(skip_components or [])
        if skip_components:
            seed_indices = np.array([i for i in seed_indices if i not in skip_components], dtype=int)

        logger.info('W components to (re)seed from H using %s: %s', self.w_seed_mode, seed_indices)

        for i in seed_indices:
            self._maybe_yield_to_ui()
            H = self.seed_H[i]

            # --- case 1: H is completely zero -> use fallback init for both H and W ---
            if not self._has_seed_signal(H, eps=eps):
                logger.info(f'Component H{i} is not set up fully. Skipping model')
                # self._init_unseeded_component(i, bgd=self.seed_H_background_flag[i])
                continue


            logger.info(f'Estimating W seeds from H for component {i}')
            W_col = self.estimate_W_seed_with_H(
                i,
                H,
                spectral_info=spectral_info,
                bgd=self.seed_H_background_flag[i],
                normalize_w_seed=normalize_w_seed,
            )

            self.seed_W[:, i] = W_col

        # global check: every component column must carry at least one non-zero entry
        if self._all_columns_seeded(self.seed_W):
            logger.info('All W components carry a seed -> W is prepared.')
            self._W_prepared = True
        else:
            logger.warning('Some W components are still entirely zero; NNMF precondition not yet fulfilled.')

    def _init_unseeded_component(self, comp_idx: int, bgd: bool = False, dtype=np.uint16):
        """
        Fallback initialization for components that have no H seed at all.
        Creates:
          - a smooth random H
          - a W based on averaged image intensities
        Both are lifted to >= eps because they feed multiplicative-update NMF,
        which cannot escape exact zeros at initialization. The lift is an MU
        startup safeguard, not an NMF constraint (NMF only requires >= 0).
        """
        eps = getattr(self, "nnmf_epsilon", 1e-8)
        logger.warning(f'Component {comp_idx} has no H seed; initializing with smooth random H and averaged W.')

        # ---- H: smooth random spectrum ----
        n_bands = self.raw_data_3d.shape[0]
        h = np.random.rand(n_bands)

        # simple box smoothing (no extra deps)
        kernel = np.ones(5, dtype=float) / 5.0
        h = np.convolve(h, kernel, mode="same")

        # Lift to eps so MU has room to update this row (zero-stuck-zero safeguard).
        mean_intensity = np.mean(self.data_2d, axis=None)
        h = np.maximum(h, eps)
        h /= h.max() * mean_intensity

        self.seed_H[comp_idx, :] = h

        # ---- W: average image over spectral axis ----
        if bgd:
            image_data = self.data_2d
        else:
            image_data = self.resonance_data_2d

        W_col = np.mean(image_data, axis=1)
        W_col = self._scale_w_seed_to_unity(W_col, eps=eps)
        self.seed_W[:, comp_idx] = W_col

    def estimate_W_seed_with_H(self, component_index: int,
                               H: np.ndarray,
                               spectral_info: np.ndarray | None = None,
                               bgd: bool = False,
                               normalize_w_seed: bool = True) -> np.ndarray:
        """
        Estimate a non-negative W seed for one component given its H seed.

        The seed is lifted to >= eps before being handed back, because it feeds
        multiplicative-update NMF and exact zeros cannot be revived by MU once
        an iteration multiplies them away. NMF itself only requires W >= 0.

        The method is selected by ``self.w_seed_mode``:
        - ``nnls``: non-negative least-squares abundance map from all available H seeds
        - ``selective_score``: target projection weighted by its selectivity against competing H seeds
        - ``h_weighted``: legacy exponential H-weighted average
        - ``average``: average image
        - ``empty``: homogeneous seed
        """
        eps = getattr(self, "nnmf_epsilon", 1e-8)

        if spectral_info is not None:
            # can be used later; not used yet
            logger.debug('spectral_info is currently not used inside estimate_W_seed_with_H.')

        # Keep the original seed amplitude so NNLS and selective score start from the
        # same physical H convention as the data-derived spectra shown to the user.
        prepared_target = self._prepare_fixed_h_component(H, eps=eps)
        if prepared_target is None:
            logger.warning('Component %s has no usable H seed shape. Falling back to averaged image.', component_index)
            W_image = np.mean(self.data_2d, axis=1)
            return self._scale_w_seed_to_unity(W_image, eps=eps)

        image_data, source_key = self._get_image_data_and_source_key(component_index, bgd=bgd)

        n_pixels, n_bands = image_data.shape

        # ------------------------------------------------------------------
        # 1) NEW SELECTIVE MODES
        # ------------------------------------------------------------------
        if self.w_seed_mode == 'nnls':
            return self._estimate_nnls_abundance_map(
                image_data,
                component_index,
                prepared_target,
                eps,
                source_key,
                normalize_w_seed=normalize_w_seed,
            )

        if self.w_seed_mode == 'selective_score':
            score_map = self._estimate_selective_score_map(image_data, component_index, prepared_target, eps)
            return self._scale_w_seed_to_unity(score_map, eps=eps)

        # ------------------------------------------------------------------
        # 2) LEGACY MODES
        # ------------------------------------------------------------------
        if self.H_weighted_W_seed:
            logger.info('Using exponential H weights for W seed estimation.')
            # make exponential weights
            if self._has_seed_signal(H, eps=eps):
                weights = H - np.min(H)
                weights = np.maximum(weights, 0.0)
                max_weight = np.max(weights)
                if max_weight <= eps:
                    return self._scale_w_seed_to_unity(np.mean(image_data, axis=1), eps=eps)
                weights /= max_weight
                weights = np.exp(weights) - 1.0  # exponential scaling
                logger.debug('Using exponential H weights for W seed estimation with shape %s.', weights.shape)
                return self._scale_w_seed_to_unity(np.average(image_data, axis=1, weights=weights), eps=eps)

        if self.avg_W_seed:
            logger.info('avg_W_seed=True: filling W with averaged image (clamped to eps).')
            W_image = np.mean(image_data, axis=1)
            return self._scale_w_seed_to_unity(W_image, eps=eps)

        if self.full_W_seed:
            logger.info('full_W_seed=True: using full W seed mode (constant, >= eps).')
            avg_int = np.mean(image_data, axis=None)
            W_image = np.full(n_pixels, max(float(avg_int), eps), dtype=np.float64)
            return self._scale_w_seed_to_unity(W_image, eps=eps)

        # ------------------------------------------------------------------
        # 3) Fallback: maximum-intensity slice at peak of H (clamped to eps)
        # ------------------------------------------------------------------
        logger.warning('No W seed mode selected, using maximum-intensity slice at H peak (clamped to eps).')
        peak_idx = int(np.argmax(H))
        W_image = self.data_2d[:, peak_idx]
        return self._scale_w_seed_to_unity(W_image, eps=eps)

    @staticmethod
    def normalization_constant(img, dtype = '16bit') -> float:
        dtypes = {'16bit': 65535, '8bit': 255}
        try:
            max_val = dtypes[dtype]
        except KeyError as e:
            e('Unknown datatype')
        cur_max = np.nanmax(img, axis=None)
        return max_val / cur_max

    def set_up_random_W_seed(self, overwrite=True):
        """
        Set up random W seed matrix for all components that are not yet set up.

        Parameters
        ----------
        overwrite : bool
            If True, all components are overwritten. If False, only components that are not yet set up are filled.

        Returns
        -------

        """
        logger.info('Setting up random W seed')
        if self.seed_W is None:
            self.seed_W = np.zeros((self.data_2d.shape[0], self._n_components))

        eps = getattr(self, "nnmf_epsilon", 1e-8)
        if self.full_W_seed:
            avg_int = max(float(np.mean(self.data_2d, axis=None)), eps)
            fill_data = np.full(self.data_2d.shape[0], avg_int, dtype=np.float64)
        else:
            fill_data = np.maximum(np.mean(self.data_2d, axis=1), eps)
        fill_data = self._scale_w_seed_to_unity(fill_data, eps=eps)

        if overwrite:
            frames = np.arange(self._n_components)
        else:
            # find components that are not yet valid NMF seeds
            frames = np.where(~self._column_seeded_mask(self.seed_W))[0]

        for frame in frames:
            self._maybe_yield_to_ui()
            self.seed_W[:, frame] = fill_data

        self._W_prepared = True



    def reshape_2d_3d_mv_data(self, data: np.ndarray) -> np.ndarray:
        z, y, x = self.raw_data_3d.shape
        # Revert order back and move spectral axis back to first dimension (tiff file convention)!
        return np.moveaxis(data.reshape(y, x, -1), -1, 0)

    def NNMF(self, skip_seed_fining=False) -> bool:
        """
        Function that executes the NNMF with the seeds provided by the user.
        Seeds must be set before calling this function.
        Returns:
        """
        # this function expects the W seed already be set up, for instance from spectral info inside the analysis
        # manager.
        # W seeds that are not fully prepared are calculated from H seeds
        if not skip_seed_fining:
            """ Really basic seed estimation. Only takes H into account and makes W from H"""
            # H must be set outside of the analyzer manually
            # check if all components have a seed, the check of H is included in the seed estimation
            if not self._W_prepared:
                self.estimate_W_seed_matrix_from_H()
                # here also the seed for H is checked in the same step and filled if necessary
        else:
            logger.warning('Skipping seed estimation for NNMF; seeds are assumed to be set')
        # abort with the exact component and cause when a seed cannot start NNMF
        self._check_seeds_or_raise()

        logger.info(f'{datetime.now()}: Starting NNMF with custom seeds')

        logger.info(f'{self.data_2d.shape =}')
        # copy the seeds because otherwise the model will overwrite the seed values

        # check the dtype of the data and seeds to be all float32

        self.fixed_W, self.fixed_H, fit_info = self._fit_nmf_backend(
            self.data_2d,
            init='custom',
            w_init=self.seed_W.astype(np.float32),
            h_init=self.seed_H.astype(np.float32),
        )
        self.last_seed_free_start = None
        self.last_nnmf_info = self._annotate_H_seed_scale_info(fit_info)
        self.last_nnmf_info["mode"] = "seeded_nnmf"
        self.last_nnmf_info["init"] = "custom"
        self.fixed_W_2D = self.reshape_2d_3d_mv_data(self.fixed_W)

        logger.info("Custom NNMF outcome: backend=%s, #Iter=%s", fit_info.get("backend"), fit_info.get("n_iter"))
        if fit_info.get("backend") == "sklearn":
            logger.info("Parameter: \n %s", fit_info.get("params"))
        else:
            logger.info("Torch info: %s", fit_info)
        return True

    def reset_results(self):
        self.fixed_H = None
        self.fixed_W = None
        # 2D equivalent with spectral slices at axis 0
        self.fixed_W_2D = None
        self.seed_pixels = None
        self.data_2d = None # non-standardized data, order spatial info axis 0, wavenumbers axis 1
        self.pca_data_std = None    # standardized data for PCA
        self.pca_X = None
        self.pca_2DX = None
        self.PCs = None
        self.pca_ready = False
        self.seed_H = None
        self.clear_H_seed_scale_reference()
        self.seed_W = None
        self._W_prepared = False
        self.last_nnls_info = None
        self.last_nnmf_info = None

    # Optional matplotlib helpers for manual inspection.
    def plot_PCA_mpl(self):
        # Plot PCA spectra and score images with matplotlib.
        x_values = self.wavenumbers if self.wavenumbers is not None else np.arange(self.PCs.shape[1])
        for i in range(0, self._n_components):  # only plot the interesting components
            l, = plt.plot(x_values, self.PCs[i, :], label=f"PC {i:.0f}")
            # self.ax1_lines.append(l)
        ax = plt.gca()
        ax.legend()
        ax.set_xlabel(spectral_axis_label(self.spectral_units))
        ax.set_ylabel('Intensity [a. u.]')
        ax.set_title('PCs')
        # plt.gcf().subplots_adjust(**adjust_options_tight)

        nx = int(np.sqrt(self._n_components))
        ny = self._n_components - nx
        fig, ax = plt.subplots(nx, ny)
        cur_cmp = 0
        for i in range(nx):
            for j in range(ny):
                ax[i, j].imshow(self.pca_2DX[cur_cmp, ...], cmap='viridis')
                cur_cmp += 1
        plt.show()

    def plot_nnmf_mpl(self):
        # Plot NNMF spectra and component images with matplotlib.
        # loadings
        x_values = self.wavenumbers if self.wavenumbers is not None else np.arange(self.fixed_H.shape[1])
        for i in range(0, self._n_components):  # only plot the interesting components
            l, = plt.plot(x_values, self.fixed_H[i, :], label=fr" H {i:.0f}")
            # self.ax1_lines.append(l)
        ax = plt.gca()
        ax.legend()
        ax.set_xlabel(spectral_axis_label(self.spectral_units))
        ax.set_ylabel('Intensity [a. u.]')
        ax.set_title(r'$H$')

        nx = int(np.sqrt(self._n_components))
        ny = self._n_components - nx
        fig, ax = plt.subplots(nx, ny)
        cur_cmp = 0
        for i in range(nx):
            for j in range(ny):
                # reshape W to 2D typical (FIJI) image shape and move spectral axis back to position 0
                ax[i, j].imshow(self.fixed_W_2D[cur_cmp, ...], cmap='viridis')
                cur_cmp += 1
        plt.show()


class ShapeError(Exception):
    def __init__(self, expected_shape, actual_shape):
        self.expected_shape = expected_shape
        self.actual_shape = actual_shape
        message = f"Expected shape {expected_shape}, but got shape {actual_shape}."
        super().__init__(message)
