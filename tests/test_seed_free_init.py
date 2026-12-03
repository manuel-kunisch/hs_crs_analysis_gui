"""Tests for the seed-free NNMF initializations (random / NNDSVD / NNDSVDa / NNDSVDar).

The NNDSVD-family start is computed once by ``compute_svd_nmf_init`` and handed
to the solver as a custom init, so both backends (PyTorch MU and scikit-learn)
start from the same matrices. These tests check that the start is exactly the
one scikit-learn's ``NMF(init=...)`` uses, that each mode runs end to end and
is reported correctly, and that the GUI dropdown drives the analyzer.

Run headless:  QT_QPA_PLATFORM=offscreen python -m pytest tests -q
"""
from __future__ import annotations

import os

import numpy as np
import pytest
from sklearn.decomposition import NMF

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from hs_mosaic.widgets import torch_devices  # noqa: E402
from hs_mosaic.widgets.multivariate_analyzer import (  # noqa: E402
    SEED_FREE_INIT_METHODS,
    SVD_INIT_METHODS,
    MultivariateAnalyzer,
    compute_svd_nmf_init,
)

needs_torch = pytest.mark.skipif(not torch_devices.torch_available(), reason="PyTorch is not installed")


def _low_rank_cube(n_bands: int = 16, side: int = 24, k: int = 3, seed: int = 0) -> np.ndarray:
    """(bands, y, x) cube that is a noisy non-negative mix of k Gaussian spectra."""
    rng = np.random.default_rng(seed)
    axis = np.linspace(0, 1, n_bands, dtype=np.float32)
    H = np.stack([np.exp(-((axis - c) ** 2) / (2 * 0.08 ** 2)) for c in np.linspace(0.2, 0.8, k)])
    W = rng.gamma(1.5, 100.0, size=(side * side, k))
    X = W @ H + rng.normal(0, 1.0, (side * side, n_bands))
    X = np.maximum(X, 0.0).astype(np.float32)
    return np.moveaxis(X.reshape(side, side, n_bands), -1, 0).copy()


def _analyzer(k: int = 3, **cube_kwargs) -> MultivariateAnalyzer:
    cube = _low_rank_cube(k=k, **cube_kwargs)
    analyzer = MultivariateAnalyzer(cube, k, np.arange(cube.shape[0]), method="NNMF")
    analyzer.set_custom_nnmf_init(False)
    return analyzer


# ── the init itself ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("init", sorted(SVD_INIT_METHODS))
def test_svd_init_matches_sklearn_nmf_start(init):
    """A zero-iteration-equivalent check: fitting scikit-learn CD from our
    custom start gives the same factors as NMF(init=<name>) itself."""
    analyzer = _analyzer()
    X = analyzer.data_2d.astype(np.float32)
    w0, h0 = compute_svd_nmf_init(X, 3, init, random_state=0)
    assert w0.shape == (X.shape[0], 3) and h0.shape == (3, X.shape[1])
    assert np.all(w0 >= 0) and np.all(h0 >= 0)

    ours = NMF(n_components=3, init="custom", solver="cd", max_iter=50, random_state=0)
    w_ours = ours.fit_transform(X, W=w0.copy(), H=h0.copy())
    ref = NMF(n_components=3, init=init, solver="cd", max_iter=50, random_state=0)
    w_ref = ref.fit_transform(X)
    np.testing.assert_allclose(w_ours, w_ref, rtol=1e-4, atol=1e-3)
    np.testing.assert_allclose(ours.components_, ref.components_, rtol=1e-4, atol=1e-3)


def test_nndsvd_start_is_sparse_and_filled_variants_are_dense():
    X = _analyzer().data_2d
    w_plain, h_plain = compute_svd_nmf_init(X, 3, "nndsvd")
    w_a, h_a = compute_svd_nmf_init(X, 3, "nndsvda")
    w_ar, h_ar = compute_svd_nmf_init(X, 3, "nndsvdar")
    assert np.count_nonzero(w_plain == 0) + np.count_nonzero(h_plain == 0) > 0
    for w, h in ((w_a, h_a), (w_ar, h_ar)):
        assert np.count_nonzero(w == 0) == 0 and np.count_nonzero(h == 0) == 0


def test_svd_init_rejects_more_components_than_channels():
    X = _analyzer(n_bands=4, k=2).data_2d
    with pytest.raises(ValueError, match="at most 4 components"):
        compute_svd_nmf_init(X, 5, "nndsvda")


def test_svd_init_rejects_unknown_names():
    with pytest.raises(ValueError):
        compute_svd_nmf_init(np.ones((10, 4), dtype=np.float32), 2, "random")


def test_analyzer_setter_validates_and_normalizes():
    analyzer = _analyzer()
    assert analyzer.seed_free_init == "random"
    analyzer.set_seed_free_init(" NNDSVDa ")
    assert analyzer.seed_free_init == "nndsvda"
    with pytest.raises(ValueError):
        analyzer.set_seed_free_init("custom")


# ── end to end through the analyzer ──────────────────────────────────────────

@pytest.mark.parametrize("solver", ["cd", "mu"])
@pytest.mark.parametrize("init", SEED_FREE_INIT_METHODS)
def test_seed_free_nnmf_runs_on_cpu_backend(init, solver):
    analyzer = _analyzer()
    analyzer.set_nnmf_solver(solver)
    analyzer.set_nnmf_backend_preference("cpu")  # scikit-learn for both solvers
    analyzer.set_nnmf_max_iter(200)
    analyzer.set_seed_free_init(init)
    analyzer.start_analysis()

    assert analyzer.fixed_W.shape == (analyzer.data_2d.shape[0], 3)
    assert analyzer.fixed_H.shape == (3, analyzer.data_2d.shape[1])
    assert np.all(analyzer.fixed_W >= 0) and np.all(analyzer.fixed_H >= 0)
    info = analyzer.last_nnmf_info
    assert info["mode"] == f"{init}_nnmf"
    assert info["init"] == init
    assert info["backend"] == "sklearn"
    # A rank-3 mix with mild noise: every start should explain it well.
    rel_err = info["final_error"] / np.linalg.norm(analyzer.data_2d)
    assert rel_err < 0.05


@needs_torch
@pytest.mark.parametrize("init", sorted(SVD_INIT_METHODS))
def test_svd_init_reaches_torch_backend_and_is_deterministic(monkeypatch, init):
    monkeypatch.setenv(torch_devices.ENV_DEVICE_OVERRIDE, "cpu")
    results = []
    for _ in range(2):
        analyzer = _analyzer()
        analyzer.set_nnmf_solver("mu")
        analyzer.set_nnmf_backend_preference("gpu")  # resolves to torch-cpu via the override
        analyzer.set_nnmf_max_iter(100)
        analyzer.set_seed_free_init(init)
        analyzer.start_analysis()
        assert analyzer.last_nnmf_info["backend"] == "torch-cpu"
        assert analyzer.last_nnmf_info["mode"] == f"{init}_nnmf"
        results.append((analyzer.fixed_W.copy(), analyzer.fixed_H.copy()))
    np.testing.assert_array_equal(results[0][0], results[1][0])
    np.testing.assert_array_equal(results[0][1], results[1][1])


def test_too_many_components_for_svd_init_raises_clear_error():
    analyzer = _analyzer(n_bands=4, k=2)
    analyzer.update_components(6)
    analyzer.set_nnmf_backend_preference("cpu")
    analyzer.set_seed_free_init("nndsvd")
    with pytest.raises(ValueError, match="Random initialization"):
        analyzer.seedFreeNNMF()


def test_custom_init_still_uses_seeds_and_reports_custom():
    analyzer = _analyzer()
    analyzer.set_seed_free_init("nndsvda")  # must be ignored with custom init on
    analyzer.set_custom_nnmf_init(True)
    analyzer.set_nnmf_backend_preference("cpu")
    w0, h0 = compute_svd_nmf_init(analyzer.data_2d, 3, "nndsvda")
    analyzer.seed_W, analyzer.seed_H = w0, h0
    analyzer.start_analysis()
    assert analyzer.last_nnmf_info["mode"] == "seeded_nnmf"
    assert analyzer.last_nnmf_info["init"] == "custom"


# ── GUI wiring ───────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def manager():
    from PyQt5 import QtWidgets
    import pyqtgraph as pg

    from hs_mosaic.widgets.analysis_manager import AnalysisManager
    from hs_mosaic.widgets.roi_manager_pg import ROIManager

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    roi_manager = ROIManager(pg.ImageView())
    mgr = AnalysisManager(roi_manager)
    yield mgr
    del app


def test_dropdown_lists_every_init_with_a_tooltip(manager):
    from PyQt5 import QtCore

    combo = manager.seed_free_init_dropdown
    keys = [combo.itemData(i) for i in range(combo.count())]
    assert keys == list(SEED_FREE_INIT_METHODS)
    for i in range(combo.count()):
        tip = combo.itemData(i, QtCore.Qt.ToolTipRole)
        assert isinstance(tip, str) and len(tip) > 40


def test_dropdown_drives_analyzer_and_follows_custom_checkbox(manager):
    combo = manager.seed_free_init_dropdown
    manager.custom_init_check.setChecked(True)
    assert not combo.isEnabled()
    assert "Inactive" in combo.toolTip()

    manager.custom_init_check.setChecked(False)
    assert combo.isEnabled()
    combo.setCurrentIndex(combo.findData("nndsvdar"))
    assert manager.mv_analyzer.seed_free_init == "nndsvdar"
    assert "NNDSVDar" in combo.toolTip() and "Active" in combo.toolTip()

    # PCA mode disables every NNMF option, including this one.
    manager.pca_radio.setChecked(True)
    manager._sync_analysis_mode_controls()
    assert not combo.isEnabled()
    manager.nnmf_radio.setChecked(True)
    manager._sync_analysis_mode_controls()
    assert combo.isEnabled()


def test_preset_style_setter_accepts_and_falls_back(manager):
    manager.set_seed_free_init("NNDSVD")
    assert manager.seed_free_init_dropdown.currentData() == "nndsvd"
    assert manager.mv_analyzer.seed_free_init == "nndsvd"
    manager.set_seed_free_init("bogus")
    assert manager.seed_free_init_dropdown.currentData() == "random"
    assert manager.mv_analyzer.seed_free_init == "random"


# ── explicit seed-free start: identity, cache, display ───────────────────────

from hs_mosaic.widgets import multivariate_analyzer as mva  # noqa: E402
from hs_mosaic.widgets import torch_nmf  # noqa: E402


@needs_torch
def test_explicit_random_start_reproduces_torch_random_run(monkeypatch):
    """Making the random start explicit must not change torch random results."""
    monkeypatch.setenv(torch_devices.ENV_DEVICE_OVERRIDE, "cpu")
    analyzer = _analyzer()
    analyzer.set_nnmf_solver("mu")
    analyzer.set_nnmf_backend_preference("gpu")
    analyzer.set_nnmf_max_iter(60)
    analyzer.set_seed_free_init("random")
    analyzer.start_analysis()
    w_ref, h_ref, _ = torch_nmf.solve_nmf_multiplicative_updates(
        analyzer.data_2d.astype(np.float32), n_components=3, device="cpu", max_iter=60,
        tol=analyzer.torch_nmf_tol, eps=1e-8, seed=0, patience=analyzer.torch_nmf_patience,
    )
    np.testing.assert_array_equal(analyzer.fixed_W, w_ref)
    np.testing.assert_array_equal(analyzer.fixed_H, h_ref)
    assert analyzer.get_seed_free_start()["random_backend"] == "torch"


def test_explicit_random_start_reproduces_sklearn_random_run():
    analyzer = _analyzer()
    analyzer.set_nnmf_solver("cd")
    analyzer.set_nnmf_backend_preference("cpu")
    analyzer.set_nnmf_max_iter(80)
    analyzer.set_seed_free_init("random")
    analyzer.start_analysis()
    ref = NMF(n_components=3, init="random", solver="cd", max_iter=80, random_state=0)
    w_ref = ref.fit_transform(analyzer.data_2d.astype(np.float32))
    np.testing.assert_array_equal(analyzer.fixed_W, w_ref)
    np.testing.assert_array_equal(analyzer.fixed_H, ref.components_)
    assert analyzer.get_seed_free_start()["random_backend"] == "sklearn"


def test_seed_free_start_is_cached_and_reused_by_the_run(monkeypatch):
    calls = []
    real = mva.compute_svd_nmf_init
    monkeypatch.setattr(mva, "compute_svd_nmf_init", lambda *a, **k: calls.append(a[2]) or real(*a, **k))
    analyzer = _analyzer()
    analyzer.set_nnmf_backend_preference("cpu")
    analyzer.set_seed_free_init("nndsvda")
    w0, h0 = analyzer.build_seed_free_start()
    assert analyzer.build_seed_free_start()[0] is w0  # cache hit
    analyzer.start_analysis()                          # the run reuses the shown start
    assert calls == ["nndsvda"]
    analyzer.set_seed_free_init("nndsvd")              # another init -> recompute
    analyzer.build_seed_free_start()
    assert calls == ["nndsvda", "nndsvd"]
    analyzer.update_components(2)                      # k changed -> cache dropped
    assert analyzer.get_seed_free_start() is None
    assert analyzer.build_seed_free_start()[1].shape[0] == 2


@pytest.mark.parametrize("solver", ["cd", "mu"])
def test_run_does_not_modify_the_cached_start(solver):
    """scikit-learn CD updates a custom W in place; the shown start must survive the run."""
    analyzer = _analyzer()
    analyzer.set_nnmf_solver(solver)
    analyzer.set_nnmf_backend_preference("cpu")
    analyzer.set_nnmf_max_iter(50)
    analyzer.set_seed_free_init("nndsvdar")
    w0, h0 = analyzer.build_seed_free_start()
    w_before, h_before = w0.copy(), h0.copy()
    analyzer.start_analysis()
    start = analyzer.get_seed_free_start()
    np.testing.assert_array_equal(start["W"], w_before)
    np.testing.assert_array_equal(start["H"], h_before)
    assert not np.array_equal(analyzer.fixed_W, w_before)  # the fit itself moved on


def test_new_image_data_drops_the_cached_start():
    analyzer = _analyzer()
    analyzer.set_seed_free_init("nndsvd")
    analyzer.build_seed_free_start()
    cube = _low_rank_cube(seed=1)
    analyzer.update_image_data(cube, 3, np.arange(cube.shape[0]))
    assert analyzer.get_seed_free_start() is None


def test_preview_shows_seed_free_start_in_seed_window(manager):
    cube = _low_rank_cube()
    manager.update_image_data(cube, np.arange(cube.shape[0], dtype=float))
    manager.num_components_spinbox.setValue(3)
    manager.custom_init_check.setChecked(False)
    manager.set_seed_free_init("nndsvda")
    assert manager.preview_seeds_button.text() == "Preview start…"

    manager._on_preview_seeds_clicked()
    window = manager.seed_window
    w0, h0 = manager.mv_analyzer.build_seed_free_start()
    assert window.seed_W_3d.shape == (cube.shape[1], cube.shape[2], 3)
    np.testing.assert_array_equal(window.seed_W_3d.reshape(-1, 3), w0)
    np.testing.assert_array_equal(window.seed_H, h0)
    assert "NNDSVDa" in window.windowTitle()
    assert window.get_label(1) == "Start 1"
    assert window.seed_W_3d is not w0 and window.seed_H is not h0  # copies, cache untouched

    manager.custom_init_check.setChecked(True)
    assert manager.preview_seeds_button.text() == "Preview W seeds…"


def test_preview_reports_too_many_components(manager, monkeypatch):
    from PyQt5 import QtWidgets

    warnings_shown = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", lambda *a, **k: warnings_shown.append(a[2]))
    cube = _low_rank_cube(n_bands=4)
    manager.update_image_data(cube, np.arange(cube.shape[0], dtype=float))
    manager.num_components_spinbox.setValue(6)
    manager.custom_init_check.setChecked(False)
    manager.set_seed_free_init("nndsvd")
    assert manager.preview_seed_free_start() is False
    assert warnings_shown and "at most 4 components" in warnings_shown[0]
    manager.num_components_spinbox.setValue(3)


def test_result_viewer_overlays_start_spectra_per_slice(manager):
    from hs_mosaic.composite_image import CompositeImageViewWidget

    viewer = CompositeImageViewWidget(color_manager=manager.color_manager)
    rng = np.random.default_rng(0)
    result_H = rng.random((2, 3, 16))           # 2 slices, k=3, 16 bands
    start_H = rng.random((2, 3, 16))
    images = rng.random((2, 3, 8, 8)).astype(np.float32)
    viewer.update_image(images, spectral_axis=1, spectral_cmps=result_H,
                        spectral_cmps_seed=start_H, seed_label="Start (NNDSVDa)")
    viewer.show_seeds_check.setChecked(True)
    viewer.plot_components(viewer.spectral_cmps_series)
    assert len(viewer.seed_lines) == 3
    np.testing.assert_array_equal(viewer.seed_lines[0].getData()[1], start_H[0, 0])
    assert viewer.seed_lines[0].name() == "Start (NNDSVDa) 0"

    viewer.update_result_slice(1)               # slice change replots components + start
    np.testing.assert_array_equal(viewer.seed_lines[2].getData()[1], start_H[1, 2])

    viewer.plot_seeds(None)                      # unchecking 'Show Seeds' clears, no error
    assert viewer.seed_lines == []
    viewer.plot_seeds(np.array([]))              # legacy empty-array clear path
    assert viewer.seed_lines == []


# ── review fixes: per-run record, random path, worker hand-off ───────────────

def test_run_record_survives_gui_changes_during_the_run(manager, monkeypatch):
    """Dropdown change + 'Preview start' while the fit runs must not relabel/replace the overlay."""
    cube = _low_rank_cube()
    manager.update_image_data(cube, np.arange(cube.shape[0], dtype=float))
    manager.num_components_spinbox.setValue(3)
    manager.custom_init_check.setChecked(False)
    manager.set_seed_free_init("random")
    analyzer = manager.mv_analyzer
    analyzer.set_nnmf_backend_preference("cpu")
    real_fit = analyzer._fit_nmf_backend

    def fit_while_user_clicks(*args, **kwargs):
        manager.set_seed_free_init("nndsvda")      # GUI thread: dropdown change
        analyzer.build_seed_free_start("nndsvda")  # GUI thread: Preview start rebuilds the cache
        return real_fit(*args, **kwargs)

    monkeypatch.setattr(analyzer, "_fit_nmf_backend", fit_while_user_clicks)
    manager._analysis_start_spectra = None
    manager._run_analysis_job()
    seeds, label = manager.get_analysis_seed_spectra()
    assert label == "Start (Random)"
    assert manager.get_analysis_fit_info()["mode"] == "random_nnmf"
    np.testing.assert_array_equal(seeds, analyzer.last_seed_free_start["H"])
    assert analyzer.last_seed_free_start["init"] == "random"


def test_random_cd_on_all_zero_data_still_runs():
    analyzer = MultivariateAnalyzer(np.zeros((8, 6, 6), dtype=np.float32), 2, np.arange(8), method="NNMF")
    analyzer.set_custom_nnmf_init(False)
    analyzer.set_nnmf_solver("cd")
    analyzer.set_nnmf_backend_preference("cpu")
    analyzer.set_seed_free_init("random")
    analyzer.start_analysis()  # used to raise "full of zeros" with an explicit custom start
    assert np.all(analyzer.fixed_W == 0)


@needs_torch
def test_torch_failure_falls_back_to_sklearn_own_random_start(monkeypatch):
    monkeypatch.setenv(torch_devices.ENV_DEVICE_OVERRIDE, "cpu")
    analyzer = _analyzer()
    analyzer.set_nnmf_solver("mu")
    analyzer.set_nnmf_backend_preference("gpu")
    analyzer.set_nnmf_max_iter(40)
    analyzer.set_seed_free_init("random")
    published = []
    analyzer.seed_free_start_callback = lambda record: published.append(record["random_backend"])

    def broken(*_a, **_k):
        raise RuntimeError("simulated GPU failure")

    monkeypatch.setattr(analyzer, "_run_torch_mu_nmf", broken)
    analyzer.start_analysis()
    ref = NMF(n_components=3, init="random", solver="mu", max_iter=40, random_state=0)
    w_ref = ref.fit_transform(analyzer.data_2d.astype(np.float32))
    np.testing.assert_array_equal(analyzer.fixed_W, w_ref)  # exactly the pre-change fallback
    assert published == ["torch", "sklearn"]                # shown start corrected after the fallback
    _, h_sk = mva.compute_random_nmf_init(analyzer.data_2d, 3, "sklearn")
    np.testing.assert_array_equal(analyzer.last_seed_free_start["H"], h_sk)


def test_run_hands_its_start_to_the_seed_window(manager):
    cube = _low_rank_cube()
    manager.update_image_data(cube, np.arange(cube.shape[0], dtype=float))
    manager.num_components_spinbox.setValue(3)
    manager.custom_init_check.setChecked(False)
    manager.set_seed_free_init("nndsvd")
    manager.mv_analyzer.set_nnmf_backend_preference("cpu")
    manager._seed_window_pending, manager._seed_window_live = True, False
    manager.mv_analyzer.seedFreeNNMF()  # same thread here -> direct signal delivery
    window = manager.seed_window
    np.testing.assert_array_equal(window.seed_H, manager.mv_analyzer.last_seed_free_start["H"])
    assert "NNDSVD" in window.windowTitle()

    # not pending (e.g. another 4D slice): the window keeps the shown start
    manager._seed_window_pending = manager._seed_window_live = False
    manager.set_seed_free_init("nndsvdar")
    manager.mv_analyzer.seedFreeNNMF()
    assert "NNDSVDar" not in window.windowTitle()


def test_preview_is_refused_while_an_analysis_runs(manager, monkeypatch):
    from PyQt5 import QtWidgets

    shown = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "information", lambda *a, **k: shown.append(a[1]))
    manager._analysis_running = True
    try:
        assert manager.preview_seed_free_start() is False
        assert shown == ["Analysis running"]
    finally:
        manager._analysis_running = False


@pytest.mark.parametrize("fast_mode", [False, True])
def test_4d_run_uses_its_captured_init_despite_midrun_dropdown_change(manager, monkeypatch, fast_mode):
    rng = np.random.default_rng(3)
    series = np.stack([_low_rank_cube(seed=int(s_)) for s_ in rng.integers(0, 100, size=3)])  # (slice, bands, y, x)
    manager.update_image_data(series[0], np.arange(series.shape[1], dtype=float))
    manager.num_components_spinbox.setValue(3)
    manager.custom_init_check.setChecked(False)
    manager.set_seed_free_init("random")
    manager.mv_analyzer.set_nnmf_backend_preference("cpu")
    manager.fast_multislice_nnmf_check.setChecked(fast_mode)
    manager.set_analysis_series(series, "Slice", 0)
    analyzer = manager.mv_analyzer
    used_inits = []
    real = analyzer.seedFreeNNMF

    def run_and_switch(init=None):
        manager.set_seed_free_init("nndsvda")  # GUI-thread change while the series runs
        real(init=init)
        used_inits.append(analyzer.last_nnmf_info["init"])

    monkeypatch.setattr(analyzer, "seedFreeNNMF", run_and_switch)
    try:
        manager._analysis_start_spectra = None
        manager._run_multislice_analysis()
    finally:
        manager.set_analysis_series(None)
        manager.fast_multislice_nnmf_check.setChecked(False)
    assert used_inits and set(used_inits) == {"random"}  # every fitted slice: the captured init
    seeds, label = manager.get_analysis_seed_spectra()
    assert label == "Start (Random)"
    assert seeds.ndim == (2 if fast_mode else 3)
    assert analyzer.seed_free_init == "nndsvda"           # the analyzer still follows the dropdown


@pytest.mark.parametrize("values, dtype", [(np.array([0.25, 0.5]), np.float32), (np.array([3.0, 7.0]), np.uint16)])
def test_save_seeds_keeps_fractional_w_maps(manager, monkeypatch, tmp_path, values, dtype):
    import tifffile
    from PyQt5 import QtWidgets

    cube = _low_rank_cube(n_bands=6, side=6)
    manager.update_image_data(cube, np.arange(cube.shape[0], dtype=float))
    w = np.broadcast_to(values, (6, 6, 2)).astype(np.float32).copy()
    manager.show_seed_window(w, np.ones((2, 6), dtype=np.float32), None)
    target = tmp_path / "seeds_W_seeds.tif"
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", lambda *a, **k: (str(target), ""))
    manager.seed_window.wavenumbers = np.arange(6, dtype=float)
    manager.seed_window.save_seeds()
    saved = tifffile.imread(target)
    assert saved.dtype == dtype
    np.testing.assert_array_equal(saved, np.moveaxis(w, -1, 0).astype(dtype))
