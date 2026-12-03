"""Tests for filling unseeded components in seeded NNMF (residual heuristic / residual SVD)
and for the review that flags components already described by the others.

Run headless:  QT_QPA_PLATFORM=offscreen python -m pytest tests -q
"""
from __future__ import annotations

import os

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from hs_mosaic.widgets.multivariate_analyzer import (  # noqa: E402
    RESIDUAL_SVD_FLOOR,
    UNSEEDED_FILL_METHODS,
    MultivariateAnalyzer,
    leading_singular_directions,
    nndsvd_spectrum,
    singular_values_chunked,
)
from hs_mosaic.widgets.unmixing_diagnostics import effective_rank_from_cube  # noqa: E402


def _species(n_bands: int = 24, k: int = 4) -> np.ndarray:
    axis = np.linspace(0, 1, n_bands)
    return np.stack([np.exp(-((axis - c) ** 2) / (2 * 0.05 ** 2)) for c in np.linspace(0.15, 0.85, k)])


def _cube(n_bands: int = 24, side: int = 48, k: int = 4, seed: int = 0, noise: float = 2.0):
    """(bands, y, x) cube mixing k narrow Gaussian species, plus the true spectra."""
    rng = np.random.default_rng(seed)
    H = _species(n_bands, k)
    W = rng.gamma(1.2, 100.0, size=(side * side, k))
    X = np.maximum(W @ H + rng.normal(0, noise, (side * side, n_bands)), 0).astype(np.float32)
    return np.moveaxis(X.reshape(side, side, n_bands), -1, 0).copy(), H


def _smooth_cube(n_bands: int = 24, side: int = 64, k: int = 4, seed: int = 0, noise: float = 2.0):
    """Like _cube, but with spatially smooth abundance maps (Gaussian blobs), the kind of
    image the Immerkaer noise estimate (and so the effective rank) is made for."""
    rng = np.random.default_rng(seed)
    H = _species(n_bands, k)
    yy, xx = np.mgrid[0:side, 0:side]
    maps = []
    for _ in range(k):
        m = np.zeros((side, side))
        for _ in range(6):
            cy, cx = rng.uniform(0, side, 2)
            m += rng.uniform(100, 300) * np.exp(-((yy - cy) ** 2 + (xx - cx) ** 2) / (2 * rng.uniform(3, 8) ** 2))
        maps.append(m.ravel())
    W = np.stack(maps, axis=1)
    # Not clipped at zero: clipping halves the noise in dark regions, which makes
    # every noise estimate (and so the effective rank) wrong.
    X = (W @ H + rng.normal(0, noise, (side * side, n_bands))).astype(np.float32)
    return np.moveaxis(X.reshape(side, side, n_bands), -1, 0).copy(), H


def _analyzer(n_components: int, method: str, seeds: dict[int, np.ndarray], cube=None, **cube_kwargs):
    if cube is None:
        cube, _ = _cube(**cube_kwargs)
    analyzer = MultivariateAnalyzer(cube, n_components, np.arange(cube.shape[0]), method="NNMF")
    analyzer.prefer_torch_nnls = False  # SciPy NNLS: same result on every machine
    analyzer.set_unseeded_fill(method)
    analyzer.reset_seeds()
    for component, spectrum in seeds.items():
        analyzer.set_H_seed(component, np.asarray(spectrum, dtype=np.float64))
    return analyzer


def _cos(a, b) -> float:
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))


# ── building blocks ──────────────────────────────────────────────────────────

def test_nndsvd_spectrum_picks_the_dominant_sign_part():
    v = np.array([0.0, 3.0, 4.0])
    spectrum, weight = nndsvd_spectrum(np.array([1.0, 2.0]), v)
    np.testing.assert_allclose(spectrum, v / 5.0)
    assert weight > 0
    # flipped pair: same spectrum, the sign is arbitrary in an SVD
    flipped, _ = nndsvd_spectrum(-np.array([1.0, 2.0]), -v)
    np.testing.assert_allclose(flipped, v / 5.0)
    # mixed signs: the part with the larger ||u_part|| * ||v_part|| wins
    mixed, _ = nndsvd_spectrum(np.array([2.0, -0.1]), np.array([1.0, -0.2, 0.0]))
    np.testing.assert_allclose(mixed, [1.0, 0.0, 0.0])
    assert nndsvd_spectrum(np.zeros(2), np.zeros(3)) == (None, 0.0)


def test_leading_singular_directions_match_numpy_svd():
    rng = np.random.default_rng(1)
    m = rng.normal(size=(500, 12))
    u, s, vt = leading_singular_directions(m, 4)
    _, s_ref, vt_ref = np.linalg.svd(m, full_matrices=False)
    np.testing.assert_allclose(s, s_ref[:4], rtol=1e-8)
    np.testing.assert_allclose(np.abs(vt), np.abs(vt_ref[:4]), atol=1e-6)
    np.testing.assert_allclose(m @ vt.T, u * s, atol=1e-8)


def test_chunked_singular_values_match_numpy_for_tall_and_wide_matrices():
    rng = np.random.default_rng(3)
    for shape in ((3000, 16), (40, 64)):
        m = rng.normal(size=shape).astype(np.float32)
        sv = singular_values_chunked(m, chunk_rows=257)[:min(shape)]
        np.testing.assert_allclose(sv, np.linalg.svd(m.astype(np.float64), compute_uv=False), rtol=1e-6, atol=1e-6)


def test_effective_rank_matches_the_diagnostics_estimate():
    cube, _ = _smooth_cube()
    analyzer = MultivariateAnalyzer(cube, 4, np.arange(cube.shape[0]), method="NNMF")
    ours = analyzer.estimate_effective_rank()
    reference = effective_rank_from_cube(cube)
    assert ours.k_eff == reference.k_eff == 4
    np.testing.assert_allclose(ours.singular_values, reference.singular_values, rtol=1e-6)
    assert ours.noise_threshold == pytest.approx(reference.noise_threshold)
    assert analyzer.estimate_effective_rank() is ours  # cached per data


def test_candidate_selection_skips_spectra_the_references_can_imitate():
    H = _species(24, 3)
    reference = [H[0], H[1]]
    duplicate = H[0] / np.linalg.norm(H[0])
    new = H[2] / np.linalg.norm(H[2])
    picks = MultivariateAnalyzer.select_residual_candidates(reference, [duplicate, None, new], 1)
    assert [(index, dup) for index, _, dup in picks] == [(2, False)]
    # not enough new candidates: the duplicate is used last, flagged
    picks = MultivariateAnalyzer.select_residual_candidates(reference, [duplicate, new], 2)
    assert [(index, dup) for index, _, dup in picks] == [(1, False), (0, True)]
    # a candidate must also differ from the ones accepted before it
    picks = MultivariateAnalyzer.select_residual_candidates([], [new, new * 2.0, duplicate], 2)
    assert [(index, dup) for index, _, dup in picks] == [(0, False), (2, False)]


# ── the fill ─────────────────────────────────────────────────────────────────

def test_setter_validates():
    analyzer = _analyzer(4, "residual", {})
    assert analyzer.unseeded_fill == "residual"
    analyzer.set_unseeded_fill(" Residual_SVD ")
    assert analyzer.unseeded_fill == "residual_svd"
    with pytest.raises(ValueError):
        analyzer.set_unseeded_fill("nndsvd")
    assert UNSEEDED_FILL_METHODS == ("residual", "residual_svd")


def test_residual_svd_recovers_a_single_missing_species_better_than_the_heuristic():
    cube, H = _cube()
    seeds = {0: H[0] * 100, 1: H[1] * 100, 2: H[2] * 100}
    results = {}
    for method in UNSEEDED_FILL_METHODS:
        analyzer = _analyzer(4, method, seeds, cube=cube)
        before = analyzer.seed_H[:3].copy()
        analyzer.set_up_missing_H_seeds()
        np.testing.assert_array_equal(analyzer.seed_H[:3], before)  # seeds untouched
        results[method] = _cos(analyzer.seed_H[3], H[3])
        assert analyzer.unseeded_fill_log[3]["method"] in {"residual", "residual_svd"}
    assert results["residual_svd"] > 0.99
    assert results["residual_svd"] > results["residual"]


def test_residual_svd_fill_is_deterministic_has_no_zeros_and_seed_scale():
    cube, H = _cube()
    seeds = {0: H[0] * 100, 1: H[1] * 100}
    rows = []
    for _ in range(2):
        analyzer = _analyzer(4, "residual_svd", seeds, cube=cube)
        analyzer.set_up_missing_H_seeds()
        rows.append(analyzer.seed_H[2:].copy())
        for row in analyzer.seed_H[2:]:
            assert row.min() >= RESIDUAL_SVD_FLOOR * row.max() * (1 - 1e-9)
            # scaled like the seeds: same mean as the median seed mean
            assert np.mean(row) == pytest.approx(np.median([np.mean(H[0] * 100), np.mean(H[1] * 100)]))
        log = analyzer.unseeded_fill_log
        assert log[2]["method"] == log[3]["method"] == "residual_svd"
    np.testing.assert_array_equal(rows[0], rows[1])


def test_two_missing_species_are_spanned_by_the_svd_fill():
    cube, H = _cube()
    analyzer = _analyzer(4, "residual_svd", {0: H[0] * 100, 1: H[1] * 100}, cube=cube)
    analyzer.set_up_missing_H_seeds()
    fills = analyzer.seed_H[2:]
    # the two fills span the two missing spectra (each may be a mix of both)
    basis, _ = np.linalg.qr(fills.T)
    for truth in (H[2], H[3]):
        projected = basis @ (basis.T @ truth)
        assert _cos(projected, truth) > 0.98


@pytest.mark.parametrize("method", UNSEEDED_FILL_METHODS)
def test_too_many_components_are_reported_from_the_effective_rank(method):
    cube, H = _smooth_cube()
    analyzer = _analyzer(5, method, {i: H[i] * 100 for i in range(4)}, cube=cube)
    analyzer.set_up_missing_H_seeds()
    assert analyzer.review_component_count() == {"n_components": 5, "k_eff": 4, "filled": [4]}
    # an estimate passed in (e.g. the Diagnostics dialog's, with a noise ROI) wins
    rank = analyzer.estimate_effective_rank()
    rank_5 = type(rank)(**{**rank.__dict__, "k_noise": 5})
    assert analyzer.review_component_count(rank=rank_5) is None


def test_component_count_is_not_reported_without_automatic_fills():
    cube, H = _smooth_cube()
    analyzer = _analyzer(5, "residual", {i: H[i] * 100 for i in range(4)}, cube=cube)
    analyzer.set_H_seed(4, H[0] * 50)  # every component has a user seed
    assert analyzer.review_component_count() is None  # the Diagnostics badge covers this case


def test_component_count_ignores_mean_background_fills():
    cube, H = _smooth_cube()
    analyzer = _analyzer(5, "residual_svd", {i: H[i] * 100 for i in range(4)}, cube=cube)
    analyzer.seed_H_background_flag[4] = True
    analyzer.set_up_missing_H_seeds()
    assert analyzer.unseeded_fill_log == {4: {"method": "background_mean"}}
    assert analyzer.review_component_count() is None


def test_seeds_that_duplicate_each_other_are_reported():
    _, H = _cube()
    analyzer = _analyzer(4, "residual", {0: H[0], 1: H[0] * 1.01, 2: H[2], 3: H[3]})
    report = analyzer.review_component_spectra()
    assert [(e["component"], e["method"], e["status"], e["partner"]) for e in report] == [
        (0, "seed", "duplicate", 1),
        (1, "seed", "duplicate", 0),
    ]
    assert report[0]["max_cosine"] > 0.99


def test_a_fill_that_copies_a_seed_is_reported_as_duplicate():
    _, H = _cube()
    analyzer = _analyzer(3, "residual_svd", {0: H[0], 1: H[1]})
    analyzer.seed_H[2] = H[1] * 3.0
    analyzer.unseeded_fill_log[2] = {"method": "residual_svd"}
    report = analyzer.review_component_spectra()
    assert [(e["component"], e["status"], e["partner"]) for e in report] == [(2, "duplicate", 1)]
    # the seed it copies is not blamed: seeds are only compared with seeds
    assert all(e["method"] != "seed" for e in report)


def test_clean_fill_reports_ok_and_seed_replaces_fill_log():
    cube, H = _cube()
    analyzer = _analyzer(4, "residual_svd", {i: H[i] * 100 for i in range(3)}, cube=cube)
    analyzer.set_up_missing_H_seeds()
    report = analyzer.review_component_spectra()
    assert [(e["component"], e["status"]) for e in report] == [(3, "ok")]
    analyzer.set_H_seed(3, H[3] * 100)  # the user seeds it after all
    assert 3 not in analyzer.unseeded_fill_log
    assert analyzer.review_component_spectra() == []
    analyzer.reset_seeds()
    assert analyzer.unseeded_fill_log == {}


@pytest.mark.parametrize("method", UNSEEDED_FILL_METHODS)
def test_mean_filled_background_is_not_mistaken_for_a_duplicate(method):
    cube, H = _cube()
    analyzer = _analyzer(5, method, {0: H[0] * 100, 1: H[1] * 100, 2: H[2] * 100}, cube=cube)
    analyzer.seed_H_background_flag[4] = True  # background component without a seed
    analyzer.set_up_missing_H_seeds()
    assert analyzer.unseeded_fill_log[4] == {"method": "background_mean"}
    report = analyzer.review_component_spectra()
    assert 4 not in [e["component"] for e in report]
    assert [(e["component"], e["status"]) for e in report] == [(3, "ok")]


def test_residual_heuristic_fill_is_unchanged():
    """The default keeps the pre-v0.9.11 per-component heuristic, byte for byte."""
    cube, H = _cube()
    seeds = {0: H[0] * 100, 1: H[1] * 100}
    analyzer = _analyzer(4, "residual", seeds, cube=cube)
    analyzer.set_up_missing_H_seeds()
    reference = _analyzer(4, "residual", seeds, cube=cube)
    for component in (2, 3):
        reference.set_up_residual_or_random_H_seed(component)
    np.testing.assert_array_equal(analyzer.seed_H, reference.seed_H)


def test_no_seeds_at_all_fills_from_the_data_itself():
    cube, H = _cube()
    analyzer = _analyzer(4, "residual_svd", {}, cube=cube)
    analyzer.set_up_missing_H_seeds()
    assert all(analyzer._has_seed_signal(row) for row in analyzer.seed_H)
    assert {v["method"] for v in analyzer.unseeded_fill_log.values()} == {"residual_svd"}


# ── GUI wiring ───────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def manager():
    from PyQt5 import QtWidgets
    import pyqtgraph as pg

    from hs_mosaic.widgets.analysis_manager import AnalysisManager
    from hs_mosaic.widgets.roi_manager_pg import ROIManager

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    mgr = AnalysisManager(ROIManager(pg.ImageView()))
    yield mgr
    del app


def test_row_swaps_between_seed_free_init_and_unseeded_fill(manager):
    from PyQt5 import QtCore

    manager.nnmf_radio.setChecked(True)
    manager._sync_analysis_mode_controls()
    combo = manager.unseeded_fill_dropdown
    assert [combo.itemData(i) for i in range(combo.count())] == list(UNSEEDED_FILL_METHODS)
    for i in range(combo.count()):
        assert len(combo.itemData(i, QtCore.Qt.ToolTipRole)) > 40

    manager.custom_init_check.setChecked(True)
    assert manager.init_option_stack.currentIndex() == 1
    assert combo.isEnabled() and not manager.seed_free_init_dropdown.isEnabled()
    manager.custom_init_check.setChecked(False)
    assert manager.init_option_stack.currentIndex() == 0
    assert not combo.isEnabled() and manager.seed_free_init_dropdown.isEnabled()
    manager.custom_init_check.setChecked(True)


def test_dropdown_and_preset_setter_drive_the_analyzer(manager):
    combo = manager.unseeded_fill_dropdown
    combo.setCurrentIndex(combo.findData("residual_svd"))
    assert manager.mv_analyzer.unseeded_fill == "residual_svd"
    assert "Residual SVD" in combo.toolTip()
    manager.set_unseeded_fill("bogus")
    assert combo.currentData() == "residual"
    assert manager.mv_analyzer.unseeded_fill == "residual"
    manager.set_unseeded_fill("RESIDUAL_SVD")
    assert manager.mv_analyzer.unseeded_fill == "residual_svd"


def test_review_text_names_the_problem():
    from hs_mosaic.widgets.analysis_manager import AnalysisManager

    lines = AnalysisManager.describe_spectra_review([
        {"component": 4, "method": "residual_svd", "status": "duplicate", "eta": 0.03, "max_cosine": 0.99, "partner": 1},
        {"component": 5, "method": "residual", "status": "no_signal", "eta": 0.6, "max_cosine": 0.4, "partner": 0},
        {"component": 2, "method": "seed", "status": "duplicate", "eta": 0.05, "max_cosine": 0.7, "partner": 0},
        {"component": 3, "method": "residual_svd", "status": "ok", "eta": 0.7, "max_cosine": 0.2, "partner": 0},
    ])
    assert len(lines) == 3
    assert "Component 5" in lines[0] and "same spectrum as Component 2" in lines[0]
    assert "pull it apart" in lines[0]  # seeded NNMF: only the start is a duplicate
    assert "noise" in lines[1]
    assert "your seed" in lines[2] and "combination" in lines[2]
    fixed = AnalysisManager.describe_spectra_review(
        [{"component": 4, "method": "residual", "status": "duplicate", "eta": 0.05, "max_cosine": 0.99, "partner": 1}],
        fixed_h=True,
    )
    assert "only separate it at very high SNR" in fixed[0] and "20x" in fixed[0]
    count = AnalysisManager.describe_component_count({"n_components": 6, "k_eff": 5, "filled": [3, 5]})
    assert len(count) == 1 and "6 components" in count[0] and "about 5 directions" in count[0]
    assert "Component 4, Component 6" in count[0]
    assert AnalysisManager.describe_component_count(None) == []


def test_review_dialog_can_cancel_the_run(manager, monkeypatch):
    from PyQt5 import QtWidgets

    monkeypatch.setattr(
        manager.mv_analyzer, "review_component_spectra",
        lambda: [{"component": 1, "method": "residual_svd", "status": "duplicate",
                  "eta": 0.02, "max_cosine": 0.99, "partner": 0}],
    )
    monkeypatch.setattr(manager.mv_analyzer, "review_component_count", lambda rank=None: None)
    shown = []

    def fake_exec(box):
        shown.append(box.informativeText())
        return 0  # closed without choosing: clickedButton() stays None

    monkeypatch.setattr(QtWidgets.QMessageBox, "exec_", fake_exec)
    assert manager._confirm_component_spectra_review() is False
    assert shown and "nearly the same spectrum" in shown[0]
    assert "reducing the component count" not in shown[0]  # duplicates alone say nothing about the count

    monkeypatch.setattr(
        manager.mv_analyzer, "review_component_count",
        lambda rank=None: {"n_components": 4, "k_eff": 3, "filled": [3]},
    )
    shown.clear()
    assert manager._confirm_component_spectra_review() is False
    assert "reducing the component count to about 3" in shown[0]
    monkeypatch.setattr(manager.mv_analyzer, "review_component_count", lambda rank=None: None)

    monkeypatch.setattr(manager.mv_analyzer, "review_component_spectra", lambda: [])
    shown.clear()
    assert manager._confirm_component_spectra_review() is True
    assert not shown  # nothing to report: no dialog
