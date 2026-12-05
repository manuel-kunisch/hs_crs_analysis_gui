# Changelog

All notable user-facing changes to HS-MOSAIC are documented in this file.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
this project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- **Drag and drop presets.** Drop a preset `.json` onto the TIFF drop area,
  or anywhere else in the main window, and it loads exactly like
  **File > Load preset…**. Clicking the drop area now also offers presets.
  TIFF stacks can now also be dropped anywhere in the window, not only on the
  drop area; on the **HS Image Stitching** tab a dropped tile selects its
  folder, as that tab's own drop area does. A stitching preset is recognised
  and loaded into the stitching tab. Any other JSON (for example a
  `wavelength.json`) is rejected with a warning instead of being applied as a
  preset; previously **Load preset…** applied it, which reset the palette
  and performance settings to legacy defaults. Dropped files are always
  taken as a copy, so a Shift-drag from Explorer cannot make Explorer delete
  the file. While seeds are being built or an analysis runs, file drops and
  **Load preset…** are refused until it has finished. Presets saved as UTF-8
  by an editor now load the same everywhere.
- **Drag and drop spectra into the ROI manager.** Spectrum files (`.csv`,
  `.txt`, `.asc`) and result-viewer `.preset` files dropped on the ROI table
  or the **Seed spectra** plot are imported exactly like **Import > Spectra
  from file…** and **Import > LUT + spectra preset…**. Several files can be
  dropped at once. Drops are taken as a copy and refused while seeds are
  being built or an analysis runs; TIFF stacks and session presets dropped
  there still load in the main window.
- **SVD-based seed-free NNMF starts.** With **Custom initialization** off, a
  new **Seed-free init** dropdown below it chooses between **Random** (the
  previous behavior and still the default), **NNDSVD**, **NNDSVDa** and
  **NNDSVDar**, the starts scikit-learn's `NMF(init=...)` offers. Each entry
  has a tooltip explaining it. The SVD start is computed once and passed to
  the solver as a custom init, so the PyTorch (GPU) and scikit-learn backends
  start from the same matrices and the result is reproducible. It is stored
  in presets as `nnmf_seed_free_init`; older presets load as Random. The fit
  summary names the start (e.g. "NNDSVDa NNMF").
- **The seed-free start is shown like seeds.** A seed-free NNMF run now opens
  the seed inspector with the W maps and H spectra it starts from as soon as
  the run has built them, just as a seeded run shows its seeds, and
  **Preview W seeds…** becomes **Preview start…** while Custom initialization
  is off. In the result viewer, **Show Seeds** overlays the start spectra
  ("Start (NNDSVD) 0", …; per slice for 4D series) for seed-free results. The
  start is built in the analysis thread, once per run, and what is shown is
  what the solver started from. Random runs are unchanged (the backend still
  draws its own start; it is rebuilt with the same generator only for
  display). The methods page explains why NNDSVD results look the crispest
  without being the most accurate, and why NNDSVDa is unsuitable for raw
  intensity data.
- **Residual SVD fill for unseeded components.** With **Custom
  initialization** on, the row below it becomes **Unseeded fill**: the
  **Residual heuristic** (default, unchanged) or **Residual SVD**, which fits
  all existing seeds at once and gives the unseeded components the strongest
  directions of what they leave unexplained (all pixels, NNDSVD sign rule, no
  smoothing), skipping directions the existing spectra can already imitate.
  Also used when Fixed-H NNLS completes missing spectra. Stored in presets as
  `nnmf_unseeded_fill`; older presets load as the heuristic.
- **Warning for components that add nothing new.** Before a seeded or
  Fixed-H run, a dialog lists components that are already described by the
  others: seeds that are near-duplicates of other seeds (separability
  eta < 0.10), filled components that copy an existing spectrum, and
  automatically filled components when the component count exceeds the
  data's effective rank (the Diagnostics estimate).

### Changed
- **No interpolation on an axis of channel labels.** With a *Custom /
  Manual* spectral axis made of channel labels (filter channels, dyes) or
  of plain channel indices, imported spectra are matched to the channels
  instead of interpolated: by channel label, by
  channel value (one row per channel, any order), by channel number on a
  labels-only axis (**Spectrum Matched by Channel Number** warning), or, as
  a last resort, in file order (**Spectrum Matched by Channel Order**
  warning). A label file may list extra channels, which are left out;
  otherwise a file whose row count differs from the channel count is
  refused. Calculated axes, and custom axes of numbers only (e.g. 800,
  900, 950 nm), are interpolated and extrapolated as before; a file whose
  axis does not overlap the image axis at all is now refused instead of
  being clamped to its edge values.
- **Imported spectra follow axis changes safely.** When the spectral axis or
  its labels change after an import, a spectrum matched by label or value
  is never silently re-ordered: on an axis of channel labels with the same
  channel count it keeps its per-channel values (**Imported Spectrum Kept** warning,
  shown once until the match is confirmed again); when it can't be put on
  the axis at all (another channel count, or no overlap with a calculated
  axis) it stops acting as an H seed (**Imported Spectra Don't Fit the
  Axis** warning) instead of breaking seed building, and acts as one again
  once the axis fits. A seed switched off by hand stays off.

### Fixed
- **Spectra exported with custom channel labels import again.** A spectrum
  CSV whose first column holds channel labels (as **Export spectrum as
  CSV…** writes them on a labelled axis, e.g. `470/40 - 525/50`) was read as
  all-NaN, so the seed row and everything computed from it was meaningless.
  Such rows are now matched to the channels by label. The CSV reader also
  keeps the first data row of a file without a header, recognises header
  rows with numeric column names (pandas `Wavenumber,0,1`), keeps channel
  labels that start with `#`, reads UTF-8 and locale-encoded files, names
  single-spectrum rows after the file instead of `rel. Intensity (a.u.)`,
  accepts upper-case extensions, and reports malformed files with the
  offending line instead of loading NaN.
- **CSV exports with channel labels or component names outside the Windows
  code page** (e.g. `λ`, `→`) no longer fail: spectrum, H-component and seed
  CSVs are written as UTF-8. Spectrum and H-component CSVs carry a BOM, so
  Excel still shows `ä`, `µ` and `–` correctly.
- **A `.preset` whose spectra don't fit the image no longer deletes ROIs
  first.** **LUTs + ROIs** now checks the spectra before asking to delete
  the existing rows; if they can't be put on the axis, only the LUTs are
  applied, and a channel-number or channel-order warning comes before that
  question. An unreadable `.preset` shows a warning instead of an error, and
  one without a `seeds` line no longer fails.
- **Show Seeds no longer shows unused seeds.** For a seed-free (random) result
  it used to overlay the ROI/table seeds even though the run never used them;
  it now shows the actual start. Unchecking it no longer logs an IndexError.
- **Save seeds keeps fractional W maps.** The seed inspector's *Save seeds*
  wrote W as uint16, truncating maps scaled to [0, 1] (and seed-free starts)
  to zeros; such maps are now written as float32 TIFFs.

## [0.9.10] — 2026-10-05

### Fixed
- **The main window fits laptop screens.** It used to open at a fixed
  1920×1080 and overflow smaller displays such as MacBooks (1440×900 /
  1512×982 points); it now sizes itself to the available area of the screen
  it opens on and is centred horizontally. The Data panel's contents scroll
  instead of dictating a minimum window size, the Data panel gets a larger
  share of the width by default (the split is applied once the window has its
  final size), and the analysis **Run** box sits below the analysis settings
  instead of beside them, so the Run button stays visible when the panel is
  narrow.

## [0.9.9] — 2026-10-03

### Added
- **AMD Radeon GPU acceleration on Windows via DirectML.** The PyTorch
  backends (multiplicative-update NNMF and FISTA fixed-H NNLS) can now run on
  any DirectX-12 GPU through Microsoft's `torch-directml` plugin — the only
  way to use AMD Radeon cards and the integrated Radeon graphics of Ryzen APUs
  from PyTorch on Windows, where ROCm is not available for those parts. The
  device priority is CUDA > MPS > XPU > DirectML > CPU and the fit summary
  reports `torch-dml`. Install with `pip install "hs-mosaic[directml]"` into a
  fresh venv (the plugin pins torch 2.4.1), or run the new
  `setup_windows_directml.ps1` from a checkout; `hs-mosaic.bat` then prefers
  that environment automatically, and `build_windows_pytorch.ps1 -DirectML`
  builds a standalone `HS_MOSAIC_GPU_DirectML` zip. Measured through the
  analyzer on a Ryzen 5 PRO 4650G APU against torch-CPU on the same machine:
  MU-NNMF 1.4× faster at 512×512×32 (k=4), 1.6× at 1024×1024×32, 2.0× at
  1024×1024×64 (k=6), break-even around 4M pixels; fixed-H NNLS 12–14× faster
  than the SciPy per-pixel solver that ran before (1.2 s instead of 16.8 s for
  a 1024×1024×32 image). Results agree with the CPU to float32 precision.
  Documented in *Installation → GPU notes → AMD Radeon on Windows (DirectML)*.
- **Device detection module** `hs_mosaic/widgets/torch_devices.py`: single
  source of truth for the CUDA / MPS / XPU / DirectML probes, device labels,
  and the new `HS_MOSAIC_TORCH_DEVICE` environment override (`cpu`, `cuda`,
  `mps`, `xpu`, `dml`) for benchmarking or forcing a backend. The **Backend**
  dropdown's *Prefer GPU* entry now names the detected device (e.g. *Prefer
  GPU (DirectML: AMD Radeon(TM) Graphics)*), the startup log prints a
  `Compute backends:` line, and `--backend-self-test` reports
  `directml_available`, `detected_accelerators`, `device_names` and
  `default_device`.

### Fixed
- **PyTorch-CPU NNMF was up to ~100× slower than necessary because of the
  data layout.** The analyzer built its (pixels × bands) matrix as a
  zero-copy, column-major (Fortran-ordered) view of the (bands, y, x) cube.
  NumPy, scikit-learn and CUDA take that layout in stride, but the CPU build
  of PyTorch hits a pathological path for `X @ H.T` on such a matrix: 6.9 s
  instead of 11 ms per product for 1024×1024×32, i.e. about 6 s per
  multiplicative-update iteration instead of 65 ms, for every torch-CPU run
  since the PyTorch backend was introduced. The matrix (and the
  background-subtracted variant) is now built row-major, using torch's
  transpose kernel (0.1 s for 128 MB) when torch is installed and the old
  zero-copy view otherwise, and the solvers guard their inputs with
  `np.ascontiguousarray`. The per-frame PCA standardization loop was
  vectorized to suit the new layout. DirectML profits too (no re-ordering on
  upload).
- **Residual norm of the PyTorch MU solver.** The convergence check used
  `torch.linalg.norm`, which on CPU PyTorch accumulates in float32
  sequentially and is off by ~1e-3 at 1M×32 and ~1e-2 at 4M×32 — larger than
  the 1e-4 tolerance it feeds. The norm is now `sqrt(sum(x*x))`, a cascaded
  reduction with relative error below 1e-7 on CPU, CUDA and DirectML.
- The FISTA NNLS step size (largest eigenvalue of the k×k Gram matrix) is now
  computed on the CPU on every backend; DirectML has no eigensolver and older
  MPS builds fell back internally anyway. The unused per-device random
  generator in the MU solver was removed.
- **Fixed-H NNLS no longer drops to the per-pixel SciPy solver on machines
  without a GPU.** The batched PyTorch FISTA solver was gated behind GPU
  detection, so CPU-only installs (including the PyTorch exe on a machine
  without a supported GPU) ran the SciPy loop — measured ~40× slower for a
  512×512×50 fit (97 s vs 2.2 s) with results identical to within 1e-3. The
  torch path now also runs on the CPU (fit summary: `torch-cpu`); SciPy
  remains the fallback when PyTorch is not installed.
- **Typing a pixel size could close the program.** The *Physical Units*
  field parsed every keystroke: an empty or half-typed field raised inside a
  Qt slot, which PyQt5 turns into a hard exit, typing a value before an
  image was loaded crashed the same way, and each edit was rewritten to four
  decimals under the cursor, so values could effectively only be pasted.
  Input is now validated leniently (invalid text keeps the last valid
  value), the field being edited is never rewritten, and the pixel size and
  field of view derive from each other without feedback loops. Unhandled
  exceptions in GUI callbacks are now logged instead of aborting the
  application.
- Selecting the step-size mode in the spectral-axis panel disabled the
  fixed-beam wavelength field and nothing re-enabled it. Removed.
- Loading data that brings its own spectral-axis metadata (`wavelength.json`)
  no longer pops the "custom spectral axis disabled" warning first.
- **Seeds containing NaN or Inf are rejected before the run**, with the
  affected component named — e.g. a seed ROI averaged over NaN pixels of a
  stitched mosaic. Such seeds previously reached the solvers, where
  scikit-learn returned an all-NaN result without any error message and the
  PyTorch backend silently replaced the seed values with the eps floor.
- **The GUI launches on Python 3.10 and 3.11 again.** Two f-strings reused
  the enclosing quotation marks inside their `{...}` expressions, which only
  Python ≥ 3.12 accepts (PEP 701); one of them sat in `app.py`, so every
  release since v0.9.2 failed at import with a `SyntaxError` on 3.10/3.11
  despite the declared `requires-python >= 3.10`. The whole package now
  byte-compiles cleanly under Python 3.11.
- **A batch of display and GUI-state fixes** from the rehaul code review:
  Space-key playback is blocked on the 2D display modes (it walked a stale
  band axis and crashed); *Single band* respects the *Display Processed
  Image* checkbox again instead of silently showing raw data; the
  *Composite (from analysis)* mirror is invalidated when new data load or
  the binning changes (its hover read spectra from the wrong pixels) and
  keeps its full-scale 16-bit levels instead of being auto-leveled like a
  mono image; *Band average* / *RGB* refit the view to a newly loaded
  dataset instead of keeping the previous zoom; returning to *Single band*
  re-fits the display levels from any projection (not only RGB); browsing
  the slices of a 4D series no longer disables the Results-tab pixel-spectrum
  hover; both hover readouts ignore the cursor while it is outside the image
  view (no more phantom readouts while dragging histogram handles); the
  inspector's *Background comp.* checkbox follows context-menu and cross-row
  changes; deleting a resonance row no longer switches the active ROI as a
  side effect; and the theme's glyph cache is keyed by palette colors and
  survives an unwritable temp directory, so future palette changes cannot
  ship stale check marks and a locked %TEMP% cannot block the launch.

### Added
- **Light mode.** *View → Light mode* switches the whole design system — a
  light counterpart to the dark palette with the same accent. Applied on the
  next start (the theme must be set before any widget exists). It can also be
  forced per launch with `HS_MOSAIC_THEME=light` (or `dark`), which overrides
  the saved setting.

### Changed
- *Use torch.compile (MU)* is disabled in the GUI when the active accelerator
  is DirectML, which has no compiler backend.
- The *Mouse and keyboard controls* help (Help menu) is a proper two-column
  layout per section instead of tab-stop plain text, whose columns landed on
  arbitrary positions and wrapped mid-line.
- **Tab bars were restyled.** The selected tab's label is no longer clipped
  (Qt sizes tabs with the unselected font, so the former bold-on-selected
  style cut off the first character); selection now shows as a filled tab
  with an accent underline, and unselected tabs sit on a shared baseline
  instead of floating as plain text.
- **Lower peak memory for seed building and previews.** The seed-pixel search
  no longer uses float64 copies of the stack (float32 frames plus a
  dtype-accumulated baseline mean: 325 MB → 82 MB of transients for a
  1024×1024×32 cube), the W-seed buffers and the seed composite preview are
  float32, and the VCA ROI-placement solve no longer pre-casts the whole
  image to float64 just for the backend to cast it back. Results are
  unchanged (the affected paths rank pixels and render previews).

## [0.9.8] — 2026-08-25

### Added
- **Unmixing diagnostics: effective rank and separability.** The GUI now
  answers two questions before (and after) an analysis: how many components
  the loaded dataset can support at all, and whether the current component
  spectra can actually be told apart.
    * **Dataset (effective rank).** An SVD scree plot with an estimated noise
      floor reports K_eff, the number of components
      that carry signal rather than noise. Computed on demand when the
      diagnostics window is opened, cached against the dataset content, and
      invalidated on data load.
    * **Background ROIs double as noise regions.** When a ROI is marked as
      Background, the diagnostics measure the noise per channel from its raw
      pixels and whiten the data with it before the rank test, which is the
      statistically correct variant when channels have different gains or
      exposure times. A selector on the Dataset tab switches between this and
      the automatic estimate, both values are shown side by side, and the tab
      warns when they disagree strongly (signal-dependent noise or a
      non-empty background region) or when the region has too few pixels.
    * **Separability (eta).** For every component spectrum the diagnostics
      report eta, the fraction of its fingerprint that no combination of
      the other components can imitate, together with the resulting noise
      amplification 1/eta, the most similar partner, the raw SNR needed
      for ~10 % abundance accuracy, a pairwise cosine similarity heatmap, and
      a good/marginal/critical verdict.
    * **Status lines in three places.** The Analysis panel (under the
      Components spinbox, with an over-request warning against
      K_eff), the ROI Manager (judging the live seed table while
      seeds are being built, updating on ROI changes), and the seed/result
      viewer (judging the displayed spectra). All three open the shared
      diagnostics window. Judged spectra follow a fixed priority: fitted H,
      then ROI table seeds, then programmatic seeds.
    * The math lives in a GUI-independent module
      (``hs_mosaic/widgets/unmixing_diagnostics.py``) and is documented with
      references in *Methods → Unmixing diagnostics*.
- **Purify seed: recover a pure spectrum when no pure pixel exists.** A new
  **Purify seed…** button under the ROI table subtracts the largest multiple
  of a reference seed that keeps a mixed seed non-negative — the extrapolation
  to the pure spectrum for components that never occur alone (e.g. a nucleus
  under cytoplasmic lipid, anchored by the lipid-only CH₂ band). The dialog
  previews the mixed, subtracted, and purified spectra, shows the component's
  eta before and after, and offers a subtraction slider for targets without a
  truly reference-free channel. The result is added as a new dummy row on the
  same component; the original row is disabled as an H seed (grayed out in the
  table, re-enable via the row's new right-click menu) or optionally deleted,
  so the mean-curve assembly does not re-mix it. The per-row H-seed flag is
  saved and restored by session presets for every row type (previously dummy
  rows only); legacy presets without the flag load unchanged, with every row
  enabled.

## [0.9.7] — 2026-06-16

### Added
- **Automatic spectral seeding with Vertex Component Analysis (VCA).** A new
  **Suggest spectra (VCA)** button in the ROI Manager estimates the pure
  component spectra directly from the data (geometric endmember extraction;
  Nascimento & Bioucas-Dias, *IEEE TGRS* 2005) and uses them as H seeds. It is
  unsupervised (only needs the component count, which defaults to the value in
  the Analysis panel) and reproducible (fixed random seed). Two modes:
    * **Dummy spectra** (Place ROIs off): the endmember spectra are added
      directly as dummy ROI rows.
    * **Place ROIs** (default): for each endmember the GUI anchors on the pixel
      VCA selected and grows a rectangular ROI around it, expanding to the
      connected region that stays similar. The grow measure is selectable
      (**cosine similarity** to the endmember, default; or least-squares /
      selective-score / NNLS abundance), and a **Max ROI half-size** caps how
      far the box may grow (0 = only the endmember pixel). The ROI's mean
      spectrum then becomes the seed; degenerate regions fall back to a dummy
      row. Implemented in a self-contained ``hs_mosaic/widgets/vca.py``.

### Changed
- **The clustering-based "Suggest ROIs" is now deprecated** in favor of
  Suggest spectra (VCA). It still works, but VCA is generally more reliable, so
  the old tool is best reserved for purely spatial detection. It no longer
  has its own toolbar button: it is reached through a small "Use legacy
  clustering-based ROI suggestion" toggle inside the Suggest spectra (VCA)
  dialog. The clustering dialog and algorithm are unchanged. Documentation moves
  VCA to its own page and relocates the clustering page to the Reference section.

### Fixed
- **Corrected the component dropdown label typo** in the ROI Manager table
  ("Compontent" -> "Component"). Parsing was already spelling-agnostic, so
  existing presets are unaffected.

## [0.9.6] — 2026-06-06

### Added
- **Seed-preview window: false-color composite and live linking.** The seed
  preview (opened with **Test seeds**) now shows a false-color **composite of
  all W seeds** next to the per-component view, so you can judge the spatial
  separation of the seed at a glance. It also uses the real **component labels**
  from the ROI manager in the H-spectra legend, the current-component label,
  and the saved CSV header; **highlights the active component's H curve** while
  you scroll the W component slider; and **updates its colors live** when you
  change component colors in the ROI manager (previously an open seed window
  kept stale colors until the next *Test seeds*).

### Fixed
- **Fixed and background W seeds are now unit-normalized like every other W
  seed.** A background-projection component, an imported result-viewer W map,
  or any ROI-attached fixed W was previously written into the seed matrix on
  its raw (image-count) scale, orders of magnitude larger than the
  unit-normalized H-derived columns. This unbalanced the NNMF initialization
  and let the background dominate the result. Such maps are now scaled to the
  same `[eps, 1]` range at seed-assembly time, including result-viewer imports
  (W-only and H+W). **Note:** presets containing a fixed/background W will
  reproduce the corrected, balanced seed on a rerun, which can differ from the
  previous (unbalanced) output.

## [0.9.5] — 2026-05-29

### Changed
- **Faster composite-image generation and smoother level adjustment.** The
  false-color composite is now built with a vectorized two-stop LUT blend
  instead of a per-pixel `np.interp` pass; the output is numerically
  identical. Histogram level and LUT changes are also coalesced through a
  short single-shot timer, so a level drag (or the burst of signals emitted
  while a result is being set up) triggers one composite recompute instead
  of many. No change to composite appearance or exported images.


## [0.9.4] — 2026-05-28

### Added
- **Performance: W-seed spatial downsampling** (measured 1.4–6.4× speedup
  on the seed-initialisation step depending on mode and factor). A new
  **W-seed downsample** spinbox in the *Performance* column lets users
  compute the per-pixel NNLS or selective-score W-seed on a 1/factor²
  smaller copy of the data and bilinear-upsample the result back to full
  resolution. Because the W seed only has to initialise the NMF iterations
  (which then refine W to full quality), the speedup is essentially free.

  Measured on a 1024×1024×32 dataset, k=4, NVIDIA CUDA RTX4060 GPU:

  | factor | NNLS abundance | Selective score | Quality (cos sim vs full-res) |
  |---|---|---|---|
  | 1 (no downsample) | 0.81 s — | 2.19 s — | reference |
  | 2 | 0.57 s **(1.4×)** | 1.03 s **(2.1×)** | 0.9999 |
  | 4 (default) | 0.45 s **(1.8×)** | 0.48 s **(4.5×)** | 0.9999 |
  | 8 | 0.32 s **(2.5×)** | 0.34 s **(6.4×)** | 0.9997 |

  Default is **4** (fast; ~0.9999 cosine similarity to the full-resolution
  seed). Set **1** for no downsampling to reproduce the pre-v0.9.4 seed
  exactly; raise to **8** for very large mosaics. The downsample auto-skips
  when the image is too small for the factor. Applies to W-seed
  initialization **and** to residual-fallback
  H-seed estimation (the per-pixel NNLS used to build a seed for components
  with no ROI / file / Gaussian spectrum) for NNMF runs — same factor,
  same ~0.9999 cosine similarity to the full-resolution seed, spectral axis
  preserved by the block-mean, and component-masked / non-full-frame data
  automatically skips the optimization to preserve correctness. The GUI's
  Fixed-H NNLS reconstruction also builds its W maps through this W-seed
  path, so the factor affects those *final* maps too (they are upsampled
  and therefore look blurry); the GUI warns and offers to reset the factor
  to 1 when you start a Fixed-H NNLS run with a factor > 1. The low-level
  ``solve_fixed_H_nnls`` used in 4D-hybrid mode always runs at full
  resolution.

  All three Performance-column settings (W-seed downsample factor,
  early-stop patience, torch.compile flag) are now persisted in the
  application JSON preset under a ``"performance_settings"`` block.
  Legacy presets (v0.9.3 and earlier) that lack this block restore to the
  behaviour-preserving fallback (downsample=**1**, patience=1, compile=False)
  so they reproduce v0.9.2 numerical behaviour byte-for-byte — note this
  fallback intentionally keeps downsample=1 even though a fresh session now
  defaults to 4, so a shared legacy preset reproduces its original seed.

- **Performance: NMF early-stop tunables + optional torch.compile.** A new
  **Performance** column in the Analysis panel exposes two opt-in solver
  knobs for the PyTorch MU NMF path. Neither is a speedup by default;
  both are tools for users with specific workloads to tune themselves.
    * **Early-stop patience** (default **1**, matches pre-v0.9.4 behavior
      exactly, no regression). The MU solver already had early stopping in
      v0.9.2; v0.9.4 lets you raise the patience to **2 or 3** if your
      data has noisy convergence and the previous "exit at first below-tol
      check" behavior was triggering too eagerly. Higher patience trades
      a few extra iterations for noise robustness. It is **not** itself a
      speedup, and on smooth-converging data it actually runs slightly
      longer than patience=1.
    * **torch.compile (MU)** opt-in checkbox (default off). When enabled,
      wraps the MU update body in ``torch.compile()`` to fuse the matmul
      and pointwise ops into single kernels.
      If the active PyTorch build cannot compile (e.g. a CUDA build
      without Triton, or older MPS), the solver logs a warning and
      silently falls back to eager execution. No crash, no wrong
      results, no perf change.

- **Performance: NNMF and NNLS convergence-tolerance controls.** The
  *Performance* column also exposes two editable dropdowns — **NNMF
  tolerance** and **NNLS tolerance** — pre-filled with the ladder
  ``1e-1 … 1e-7`` (type any custom value, e.g. ``5e-5``). They set the
  relative-improvement tolerance of the PyTorch MU NNMF solver and the
  relative-step tolerance of the PyTorch FISTA NNLS solver, respectively.
  Tighten to 1e-5 / 1e-6 for publication-grade fits; loosen to 1e-3 for
  fast CPU exploration. Both default to **1e-4**, matching pre-v0.9.4
  numerical behaviour, and are persisted in the application JSON preset
  under ``performance_settings.torch_nmf_tol`` and
  ``performance_settings.torch_nnls_tol``. Legacy presets that lack these
  keys restore to 1e-4. The controls affect only the PyTorch backends; the
  scikit-learn NMF path and SciPy Lawson–Hanson NNLS path are unchanged.
  (Implemented as editable ``QComboBox`` widgets rather than a custom
  ``QDoubleSpinBox`` subclass, which segfaulted on Windows + Python 3.12 +
  PyQt5 through SIP's virtual dispatch.)

### Changed
- **NNMF Backend dropdown simplified from three options to two.** The
  legacy **Automatic** item was removed because it had identical behavior
  to **Prefer GPU**: both tried the first available GPU accelerator
  (CUDA, then MPS, then XPU) and silently fell back to CPU torch if no
  GPU was detected. The dropdown now offers only the two functionally
  distinct choices:
    * **Prefer GPU** (default): try CUDA > MPS > XPU, fall back to CPU
      torch if no GPU is present, with a log message indicating the
      fallback. This is what the old **Automatic** option also did.
    * **CPU only**: skip the PyTorch MU path entirely and run the
      scikit-learn MU NMF on CPU (not torch CPU). Useful for benchmarking,
      reproducibility against the scikit-learn reference, or when the GPU
      is busy elsewhere.

  **Coordinate Descent (cd)** always runs on the scikit-learn CPU backend
  regardless of this setting.

  **Backwards compatibility.** Presets saved by v0.9.3 with
  `nnmf_backend: "auto"` continue to load without changes. The setter
  accepts `"auto"` as a silent alias for `"gpu"` (functionally identical),
  and the GUI maps a loaded `"auto"` value to the **Prefer GPU** dropdown
  item. No legacy preset breaks; the change is purely cosmetic in the
  dropdown.

  The corresponding `_resolve_torch_nmf_device` logic was simplified
  accordingly, removing the previously-dead branch that distinguished
  `"gpu"` from `"auto"`.

- **Physical Units tab redesigned.** The previously sparse tab is now
  organised into *Calibration*, *Scale Bar*, and a new read-only *Image
  Details* panel (dimensions, megapixels, field of view, pixel size in nm,
  and imaged area), with live unit suffixes and top-left layout alignment.
  No change to calibration behaviour or the preset format.


## [0.9.3] — 2026-05-25

### Added
- **Color-blind-safe component palette.** Two new bidirectionally-synced
  **Palette** dropdowns (one in the result-viewer toolbar next to *Save
  Histogram and Spectra Preset*, one in the ROI Manager next to *Load
  Lookup Table and Spectra Preset*) let users switch between the new
  default **Okabe-Ito** palette (designed for protanopia and deuteranopia; Wong, *Nat. Methods* **8**, 441, 2011),
  a **High-Contrast** palette (also designed for colour vision deficiencies), and the legacy
  **Classic RGB** palette that HS-MOSAIC shipped before v0.9.3. The
  selected palette is persisted in the application JSON preset.
  Custom palettes can be added by editing the `PALETTES` /
  `PALETTE_LABELS` dictionaries in `hs_mosaic/widgets/color_manager.py`
  — see *Results and export → Default colour palette → Adding a custom
  palette* in the docs.
- **Apple Silicon (MPS) and Intel Arc (XPU) GPU acceleration.** The
  PyTorch NNMF and NNLS backends now pick a device in priority order
  **CUDA → MPS → XPU → CPU** instead of the previous CUDA-only check.
  Apple Silicon Macs (M1/M2/M3/M4) get hardware acceleration via the
  PyTorch MPS backend automatically — the standard PyPI macOS torch wheel
  already includes MPS, so `pip install hs-mosaic torch` is the entire
  setup. Intel Arc GPUs are detected via `torch.xpu.is_available()` when
  an XPU-enabled PyTorch is installed. New `mps_available()`,
  `xpu_available()` and `gpu_available()` helpers are exposed alongside
  the existing `cuda_available()` in both `hs_mosaic/widgets/torch_nmf.py`
  and `hs_mosaic/widgets/nnls_pytorch.py`. The fit-summary `backend` label
  now reports `torch-mps` or `torch-xpu` accordingly. The Lipschitz-constant
  `torch.linalg.eigvalsh` call in fixed-H NNLS is wrapped in a defensive
  CPU fallback so older PyTorch MPS builds (≤ 2.0) don't error out on it.
  CUDA remains the primary tested platform; MPS and XPU support is
  dispatch-clean but throughput depends on PyTorch's own op coverage for
  the hardware.

### Changed
- **Default component-colour palette switched to Magenta–Cyan–Yellow.**
  Fresh sessions and new analyses now use the additive-secondary trio
  (magenta + cyan + yellow) as components 1, 2, 3 by default, with five
  supplementary colours filling slots 4–8. This palette gives the highest
  three-way contrast on a black composite background of any three-colour
  combination. The previous "High contrast" magenta-green palette and the
  Okabe-Ito palette remain available in the dropdown. Per-component colour
  choices made with the colour pickers (and colours loaded from any
  `.preset`) always override the palette and are not affected.
- **Palette dropdown now shows `(customized)` when colours diverge from the
  active palette's baseline.** Modifying any component colour via the
  picker tags the current palette in both dropdowns as e.g.
  *"Magenta–Cyan–Yellow (max contrast) (customized)"*; switching palette
  or re-applying the same palette resets the tag. The custom colour values
  themselves persist through preset save/load via the existing ROI and
  histogram serialisation, so a customised palette round-trips through
  `Save Preset` / `Load Preset` correctly.
- **Confirmed minimum Python version is 3.10.**
- Renamed the Windows launcher from `hs_mosaic.bat` to `hs-mosaic.bat` for
  consistency with the PyPI package name (`hs-mosaic`) and the console-script
  command (`hs-mosaic`).
- README and docs now use absolute URLs for embedded images and cross-links
  so they render correctly on the PyPI project page in addition to GitHub.
- **Renamed the optional `[gpu]` install extra to `[torch]`.** The previous
  name was misleading: PyPI only hosts CPU PyTorch, so `pip install
  "hs-mosaic[gpu]"` never gave GPU acceleration — it just added the
  PyTorch backend running on CPU. The new `[torch]` name reflects what is
  actually installed. For real NVIDIA-CUDA GPU acceleration, the
  recommended path is now to install CUDA-enabled torch from PyTorch's
  index **first**, then `pip install hs-mosaic`; see the *CUDA-enabled
  PyTorch* section of the installation docs. **Breaking change for v0.9.2
  users who scripted `pip install "hs-mosaic[gpu]"`** — they need to
  switch to `[torch]` or drop the extra entirely. A one-command recovery
  path is documented in README → Install → PyPI.

### Backwards compatibility
- Application JSON presets saved before v0.9.3 do **not** carry a
  `palette_name` field. When such a legacy preset is loaded, HS-MOSAIC
  falls back to the **Classic RGB** palette, preserving the visual identity
  of the original session. New presets always serialise the active palette
  name explicitly.

## [0.9.2] — 2026-05-24

### Added
- The application is now distributable as a pip-installable Python package
  (`pip install hs-mosaic`), with an `hs-mosaic` console entry point that
  launches the GUI without invoking a script directly.
- Optional dependency extras: `[gpu]` (CPU PyTorch backend for MU-NMF and
  FISTA-NNLS) and `[dev]` (PyInstaller, ruff, pytest).
- `python -m hs_mosaic` is supported as an equivalent module-style launch.

### Changed
- Source restructured into a single top-level package, `hs_mosaic/`, with
  the previous `contents/` directory becoming `hs_mosaic/widgets/`, and
  the previous root-level `main.py` and `composite_image.py` moving inside
  the package. Bundled assets (logo, etc.) moved to `hs_mosaic/assets/`.
- PyInstaller spec files and the Windows launcher updated to match the new
  layout; standalone Windows builds (`HS_MOSAIC_*_v0.9.2.zip`) regenerated.
- Documentation install and launch commands updated throughout (`README.md`,
  `docs/installation.md`, `docs/quickstart.md`, `docs/troubleshooting.md`,
  `docs/examples/synthetic_quickstart.md`, `docs/standalone_windows.md`).

### Removed
- Two leftover learning scripts (`pyqt_overview.py`, `pyqtgraph_test.py`)
  that were never imported by the application.

## [0.9.1] — 2026

Last release before the package restructure. Adds the live "Composite (from
analysis)" projection mirror in the raw image viewer, the Save / Load
Histogram and Spectra Preset workflow for cross-FOV reproducibility,
documentation polish (Essentials TL;DR, stitching internals, results page),
and assorted seed-construction and stitching improvements (cosine blending
profile, per-tile intensity matching, H-seed unity normalisation).

## [0.9.0] — 2026

Initial public release of HS-MOSAIC: seeded NNMF and fixed-H NNLS for
hyperspectral and multispectral microscopy data, with optional NVIDIA-CUDA
PyTorch backend and 4D processing support.
