# NNMF and NNLS modes

This page explains the multivariate modes used by the GUI from two angles at once:

- the intuitive picture needed to understand what the modes are doing,
- the mathematical model actually implemented by the software.

For the more workflow-oriented explanation, see [02 Analysis modes](../tutorials/02_analysis_modes.md). Numbered citations like [5] resolve to the [References](#references) section at the end of the page.

## Why these modes are needed

Hyperspectral CRS, CARS, SRS, Raman, or fluorescence stacks are usually recorded as many grayscale slices across a spectral axis [1, 2]. Looking at dozens of slices one by one is slow and often misleading because the relevant information is spread across the whole stack.

The two mode families this page covers are NNMF (non-negative matrix factorization, which fits component spectra and their maps simultaneously, defined in [Data layout](#data-layout) below) and NNLS (non-negative least squares, which keeps given spectra fixed and fits only the maps, in [Fixed-H NNLS](#fixed-h-nnls)).

The point of multivariate analysis here is not only dimensionality reduction in the abstract. It is a practical reorganization of the stack into a small set of spectral patterns, a matching set of spatial maps, and a false-color view that makes the dominant structures easier to inspect in one image. The raw stack is largely redundant or background-dominated; the analysis modes compress it into a smaller number of components that can be inspected as spectra and maps [3].

## Data layout

The image stack is reshaped into a 2D data matrix

$$
X \in \mathbb{R}_{\ge 0}^{n_\mathrm{pixels} \times n_\mathrm{channels}}
$$

where each row is one pixel spectrum and each column is one spectral channel.

In the NNMF and NNLS-based modes, the target factorization is

$$
X \approx W H
$$

with

- $W \in \mathbb{R}_{\ge 0}^{n_\mathrm{pixels} \times n_\mathrm{components}}$: spatial maps or abundances (how much of each component is present in each pixel),
- $H \in \mathbb{R}_{\ge 0}^{n_\mathrm{components} \times n_\mathrm{channels}}$: component spectra.

This is the canonical NNMF model [4, 5, 6]. In the GUI:

- each row of `H` is shown as a spectrum,
- each column of `W` is reshaped back into an image,
- the result viewer combines selected `W` maps into false-color composite images.

`H` carries spectral behavior, `W` carries where that behavior occurs spatially [3].

There is a component-wise scale ambiguity in NNMF [5, 6]: for any positive constant \(a\), replacing one component by \(a W_i\) and \(H_i / a\) leaves that component's contribution unchanged. This is why normalized generated `W` seeds are valid for seeded NNMF: both `W` and `H` remain free during fitting, so the optimizer can adapt the matching `H` row to the normalized `W0` scale. The GUI uses this convention for seeded NNMF initialization: generated `W0` maps are normalized to a comparable unit maximum, while `H0` spectra keep the spectral/count scale from ROIs, files, Gaussian models, or seed pixels unless **Normalize H spectra to unity** is enabled.

When **Normalize H spectra to unity** is enabled, each completed `H0` row is scaled by its own maximum before W-seed reconstruction and analysis. This can make seed spectra from different sources comparable by shape. For seeded NNMF the scale ambiguity means the fit can still adapt the matching `W/H` scale during optimization. For fixed-H NNLS the selected `H` scale is part of the fixed model, so the fitted `W` coefficients should be interpreted relative to the normalized basis.

### H seed unity scaling in practice

The unity scaling option is applied after the GUI has completed the `H0` seed matrix. This includes spectra from spatial ROIs, imported spectra, Gaussian spectral information, seed pixels, and residual fallback spectra for missing components.

For every component row:

1. invalid values are replaced by zero and negative values are clipped to zero,
2. the original row maximum is stored as that component's H scale factor,
3. the row is divided by that maximum so the seed spectrum has max=1.

The normalized `H0` is the matrix used for H-based W-map reconstruction and for the analysis initialization. The original per-component maxima are kept as metadata under `h_seed_unity_scale_factors`. In the result viewer, enable **Show H Scales** to display these stored maxima when they are available.

This bookkeeping matters because the same plotted spectrum can represent different coefficient conventions:

- in seeded NNMF, `W` and `H` are both updated, so the optimizer can move the final scale between them;
- in fixed-H NNLS, `H` is locked, so the fitted `W` coefficients are relative to the exact fixed `H` scale;
- in 4D fixed-H analysis, the display-slice seed basis and its scale metadata are reused for every slice so per-slice maps use the same `H` convention;
- in fast 4D NNMF/NNLS hybrid mode, NNMF first fits a reference-slice `H`; subsequent slices use that fitted reference `H` for NNLS, so the initial seed scale factors are no longer the fixed basis scale after the reference fit.

## PCA

### Intuition

PCA does not try to find chemically pure components. It asks a different question:

> Along which spectral directions does the dataset vary the most?

Geometrically, PCA is a rotation of the coordinate system. Instead of describing each pixel by the original spectral channels, it creates new axes (the principal components) that point along the strongest variance directions in the data; the axes are orthogonal, meaning mutually perpendicular, so no two of them describe the same variation twice [7, 8, 9].

The first principal component explains the largest variance, the second explains the largest remaining variance under the orthogonality constraint, and so on. PCA is useful for:

- fast inspection of an unknown dataset,
- detecting dominant gradients and correlations,
- estimating how many major patterns are present,
- spotting artifacts that affect many channels together.

### Model

Before PCA, the GUI standardizes each spectral channel [9]:

$$
Z_{p,j} = \frac{X_{p,j} - \mu_j}{\sigma_j}
$$

It then estimates

$$
Z \approx T P
$$

where:

- `P` contains the principal component spectra (loadings),
- `T` contains the corresponding pixel scores.

This is the standard score–loading decomposition that traces back to Pearson [8] and is treated thoroughly in Jolliffe [9].

### Interpretation in this project

PCA is often a very good first look, but it has important limitations for chemical interpretation:

- the components are orthogonal by construction, not chemically independent,
- negative values are allowed,
- one molecular signature can be split over several components,
- strong non-chemical correlations can dominate the leading components.

PCA often reveals the important resonances, but it can mix chemistry with gradients, split one resonance across several components, and produce signed outputs that are awkward to interpret physically [3]. Use PCA when you want a diagnostic or an initial estimate, not when you need strictly non-negative abundance-like maps.

## Random NNMF

### Intuition

NNMF replaces the PCA rotation picture with an additive mixing picture:

> Each pixel spectrum is approximated as a non-negative sum of a few non-negative component spectra.

That is often easier to interpret for imaging data because intensities and abundances are naturally non-negative. The decomposition is described as parts-based [4, 10]: the model builds each pixel from additive contributions only, without sign cancellation.

Historically, this class of methods was used under the name *positive matrix factorization* [11] before Lee and Seung made it widely known [4, 12].

### Model

Random NNMF solves

$$
W, H = \arg\min_{W \ge 0,\; H \ge 0} \left\| X - W H \right\|_F^2
$$

starting from unguided initial matrices [6, 12].

The result is exploratory:

- spectra and maps are both discovered from the data,
- no seed information is enforced,
- different initializations can lead to different local optima.

The quantity NNMF minimizes is the Frobenius cost, which is simply the summed squared mismatch between the data and the reconstruction `W H` over all pixels and channels. This optimization is non-convex jointly in `W` and `H` [5, 6]: the cost surface has many valleys rather than one, so the solver is only guaranteed to land in *some* valley (a local minimum), not the best one. This is why initialization (seeded NNMF below) matters in practice.

### Seed-free starts

With **Custom initialization** off, the **Seed-free init** dropdown picks the starting matrices. The names follow `sklearn.decomposition.NMF(init=...)`:

| Option | Start | Notes |
|---|---|---|
| Random | non-negative random `W`, `H` (fixed random seed) | No assumption about the data; different seeds can reach different local minima. Default, and the only option before v0.9.11. |
| NNDSVD | positive parts of the leading singular vectors of `X` (Nonnegative Double SVD) [17] | Deterministic; about half of the entries start at exactly zero. Multiplicative updates (`mu`) release those zeros only slowly, so the result stays close to the start: crisp, sparse maps, but not necessarily correct spectra (see below). `cd` releases the zeros within a few iterations. |
| NNDSVDa | NNDSVD with zeros replaced by the mean of `X` | Meant for data scaled to about 1. On raw intensities the mean is far larger than the SVD values, so the fill swamps the start. With `cd`, or scikit-learn `mu` (CPU only), the fit can stop after a few iterations at a poor result; PyTorch `mu` needs thousands of iterations. Not recommended on raw counts. |
| NNDSVDar | NNDSVD with zeros replaced by small random values (about 1/100 of the mean of `X`) | On raw intensities this fill is still large next to the SVD values, so the start is a strongly randomised NNDSVD; results depend on the intensity scale. |

The NNDSVD-family start is computed once on the CPU and passed to the solver as a custom init, so the PyTorch and scikit-learn backends start from the same matrices; it needs at most as many components as there are spectral channels. Random keeps the backend's own random start (PyTorch: uniform numbers; scikit-learn: scaled absolute normal numbers) and is rebuilt with the same generator only to display it. The GUI shows every start: the seed inspector (**Preview start…**, or automatically when a seed-free run starts) displays its W maps and H spectra, and the result viewer's **Show Seeds** overlays its H spectra.

**Crisp is not the same as correct.** On the synthetic quickstart stack (k = 5, checked against the ground-truth spectra and maps, GUI defaults `mu` / 500 iterations), NNDSVD produced the crispest maps (near-black backgrounds, best recovery of the small mutant beads) but its spectra were further from the true ones than Random's (mean cosine 0.85 vs 0.93; Random beat NNDSVD on spectra for all 10 seeds tried), the background map had holes under the beads, and its fit error was the highest of the four starts. The look comes from the start: its zero pattern acts as a support constraint while `mu` slowly releases it. Runs continued to full convergence (`cd`) all reached the same reconstruction error, the rank-5 SVD bound, yet unmixed very differently (mean spectral cosine 0.94 for Random, 0.83 for NNDSVD), so a lower error does not identify the better decomposition. A seed-free start, SVD-based or not, follows variance in the data, not chemistry; it does not replace seeded NNMF on difficult data.

### Interpretation in this project

Random NNMF is useful when no reliable prior spectra exist yet. It is usually easier to interpret than PCA (additive non-negative components rather than signed orthogonal directions), but it is still not guaranteed to find the chemically preferred decomposition.

In practice it works best as:

- a first non-negative exploratory pass,
- a source of candidate result components that can later be imported back as seeds,
- a comparison point against seeded NNMF.

## Seeded NNMF

![NNMF schematic: the data matrix X is approximated as the product of a spatial map matrix W and a spectral basis matrix H.](../assets/images/nnmf_scheme.png)

### Intuition

Seeded NNMF keeps the same non-negative matrix factorization model but starts from prior knowledge instead of random guesses. The question becomes:

> If I already have a rough idea what some spectra or maps should look like, can the algorithm refine them while still adapting to the data?

This matters most for difficult CRS data: if resonances overlap strongly or the signal-to-background ratio is poor, unguided methods can mix components, but a seeded decomposition can be steered toward the desired clustering [3].

### Model

The optimization target stays the same:

$$
W, H = \arg\min_{W \ge 0,\; H \ge 0} \left\| X - W H \right\|_F^2
$$

but the solver starts from user-guided seeds

$$
W \leftarrow W_0,\qquad H \leftarrow H_0
$$

and then updates both matrices. The seeds are not hard constraints; they are informed initial conditions:

$$
X \approx W_0 H_0 \quad \longrightarrow \quad X \approx W^* H^*
$$

Because the cost surface has many local minima [5, 6], the choice of `W0` and `H0` determines which local minimum the solver reaches. That is the reason seeding matters on hard data: the starting point decides which valley the solver rolls into (its basin of attraction).

### What can become a seed

`H0` can come from:

- ROI average spectra,
- imported spectra,
- Gaussian resonance models,
- previous result spectra,
- spectral information entered in the GUI.

`W0` can come from:

- fixed W seeds,
- imported result maps,
- background maps,
- or from one of the H-driven W-seed estimation modes.

### W-seed modes

If only a spectral seed is available, the GUI estimates `W0` from the data and the current `H0`. The active W-seed mode decides how:

- `nnls`: coefficient maps from a non-negative least-squares fit,
- `selective_score`: a heuristic map based on target projection and competition against other seeded spectra,
- `h_weighted`: a legacy channel-weighted image heuristic, weights each channel with exponentially scaled `H0`
- `average`: average image fallback,
- `empty`: almost neutral homogeneous fallback.

The important separation is:

- missing or incomplete `H` is discovered from the current basis through the residual-based seed logic,
- once a usable `H` exists, the final `W` seed for that component is built with the selected W-seed mode.

So the basis finding and the W-map construction are related, but they are not the same step.


See the [seed building flow diagram](../tutorials/03_seeds_spectral_and_spatial.md) for an at-a-glance overview of how seeds are assembled.

#### Picking `nnls` vs `selective_score`

`nnls` is the most aggressive option: for every pixel it solves a full non-negative least-squares fit against *all* seeded spectra at once, so it pushes the decomposition toward **maximum unmixing**. Each pixel is explained by as few components as possible, and overlap is resolved by assigning the contribution to whichever seeded spectrum fits the residual best. This makes `nnls` the right default when components are expected to be **spatially separable** (different chemistries living in different pixels) and you want clean, near-binary abundance maps as the starting point for NNMF.

`selective_score` is the softer alternative. It still favors the target spectrum, but it down-weights pixels that *also* score well against competing seeded spectra, instead of forcing one winner per pixel. This makes it the right choice when **mixing across pixels is physically expected** (e.g. lipids and protein co-localized inside the same cell, or a fluorophore mixture inside a single voxel), and a pixel can legitimately carry several components at once. `nnls` in that situation tends to over-separate: pixels with a real mixture get assigned almost entirely to one component, which the subsequent NNMF then has to undo.

A simple rule of thumb:

- Components live in different pixels → `nnls`.
- Components share pixels by design → `selective_score`.
- You can't tell yet → try `nnls` first and inspect the W maps; if the maps look implausibly clean and disjoint compared to what you expect biologically, switch to `selective_score` for the seeding step.

This only affects the *seed* given to NNMF. The final fitted `W` after seeded NNMF can still recover mixed pixels because both `W` and `H` are updated during the fit; the choice mostly determines which local optimum the optimizer converges to.

### Residual-based H seed fallback

When a component has no usable `H0` spectrum, the GUI tries to estimate one from the residual that is not explained by the already seeded components:

1. Build a basis from the existing non-empty `H0` rows.
2. Choose the component's working data. Background components use raw data. Other components use processed/background-subtracted data unless their **Use subtracted data** setting says to use raw data.
3. Solve a non-negative least-squares fit of the existing basis against each pixel spectrum.
4. Subtract that fitted signal from the working data and keep the positive residual.
5. Select strong residual pixels, optionally using the score-based metric to prefer spectra that are not already well described by the current basis.
6. Normalize candidate residual spectra by their own maxima, average them, smooth the average, and clamp it positive.
7. Rescale the new spectrum to the amplitude scale of the existing `H0` basis where possible.

If this residual estimate is not usable, the older random smooth fallback is used. In fixed-H NNLS, this residual-filled `H` becomes part of the locked spectral basis, so it should be treated as an emergency fallback rather than as a trusted reference spectrum.

### Residual SVD fill

The **Unseeded fill** dropdown (shown in place of **Seed-free init** while **Custom initialization** is on) chooses how missing `H0` rows are built. **Residual heuristic** is the procedure above and the default. **Residual SVD** fills all missing rows together:

1. Fill background-flagged components that have no seed with the mean spectrum, as above.
2. Fit every existing `H0` row to the (W-seed-downsampled) working data by NNLS and keep the residual `R = X − A H0`. Unlike the heuristic it is *not* clipped at zero: clipping would turn zero-mean noise into a positive offset that looks like a flat component.
3. Take the leading singular directions of `R` (the whole image rather than the heuristic's 16 worst-explained pixels or blocks) and turn each into a non-negative spectrum with the NNDSVD sign rule [17]: of the positive and the negative part, keep the one with the larger norm product.
4. Visit the directions from strongest to weakest and give each missing component the next direction that the existing spectra cannot imitate (separability `eta ≥ 0.10`, see [Unmixing diagnostics](unmixing_diagnostics.md)). A direction below that is skipped, and only used, flagged, when nothing else is left.
5. Lift zero channels to 1 % of the spectrum's maximum (multiplicative updates cannot grow an exact zero), and rescale to the amplitude of the existing seeds.

The SVD does not unmix: with one missing species its direction is that species, but with several missing species each direction is a mixture of them. Seeded NNMF then separates them; Fixed-H NNLS (which uses the fill to complete missing spectra in 4D series) keeps the mixture, so seed every component there. On the synthetic quickstart stack (k = 5, three or four components seeded with the true spectra, `mu` / 500 iterations) the SVD fills were usually closer to the true missing spectra than the heuristic's (e.g. cosine 0.93 vs 0.85 for the protein-like component), and faster when several rows are missing (one NNLS fit instead of one per row), but after the full NNMF the two were within a few percent of each other, each ahead in some cases. That is why the heuristic stays the default; use Residual SVD when the heuristic's few-pixel average is visibly noisy or its smoothing (Gaussian, sigma 5 channels) blurs narrow peaks.

### Components already described by the others

Before a seeded or fixed-H run, the GUI checks the final `H0` set for components that add nothing new and asks before continuing:

- **A near-duplicate.** A component whose separability `eta` against all other spectra is below 0.10 can be imitated by them; the dialog names the most similar component and the cosine. For your own seeds this compares seeds with seeds (e.g. two ROIs drawn on the same material); for automatically filled rows it compares against everything. In seeded NNMF this is a warning about the start (the fit may still pull the components apart, or split one species between them); in fixed-H NNLS the spectra stay as they are, so such components cannot be told apart and their maps amplify noise by about `1/eta`.
- **More components than the data supports.** When components were filled automatically and the component count exceeds the data's effective rank `K_eff` (the number of singular values above the Marchenko–Pastur noise edge, see [Unmixing diagnostics](unmixing_diagnostics.md)), the filled components may have nothing real to describe and end up fitting noise or the error of another seed. The check uses the Diagnostics dialog's estimate when it has been computed (it can use a noise ROI), otherwise the same estimate from the Immerkaer noise level. It deliberately looks at the data, not at the residual of the seeds: real seeds (ROI means, slightly shifted references) leave structured residual that would pass any residual noise test, and the residual of an NNLS fit has more strong directions than there are missing species. The Immerkaer estimate is conservative on finely textured data, so `K_eff` errs low there; when all components have your own seeds, the count is left to the Diagnostics badge.
- **Nothing left at all.** When the residual heuristic finds no unexplained signal and falls back to a random spectrum, that component is reported too.

Mean-spectrum background fills are left out of these checks, because the data mean is a mix of every species by construction. The `eta < 0.10` cut is the diagnostics' fixed "effectively not separable at realistic SNR" level: at very high SNR two such spectra can still be unmixed, so treat a duplicate warning for your own seeds as a prompt to check, not as proof. The same separability numbers appear in the **Diagnostics…** badge and the seed window; the dialog only interrupts for the critical cases.

### Spectral information and W overwrite

The **Overwrite existing W with H-based map** option controls whether W maps that came from spectral information are kept or replaced.

When overwrite is enabled and a component already has a valid `H0`, the spectral-info W image is not used as the final `W0`. The GUI rebuilds that component's spatial map from `H0` with the selected W-seed mode. With the NNLS W-seed mode, this is an abundance map fitted from the fixed seed basis.

In that situation, spectral-info parameters such as resonance center, width, amplitude, and seed-pixel count usually do not shape the final W map. The main exception is the **Use subtracted data** flag, which can still choose raw versus processed/background-subtracted data for H-based W estimation and residual H-seed estimation. Spectral information can also still matter when it is used to create a missing H seed before the H-based W map is rebuilt.

Disable overwrite when the W image gathered from spectral information should remain the actual spatial seed for seeded NNMF. In fixed-H NNLS mode, the GUI forces overwrite on because the final `W` map must be rebuilt from the fixed `H0` basis rather than kept from the spectral-information image.

Generated `W0` maps are normalized per component before seeded NNMF starts. This includes NNLS abundance-map seeds and image-derived fallback seeds. The normalization is only an initialization convention: the NNMF solver can still rescale each W/H component pair during fitting because it updates both matrices.

The separate **Normalize H spectra to unity** option applies the same shape-first idea to `H0` spectra. It is most useful when seed spectra come from different sources with incompatible amplitudes. In 4D analysis, the normalized display-slice seed basis is reused for the per-slice W reconstruction or seeded NNMF initialization, so slices are not mixed between absolute and normalized H scales.

### Why seeded NNMF is often the most practical mode

Seeded NNMF is usually the most useful mode when you already know something about the sample, but do not want to freeze the spectral basis completely.

This is especially valuable when:

- two resonances overlap spectrally,
- background needs one or more dedicated components,
- some components are weak,
- you want the decomposition to follow known labels or ROIs,
- PCA or random NNMF gave only a rough first estimate.

This is also the mode where the GUI's custom seed logic matters most. It can take spectral priors, ROI averages, background information, and W-map hints and turn them into an initialization that is much more stable than random NNMF on difficult data.

## Fixed-H NNLS

### Intuition

Fixed-H NNLS is the strictest seeded mode. Once you trust the spectra, you stop asking the algorithm to discover new spectral shapes and ask only:

> How much of each fixed spectrum is present in each pixel?

That is a pure abundance-fit problem. It is especially useful when you want stable spectra across slices, time points, or different fields of view.

### Model

Fixed-H NNLS solves only for `W`:

$$
W = \arg\min_{W \ge 0} \left\| X - W H_{\mathrm{seed}} \right\|_F^2
$$

For each pixel spectrum \(x_p\):

$$
w_p = \arg\min_{w_p \ge 0} \left\| x_p - w_p H_{\mathrm{seed}} \right\|_2^2
$$

This is the classical non-negative least-squares problem. The textbook solution is the Lawson–Hanson active-set algorithm [13], which solves it exactly by tracking which coefficients are clamped at zero and which are free; SciPy's `nnls` is a direct implementation [13]. The GUI's optional PyTorch backend instead uses an iterative gradient method with FISTA acceleration [14, 15] (each step moves downhill on the cost and clips negatives to zero; the acceleration reuses momentum from previous steps), which is approximate but significantly faster on GPU for large pixel counts. FISTA in its basic form does not decrease the cost at every single step and can oscillate when spectra are nearly collinear; restart schemes that damp these oscillations are well established [16] and are a natural extension of the current backend.

Because `H_seed` is fixed, the fitted `W` in fixed-H NNLS is not just a seed-scale convention. The NNMF scale ambiguity is only harmless when both sides of a component pair can be rescaled together. In fixed-H NNLS, rescaling `W` alone changes \(W H_{\mathrm{seed}}\) and therefore changes the fit. Internally, these fixed-H NNLS coefficients should remain on their fitted scale rather than being normalized to unit maximum. Display and export scaling can still be applied afterward for visualization.

### Interpretation in this project

This mode is ideal when:

- the reference spectra are already trusted,
- you want comparable abundance maps across z or time,
- you do not want the spectral basis to drift between slices,
- you want the most controlled seeded analysis.

In 4D workflows this is often the cleanest way to reuse one spectral basis and solve only for the changing spatial maps.

One practical consequence is important for image interpretation: fixed-H NNLS can be more accurate in the sense that each pixel is fitted very strictly against the trusted basis, but the displayed maps can look grainier or more speckled than NNMF maps. The false-color composite may therefore look less smooth even when the coefficient estimates are scientifically the more defensible result. In this project, visual smoothness and numerical faithfulness should not be confused automatically.

## Solver-level numerical details

This section collects the implementation-level notes that affect reproducibility and how to compare results against other NNMF/NNLS implementations.

### Non-negativity, exact zeros, and the MU init `eps` lift

The NNMF constraint is

$$
W \ge 0, \qquad H \ge 0,
$$

not strictly positive [4, 5, 6]. **Exact zeros are valid** in the data `X`, in the seeds `W0` and `H0`, and in the fitted factors `W` and `H`. Zero entries simply mean "no contribution from this component at this pixel/channel". The GUI preserves zeros in the loaded image and in user-supplied seeds.

The only place this needs a caveat is the choice of NNMF solver. The GUI exposes two solvers via scikit-learn (`mu`, `cd`), with an optional PyTorch backend for `mu`.

- **Multiplicative updates (`mu`).** Each iteration multiplies the current `W` and `H` by a non-negative ratio [4, 12]:

  $$
  W \leftarrow W \odot \frac{X H^\top}{W H H^\top + \varepsilon}, \qquad
  H \leftarrow H \odot \frac{W^\top X}{W^\top W H + \varepsilon}.
  $$

  An entry that is **exactly zero at initialization** stays zero forever, because every update multiplies it by zero. This zero-stuck-zero property is intrinsic to MU and has been noted since the original Lee–Seung derivation [4, 6, 12]. To avoid the trap, MU custom inits are lifted to `>= eps` (a small machine-scale constant) right at the solver boundary. The lift only touches the matrix that is handed to the solver; the analyzer's stored `seed_W` and `seed_H` and the loaded image data are not modified. During iteration MU can still drive entries down toward zero, so the final `W` and `H` are free to contain genuine zeros; the lift exists only to give MU a non-zero starting point from which to update.

- **Coordinate descent (`cd`).** Each entry is updated by an additive step that can move it off zero, so an exact zero at initialization is not a fixed point [5]. CD inits are passed to the solver unchanged.

- **NNLS abundance fits** (used by the `nnls` W-seed mode and by Fixed-H NNLS). These are additive projected-gradient or active-set solvers [13, 14], so they have no zero-stuck-zero issue. Zero abundances are valid results and are not lifted.

Practical consequence: a seed (`W0` or `H0`) with legitimate zero entries is fine. The GUI's own seed builders still emit strictly positive seeds because they are designed for MU initialization, but a user-provided seed that contains zeros (for instance an externally computed abundance map, or an `H` spectrum with truly silent spectral channels) is accepted as-is and only lifted internally if MU is the selected solver. CD and NNLS see the seed exactly as you provided it.

### Convergence criteria

The iterative solvers stop when *either* a relative-improvement criterion is met *or* an iteration budget is exhausted. The exact criterion depends on which backend is used.

#### NNMF: multiplicative updates (PyTorch backend)

After each iteration the Frobenius reconstruction error is **not** computed: that would force a GPU↔CPU synchronization on every step. Instead the error is sampled every `track_error_every` iterations (default `10`). Letting \(E_k\) denote the residual at the \(k\)-th sampled iteration,

$$
E_k = \left\| X - W_k H_k \right\|_F,
$$

the solver stops at the first sampled iteration where

$$
\frac{E_{k-1} - E_k}{\max(E_{k-1},\, \varepsilon)} \;\le\; \mathrm{tol},
$$

with default `tol = 1e-4` and default `max_iter = 1000`. This compares against the *previous sample*, not the previous iteration, so `tol = 1e-4` here means "≤ 0.01 % relative improvement across a 10-iteration window", which is a slightly stricter test than the same `tol` interpreted per-iteration. If you compare convergence behavior against another implementation, this is worth keeping in mind.

#### NNMF: scikit-learn backend (`mu` and `cd`)

The scikit-learn backend uses its own internal stopping rule, parameterized by `tol` (default `1e-4`) and `max_iter` (default `1000`). The criterion is documented in [`sklearn.decomposition.NMF`](https://scikit-learn.org/stable/modules/generated/sklearn.decomposition.NMF.html); the GUI does not modify it. Reported `n_iter` values are therefore not directly comparable between the PyTorch-MU and scikit-learn paths for the same `tol`.

#### NNLS: PyTorch FISTA backend

Each pixel chunk is solved with projected gradient + FISTA acceleration [14, 15]. Convergence is checked every 10 iterations:

$$
\frac{\| a^{(k+1)} - a^{(k)} \|_2}{\| a^{(k)} \|_2 + \varepsilon} \;\le\; \mathrm{tol},
$$

with default `tol = 1e-4` and default `max_iter = 1000`. Chunks that fail to meet the criterion within the iteration budget return their last iterate; the fit summary reports the per-chunk iteration counts and the maximum across chunks so non-convergence is visible.

#### NNLS: SciPy backend

The SciPy backend uses [`scipy.optimize.nnls`](https://docs.scipy.org/doc/scipy/reference/generated/scipy.optimize.nnls.html), the Lawson–Hanson active-set algorithm [13]. It has no `tol` parameter, only an iteration limit (`max_iter`, default `1000`). It either reaches the exact solution of the constrained fit within the budget (the KKT optimum, the point where no allowed change can reduce the cost further) or returns the best iterate found.

#### Practical recommendation

For publication-grade runs:

- Start with the defaults (`tol = 1e-4`, `max_iter = 1000`).
- Inspect the fit summary after the analysis. If `n_iter` is at the cap or `max_chunk_iter` equals `max_iter` for NNLS, raise `max_iter` and re-run; the result was iteration-limited, not tolerance-limited.
- Tighten `tol` only when the reconstruction error is still visibly decreasing at the iteration cap.

## Practical choice

The modes are best viewed as a progression of prior knowledge:

- `PCA`: discover variance directions.
- `Random NNMF`: discover non-negative additive components.
- `Seeded NNMF`: guide the decomposition but still let spectra adapt.
- `Fixed-H NNLS`: keep spectra fixed and solve only abundances.

For difficult CARS data, the practical conclusion from the thesis [3] still holds up well:

- PCA and random NNMF are very useful first passes,
- seeded NNMF is usually the strongest general-purpose mode when prior information exists,
- fixed-H NNLS is the most stable mode once the spectral basis is considered trustworthy.

## References


1. Branko Vukosavljevic et al., "Vibrational spectroscopic imaging and live cell video microscopy for studying differentiation of primary human alveolar epithelial cells," *Journal of Biophotonics* 12(6), e201800052, 2019. DOI: [10.1002/jbio.201800052](https://doi.org/10.1002/jbio.201800052). Example application of CRS imaging with biologically meaningful spectral separation.
2. Chi Zhang, Delong Zhang, and Ji-Xin Cheng, "Coherent Raman Scattering Microscopy in Biology and Medicine," *Annual Review of Biomedical Engineering* 17, 415–445, 2015. DOI: [10.1146/annurev-bioeng-071114-040554](https://doi.org/10.1146/annurev-bioeng-071114-040554). Broader motivation for CRS imaging in biological and clinical settings.
3. Christian Pilger, *Development of novel Optics and Analysis Tools for enhancing Biomedical Imaging by Coherent Raman Scattering*, PhD thesis, University of Bielefeld, 2019. Available via the Bielefeld PUB repository ([pub.uni-bielefeld.de](https://pub.uni-bielefeld.de/)). Group-specific CRS and analysis context, including the seeded-NNMF reasoning.
4. Daniel D. Lee and H. Sebastian Seung, "Learning the parts of objects by non-negative matrix factorization," *Nature* 401(6755), 788–791, 1999. DOI: [10.1038/44565](https://doi.org/10.1038/44565). Canonical NMF model with the parts-based interpretation.
5. Andrzej Cichocki and Anh-Huy Phan, "Fast local algorithms for large scale nonnegative matrix and tensor factorizations," *IEICE Transactions on Fundamentals* E92-A(3), 708–721, 2009. DOI: [10.1587/transfun.E92.A.708](https://doi.org/10.1587/transfun.E92.A.708). Coordinate-descent NMF algorithms referenced by `sklearn.decomposition.NMF` for the `cd` solver; covers local-minima behavior of the Frobenius cost.
6. Nicolas Gillis, "The why and how of nonnegative matrix factorization," in *Regularization, Optimization, Kernels, and Support Vector Machines*, Chapman & Hall/CRC, 257–291, 2014. DOI: [10.1201/b17558-15](https://doi.org/10.1201/b17558-15) (preprint [arXiv:1401.5226](https://arxiv.org/abs/1401.5226)). Modern survey of NMF algorithms, identifiability, and the local-minima structure of the Frobenius cost.
7. Ali Cinar, Ahmet Palazoglu, and Ferhan Kayihan, *Chemical Process Performance Evaluation*, CRC Press, 2007. DOI: [10.1201/9781420020106](https://doi.org/10.1201/9781420020106). Geometric and covariance-based interpretation of PCA.
8. Karl Pearson, "On lines and planes of closest fit to systems of points in space," *Philosophical Magazine* (Series 6) 2(11), 559–572, 1901. DOI: [10.1080/14786440109462720](https://doi.org/10.1080/14786440109462720). Historical origin of PCA.
9. Ian T. Jolliffe, *Principal Component Analysis*, 2nd ed., Springer, 2002. DOI: [10.1007/b98835](https://doi.org/10.1007/b98835). Canonical PCA reference including the channel-standardization step.
10. Jean-Philippe Brunet, Pablo Tamayo, Todd R. Golub, and Jill P. Mesirov, "Metagenes and molecular pattern discovery using matrix factorization," *PNAS* 101(12), 4164–4169, 2004. DOI: [10.1073/pnas.0308531101](https://doi.org/10.1073/pnas.0308531101). Parts-based and clustering-oriented interpretation of NMF.
11. Pentti Paatero and Unto Tapper, "Positive matrix factorization: a non-negative factor model with optimal utilization of error estimates of data values," *Environmetrics* 5(2), 111–126, 1994. DOI: [10.1002/env.3170050203](https://doi.org/10.1002/env.3170050203). The earlier *positive matrix factorization* formulation.
12. Daniel D. Lee and H. Sebastian Seung, "Algorithms for Non-negative Matrix Factorization," *Advances in Neural Information Processing Systems* 13, 556–562, 2001 (NIPS 2000). [papers.nips.cc](https://papers.nips.cc/paper/1861-algorithms-for-non-negative-matrix-factorization). Derivation of the multiplicative-update rules used by the MU solver.
13. Charles L. Lawson and Richard J. Hanson, *Solving Least Squares Problems*, Prentice-Hall, 1974 (reprinted as SIAM Classics in Applied Mathematics 15, 1995). DOI: [10.1137/1.9781611971217](https://doi.org/10.1137/1.9781611971217) (SIAM reprint). The active-set NNLS algorithm used by SciPy's `nnls`.
14. Chih-Jen Lin, "Projected gradient methods for non-negative matrix factorization," *Neural Computation* 19(10), 2756–2779, 2007. DOI: [10.1162/neco.2007.19.10.2756](https://doi.org/10.1162/neco.2007.19.10.2756). Projected-gradient analysis of NMF subproblems, including the NNLS step solved by the PyTorch backend.
15. Amir Beck and Marc Teboulle, "A fast iterative shrinkage-thresholding algorithm for linear inverse problems," *SIAM Journal on Imaging Sciences* 2(1), 183–202, 2009. DOI: [10.1137/080716542](https://doi.org/10.1137/080716542). FISTA acceleration used by the PyTorch NNLS backend.
16. Brendan O'Donoghue and Emmanuel Candès, "Adaptive Restart for Accelerated Gradient Schemes," *Foundations of Computational Mathematics* 15(3), 715–732, 2015. DOI: [10.1007/s10208-013-9150-3](https://doi.org/10.1007/s10208-013-9150-3). Adaptive-restart variant of FISTA that restores monotonic convergence on ill-conditioned problems; cited as a natural extension of the current backend.
17. Christos Boutsidis and Efstratios Gallopoulos, "SVD based initialization: A head start for nonnegative matrix factorization," *Pattern Recognition* 41(4), 1350–1362, 2008. DOI: [10.1016/j.patcog.2007.09.010](https://doi.org/10.1016/j.patcog.2007.09.010). The NNDSVD initialization and its NNDSVDa / NNDSVDar variants offered as seed-free starts.
