# 03a Loading Custom Seed Spectra

External spectra can be loaded into the ROI manager and used as H seeds, the starting spectra that steer the analysis toward known components (see [Seeds, spectra, and W maps](03_seeds_spectral_and_spatial.md) for how seeds work, and [Concepts](../concepts.md) for the underlying model). This is useful when spectra were measured with a spectrometer or obtained from a reference measurement.

## Supported Use Case

Use external spectra when:

- the expected component spectrum is known before image analysis,
- spectra should be reused across datasets,
- fixed-H NNLS (the mode that locks the spectra and only fits the maps, see [02 Analysis modes](02_analysis_modes.md)) should be run with known spectral signatures,
- spectral priors should be independent of local ROI selection.

## Loading A Spectrum File

Use **Import > Spectra from file…** in the ROI manager, or drag the file from the file manager onto the ROI table or the **Seed spectra** plot. Several files can be dropped at once; each is imported in turn.

The spectrum loader can read common text-based spectrum formats such as:

- CSV,
- TXT,
- ASC.

After loading, assign each loaded spectrum to the desired component number.

A result-viewer `.preset` file (see [Load Lookup Table and Spectra Preset](03b_roi_manager.md#load-lookup-table-and-spectra-preset)) can be dropped onto the ROI manager the same way. TIFF stacks and session presets (`.json`) dropped there still go to the main window and load as usual.

![Loading a spectrum file from the ROI Manager. The loaded spectra appear as dummy ROI rows that can be assigned to components and plotted as spectra.](../assets/gifs/spectra_loading.gif)

## Example CSV Format

For CSV files, the first column is the spectral x-axis. All following columns are spectra. The first row is used as the header, and spectrum column names are used as seed names.

```csv
wavenumber,lipid,protein,background
2800,0.02,0.01,0.10
2850,1.00,0.20,0.12
2900,0.45,0.80,0.14
2950,0.20,1.00,0.16
3000,0.05,0.30,0.18
```

For wavelength-resolved data, the first column can be wavelength values instead:

```csv
wavelength_nm,Dye A,Dye B
500,0.90,0.05
550,0.45,0.20
600,0.10,0.85
650,0.02,1.00
```

On a calculated spectral axis, the loader treats the first column as numeric spectral positions and resamples the spectra onto the currently active image spectral axis. Therefore, the unit must match the image axis even if the first-column header uses a different text label. Header rows with numeric column names, as pandas writes them (`Wavenumber,0,1`), are recognised as headers.

For data with custom channel labels (for example filter combinations of a light-sheet or fluorescence setup), the first column can hold the channel labels instead. This is the format HS-MOSAIC itself writes with **Export spectrum as CSV…** when the spectral axis uses custom labels:

```csv
Channel Label, rel. Intensity (a.u.)
470/40 - 525/50,43927.0
546/10 - 632/60,4186.8
546/10 - 690/50,4725.3
```

Rows are matched to the image channels by label (ignoring case and spaces), so their order in the file does not matter. See [Matching The Spectral Axis](#matching-the-spectral-axis) for how other files are handled on a custom axis.

## Example TXT / ASC Format

TXT and ASC files are interpreted as one spectrum with two whitespace-separated columns:

```text
2800 0.02
2850 1.00
2900 0.45
2950 0.20
3000 0.05
```

The filename is used as the spectrum name.

Leading header or comment lines are ignored as long as the actual spectrum rows contain two numeric columns.

## What Appears In The ROI Table

Loaded spectra are stored as dummy ROI rows. They behave like seed rows but do not have a drawn ROI rectangle on the image.

These rows can be:

- named,
- assigned to components,
- plotted as spectra,
- saved in presets,
- reused on another field of view.

## Matching The Spectral Axis

The loaded spectrum is not used in its original file sampling. The GUI prepares the imported spectrum against the current image spectral axis and the prepared version is what seeded NNMF or fixed-H NNLS actually sees. How it is prepared depends on the spectral-axis mode (see [Spectral axis and channel labels](01a_spectral_axis_and_channel_labels.md)):

**Calculated axis, or a custom axis of numbers only** (a continuous range such as a Raman or wavelength scan, or custom positions such as `800, 900, 950` nm): the spectrum is linearly interpolated onto the image axis, and channels outside the file's range take the nearest file value (flat extrapolation). The file can have any sampling, but its unit must match the image axis. A file whose axis does not overlap the image axis at all is refused (usually a unit mix-up, such as nm against `cm^-1`).

**Custom / Manual axis with channel labels** (named channels such as filter combinations or dyes, with or without numeric values, or a custom axis with no points at all, i.e. plain channel indices): spectra are never interpolated, because a named filter channel is not a point on a continuous spectrum. Instead, the file's rows are matched to the image channels:

1. If the file's first column holds the image's channel labels, each row goes to the channel with that label. Extra channels in the file are left out.
2. If it holds exactly the image's channel values (one row per channel, in any order), each row goes to the channel with that value. On an axis made of labels only (or the default channel indices), these values are just the channel numbers `0, 1, 2, ...`: the rows are placed by number, with a **Spectrum Matched by Channel Number** warning, because nothing in the file confirms which filter channel each number means.
3. Otherwise, if the file has exactly one row per image channel, the rows are taken in file order: the first row to the first channel, and so on. The GUI shows a **Spectrum Matched by Channel Order** warning, because nothing in the file confirms the order. Check it before using the seed.
4. If the number of rows differs from the number of channels, the file is refused. A densely sampled spectrometer spectrum therefore cannot be loaded onto a filter-channel axis; average it over each filter's band first.

Before loading external spectra, check that the image spectral axis is correct.

For CRS/CARS/SRS data, check the Raman axis in `cm^-1`.

For wavelength-resolved data, check the wavelength axis in `nm`.

For fluorescence channels, check that custom labels or indices match the order of the image channels.

If the image wavenumbers or channel labels are changed later, spectra imported in this session are re-prepared to the new target axis (rows restored from a session preset keep their saved values). A spectrum matched by label or value is never silently re-ordered: if the new axis no longer confirms its channels (a renamed label, a switch to a calculated axis) but has the same number of channels, it keeps the values it had on each channel and an **Imported Spectrum Kept** warning says so (once, until a later axis confirms the match again). A spectrum that cannot be put on the new axis at all (a different number of channels, or a calculated axis it does not overlap) stops acting as an H seed, with an **Imported Spectra Don't Fit the Axis** warning, and acts as one again when the axis fits. A seed you switched off yourself stays off. Even so, the recommended workflow is still to confirm the spectral axis first and then import the external spectra so the plotted dummy ROI rows already match what you expect.

## Recommended Workflow

1. Load the image stack.
2. Confirm the spectral axis, units, and channel order.
3. Load external spectra.
4. Assign spectra to components.
5. Preview seeds.
6. Run fixed-H NNLS or seeded NNMF.
7. Save the preset.

For fixed-H NNLS, every component needs a valid final H seed. Missing components can be filled from the residual of the already seeded components, but external or ROI-derived spectra are preferable when exact fixed references are needed.
