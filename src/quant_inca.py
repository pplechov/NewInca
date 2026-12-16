# -*- coding: utf-8 -*-
"""
quant_inca.py -- INCA-compatible quantitative EDS analysis.

Why this module exists
----------------------
``analysis.quantify`` (the original newINCA algorithm) measures every line in a
window of +-0.55 FWHM of a *fixed* 120 eV peak, subtracts a local polynomial
background and divides by the standards table.  That is a sound method, but on
a project that INCA itself has quantified it disagrees with INCA by up to a
factor of two on oxygen and by 20-40 % on the heavier elements.

The differences are not a matter of taste; three of them are measurable and
this module fixes them:

1. **Peak width.**  The line width of an EDS detector is not 120 eV at every
   energy: INCA stores, for every line of the calibration, the width it fitted
   on its own standard spectra (``ProfileOptimizations.mdb``, column
   "Dispersion").  On the MSU X-Max 7 that is 23 eV at C K-alpha, 37 eV at O
   K-alpha, 70 eV at P K-alpha and 122 eV at Fe K-alpha.  A 120 eV window on
   the O line is three times too wide: it takes in the neighbouring carbon and
   Fe-L peaks and, worse, the *fraction* of a peak that falls inside a
   +-0.55 FWHM window depends on the ratio of the true width to the assumed
   one, so the old code under-measured narrow lines by a different factor than
   wide ones.  That single effect produces most of the element-dependent bias.

2. **Matrix correction.**  INCA applies XPP (Pouchou & Pichoir, exponential
   phi(rho z)), at the take-off angle of the calibration (the standards table
   stores "Elevation" -- 35 deg for the MSU profiles, not the 40 deg that was
   hard-wired).  The old code had the correction switched off by default, so a
   P K-alpha line in a Ca matrix (f ~ 0.74) and a Ca K-alpha line in the same
   matrix (f ~ 1.26) were compared as if the matrix did not exist.

3. **Element list and reporting.**  INCA quantifies the elements of its
   analysis list and deconvolves the rest; the carbon coating is modelled but
   never reported.  INCA also zeroes results below 0.1 sigma.

4. **Where the background is fitted.**  The old code fitted its polynomial in a
   band starting just outside the +-0.55 FWHM window, i.e. right where the
   tails of the peak itself still are; the sigma clipping then ate those tails
   and the "background" came out too low or too high by an amount that depends
   on the peak.  Here the band is +-8 sigma (3.4 FWHM) from the line, so it
   reaches continuum that the peak no longer reaches.  That single change is
   worth 20 percentage points of the median disagreement with INCA.

What is *not* reproduced
------------------------
INCA measures the same net intensities with Filtered Least Squares: a zero-area
"top hat" filter removes the continuum and the filtered reference profiles are
fitted to the filtered spectrum (manual 12.2.1).  Here the continuum is removed
with a local polynomial over a window that follows each line's own width and
the overlaps are separated by solving one linear system for all lines.  Both
procedures estimate the same quantity -- the net intensity of a line -- and on
synthetic spectra the one used here recovers a known area to 1-3 %, which is
the accuracy the comparison in README needs.
"""
import math, os, csv

try:
    import numpy as np
except Exception:                                     # pragma: no cover
    np = None

# --------------------------------------------------------------------------- #
#  line data
# --------------------------------------------------------------------------- #
# K-beta / K-alpha intensity ratio.  The standard is measured with the same
# profile, so only the *shape* of an element's profile matters: 20 % here is
# 2 % there.
KB_RATIO = {
    "C": 0.010, "N": 0.012, "O": 0.012, "F": 0.015, "Ne": 0.018,
    "Na": 0.023, "Mg": 0.031, "Al": 0.043, "Si": 0.052, "P": 0.088,
    "S": 0.098, "Cl": 0.108, "K": 0.120, "Ca": 0.122, "Ti": 0.135,
    "V": 0.137, "Cr": 0.138, "Mn": 0.135, "Fe": 0.133, "Co": 0.132,
    "Ni": 0.130, "Cu": 0.128, "Zn": 0.126, "Ga": 0.124, "Ge": 0.122,
    "As": 0.120, "Rb": 0.130, "Sr": 0.128, "Y": 0.126, "Zr": 0.124,
}

# L series, relative to L-alpha.  These lines matter even for an element that
# is quantified by its K line: Fe L-alpha (0.705 keV) sits next to O K-alpha
# (0.525) and Cr L-alpha (0.572) almost on top of it, so leaving them out of
# the model pushes their intensity into the oxygen.
L_BETA = 0.55
L_GAMMA = 0.03
L_LL = 0.10
L_LL_OFFSET = 0.090

# K absorption edges, keV
K_EDGE = {
    "C": 0.2838, "N": 0.4016, "O": 0.5320, "F": 0.6855, "Ne": 0.8669,
    "Na": 1.0721, "Mg": 1.3050, "Al": 1.5596, "Si": 1.8389, "P": 2.1455,
    "S": 2.4720, "Cl": 2.8224, "Ar": 3.2029, "K": 3.6084, "Ca": 4.0381,
    "Sc": 4.4928, "Ti": 4.9664, "V": 5.4658, "Cr": 5.9892, "Mn": 6.5395,
    "Fe": 7.1120, "Co": 7.7090, "Ni": 8.3328, "Cu": 8.9792, "Zn": 9.6586,
    "Ga": 10.3671, "Ge": 11.1031, "As": 11.8667, "Se": 12.6578,
    "Br": 13.4737, "Rb": 15.1990, "Sr": 16.1046, "Y": 17.0384,
    "Zr": 17.9977, "Nb": 18.9856, "Mo": 20.0000,
}

# L3 absorption edges, keV
L3_EDGE = {
    "K": 0.2940, "Ca": 0.3460, "Sc": 0.3990, "Ti": 0.4540, "V": 0.5120,
    "Cr": 0.5740, "Mn": 0.6390, "Fe": 0.7080, "Co": 0.7790, "Ni": 0.8550,
    "Cu": 0.9330, "Zn": 1.0200, "Ga": 1.1160, "Ge": 1.2170, "As": 1.3230,
    "Se": 1.4350, "Br": 1.5500, "Rb": 1.8040, "Sr": 1.9400, "Y": 2.0800,
    "Zr": 2.2220, "Nb": 2.3710, "Mo": 2.5200,
}


class LineSet:
    """Line energies of the calibration (calibration/lines.csv)."""

    def __init__(self, path):
        self.ka, self.kb, self.la, self.lb, self.ma = {}, {}, {}, {}, {}
        self.symbol = {}
        if path and os.path.isfile(path):
            with open(path, encoding="utf-8-sig") as fh:
                for r in csv.DictReader(fh):
                    sym, line = r.get("symbol"), r.get("line")
                    if not sym or line is None:
                        continue
                    try:
                        e = float(r["energy_keV"])
                        z = int(r["Z"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    self.symbol.setdefault(sym, z)
                    tab = {"Ka1": self.ka, "Kb1": self.kb, "La1": self.la,
                           "Lb1": self.lb, "Ma1": self.ma}.get(line)
                    if tab is not None:
                        tab[sym] = e


_lines = None


def lines(path=None):
    global _lines
    if _lines is None:
        _lines = LineSet(path or _default_lines_path())
    return _lines


def reset():
    """Forget cached tables (after the calibration folder changed)."""
    global _lines
    _lines = None


def _default_lines_path():
    try:
        import quant as Q
        return Q.physics_file("lines.csv")
    except Exception:
        return os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "..", "calibration", "lines.csv")


def z_of(sym):
    return lines().symbol.get(sym, 0)


# --------------------------------------------------------------------------- #
#  peak shapes
# --------------------------------------------------------------------------- #
class Resolution:
    """FWHM of the detector response, eV: fwhm^2 = noise^2 + slope * E."""

    def __init__(self, noise_ev=120.0, slope=0.0):
        self.noise = noise_ev
        self.slope = slope

    def fwhm(self, e_kev):
        return math.sqrt(max(self.noise * self.noise + self.slope * e_kev * 1000.0,
                             1.0))

    def sigma(self, e_kev):
        return self.fwhm(e_kev) / 2.3548

    @classmethod
    def fit(cls, points):
        """points: [(E_keV, FWHM_eV)] -> Resolution, least squares in FWHM^2."""
        pts = [(e, f) for e, f in points if e > 0 and f > 0]
        if not pts:
            return cls()
        if len(pts) == 1:
            return cls(noise_ev=pts[0][1])
        n = len(pts)
        xs = [e * 1000.0 for e, _f in pts]
        ys = [f * f for _e, f in pts]
        sx, sy = sum(xs), sum(ys)
        sxx = sum(x * x for x in xs)
        sxy = sum(x * y for x, y in zip(xs, ys))
        den = n * sxx - sx * sx
        if abs(den) < 1e-9:
            return cls(noise_ev=math.sqrt(max(sy / n, 1.0)))
        b = (n * sxy - sx * sy) / den
        a = (sy - b * sx) / n
        # A negative or tiny intercept means the low-energy points of the table
        # do not follow fwhm^2 = a + b E (the very soft end is broadened by the
        # detector, not by statistics).  Keep a sane noise floor and fit the
        # slope through it, otherwise every width below 1 keV is nonsense.
        floor = 100.0
        if a < floor or b < 0.0:
            a = floor
            sxx2 = sum(x * x for x in xs)
            b = sum(x * (y - a) for x, y in zip(xs, ys)) / sxx2 if sxx2 else 0.0
            if b < 0.0:
                b = 0.0
        return cls(noise_ev=math.sqrt(a), slope=b)

    def __repr__(self):
        return "<Resolution %.1f eV + %.4f eV/keV>" % (self.noise, self.slope)


def _pick(row, *names):
    """First of several column names that the row actually has (case-blind)."""
    low = {k.strip().lower(): v for k, v in row.items() if k}
    for n in names:
        if n.lower() in low:
            return low[n.lower()]
    raise KeyError(names[0])


class Peak:
    """One Gaussian line: energy and width in eV, weight relative to the main."""

    __slots__ = ("energy_ev", "sigma_ev", "weight")

    def __init__(self, energy_ev, sigma_ev, weight=1.0):
        self.energy_ev = energy_ev
        self.sigma_ev = max(sigma_ev, 1.0)
        self.weight = weight


class PeakShape:
    """Centroid offset and peak width INCA fitted for every line of the profile.

    ``ProfileOptimizations.mdb`` of a quant profile holds, per line, the shift of
    the fitted peak centroid from the tabulated energy ("Delta energy") and the
    fitted peak width ("Dispersion").  They are INCA's own numbers for this
    instrument and this is where the 23-122 eV span of the line widths comes
    from.
    """

    FILE = "peakshape.csv"

    def __init__(self, path=None):
        self.rows = {}
        self.path = path or self._find()
        if self.path and os.path.isfile(self.path):
            with open(self.path, encoding="utf-8-sig") as fh:
                for r in csv.DictReader(fh, delimiter=";"):
                    try:
                        z = int(_pick(r, "Z", "Atomic number"))
                        lt = int(_pick(r, "Line Type", "Line type"))
                        delta = float(_pick(r, "Delta energy (user)",
                                            "Delta energy"))
                        fwhm = float(_pick(r, "Dispersion (user)", "Dispersion"))
                    except (KeyError, TypeError, ValueError):
                        continue
                    self.rows[(z, lt)] = (delta, fwhm)

    def _find(self):
        """peakshape.csv of the profile that is being used, then any profile."""
        cands = []
        try:
            import quant as Q
            cands.append(Q.physics_file(self.FILE))
            root = Q.calibration_root()
            cands.append(os.path.join(root, self.FILE))
            pdir = os.path.join(root, "profiles")
            if os.path.isdir(pdir):
                for name in sorted(os.listdir(pdir)):
                    cands.append(os.path.join(pdir, name, self.FILE))
        except Exception:
            cands.append(os.path.join(
                os.path.dirname(os.path.abspath(__file__)),
                "..", "calibration", self.FILE))
        for p in cands:
            if p and os.path.isfile(p):
                return p
        return None

    def __bool__(self):
        return bool(self.rows)

    def delta(self, z, line_type=1000):
        r = self.rows.get((z, line_type))
        return r[0] if r else 0.0

    def fwhm(self, z, line_type=1000):
        r = self.rows.get((z, line_type))
        return r[1] if r else None

    def resolution(self):
        """Energy dependence of the widths INCA fitted on its standards."""
        pts = []
        t = lines()
        z2sym = {}
        for sym, z in t.symbol.items():
            if sym in t.ka:
                z2sym.setdefault(z, sym)
        for (z, lt), (_d, f) in self.rows.items():
            if lt != 1000:
                continue
            sym = z2sym.get(z)
            if sym:
                pts.append((t.ka[sym], f))
        return Resolution.fit(pts) if len(pts) >= 2 else None


class Merged:
    """max(sample, standards) width + 4 eV -- INCA equalises the resolutions
    before the fit so that the profiles and the spectrum have the same shape."""

    def __init__(self, sample, std, add_ev=4.0):
        self.sample = sample
        self.std = std
        self.add = add_ev

    def fwhm(self, e_kev):
        a = self.sample.fwhm(e_kev) if self.sample else 0.0
        b = self.std.fwhm(e_kev) if self.std else 0.0
        return max(a, b) + self.add

    def sigma(self, e_kev):
        return self.fwhm(e_kev) / 2.3548


def k_peaks(sym, res, delta_ka=0.0, delta_kb=0.0):
    """K series: K-alpha with weight 1, K-beta with weight KB_RATIO."""
    t = lines()
    if sym not in t.ka:
        return []
    out = [Peak(t.ka[sym] * 1000.0 + delta_ka, res.sigma(t.ka[sym]), 1.0)]
    if sym in t.kb:
        out.append(Peak(t.kb[sym] * 1000.0 + delta_kb,
                        res.sigma(t.kb[sym]), KB_RATIO.get(sym, 0.12)))
    return out


def l_peaks(sym, res):
    """L series: Ll + L-alpha + L-beta + M-alpha, weights relative to L-alpha."""
    t = lines()
    if sym not in t.la:
        return []
    e_la = t.la[sym]
    out = [Peak(e_la * 1000.0, res.sigma(e_la), 1.0)]
    if e_la - L_LL_OFFSET > 0.05:
        out.append(Peak((e_la - L_LL_OFFSET) * 1000.0,
                        res.sigma(e_la - L_LL_OFFSET), L_LL))
    if sym in t.lb:
        out.append(Peak(t.lb[sym] * 1000.0, res.sigma(t.lb[sym]), L_BETA))
    if sym in t.ma:
        out.append(Peak(t.ma[sym] * 1000.0, res.sigma(t.ma[sym]), L_GAMMA))
    return out


# --------------------------------------------------------------------------- #
#  net intensities
# --------------------------------------------------------------------------- #
WINDOW_FWHM = 1.20        # peak window, +-0.60 FWHM = +-1.4 sigma: all of it
BG_GAP_FWHM = 1.35        # the background fit starts outside this
BG_SPAN_FWHM = 8.00       # ... and ends here (3.4 FWHM: clean continuum)
BG_DEGREE = 3
BG_ITERS = 10
BG_NONNEGATIVE = True     # a continuum cannot be negative (see window_areas)
CRITICAL_FWHM = 1.50      # two quant lines closer than this are one overlap


def _gauss_fraction(centre, sigma, lo, hi):
    if sigma <= 0:
        return 1.0 if lo <= centre <= hi else 0.0
    a = (lo - centre) / (sigma * math.sqrt(2.0))
    b = (hi - centre) / (sigma * math.sqrt(2.0))
    return 0.5 * (math.erf(b) - math.erf(a))


def _local_background(c, lo, hi, c0, sigma, deg=BG_DEGREE, iters=BG_ITERS,
                      diagnostic=None):
    """Polynomial in channel number fitted beside a line and extrapolated under it."""
    n = len(c)
    half = max(c0 - lo, hi - c0)                    # half-width of the peak window
    span = max(BG_SPAN_FWHM * sigma, half + 12.0)   # enough channels to fit in
    glo = max(int(c0 - span), 1)
    ghi = min(int(c0 + span), n - 2)
    if ghi - glo < 12:
        return None
    x = np.arange(glo, ghi + 1, dtype=float)
    y = c[glo:ghi + 1]
    keep = (x < lo) | (x > hi)
    if keep.sum() < deg + 5:
        deg = max(int(keep.sum()) - 4, 1)
        if keep.sum() < deg + 4:
            return None
    use = keep.copy()
    for _ in range(iters):
        if use.sum() < deg + 3:
            break
        try:
            co = np.polyfit(x[use] - c0, y[use], deg)
        except Exception:
            return None
        r = y - np.polyval(co, x - c0)
        sig = 1.4826 * np.median(np.abs(r[use] - np.median(r[use])))
        sig = max(sig, 1.0)
        new = keep & (r < 2.0 * sig)
        if new.sum() < deg + 3 or new.sum() == use.sum():
            use = new
            break
        use = new
    co = np.polyfit(x[use] - c0, y[use], deg)
    if diagnostic is not None:
        diagnostic.update(channels=x.astype(int).tolist(), counts=y.tolist(),
                          fit_channels=x[use].astype(int).tolist())
    return co


def _net_window(c, e_ev, sigma_ev, ev_per_ch, zero_ch, diagnostic=None):
    """(net, err, window) of one peak window, or None when it does not fit.

    net is the counts of the window above a local cubic, err their Poisson
    uncertainty (the gross counts of the window), window its channel edges.
    """
    n = len(c)
    c0 = e_ev / ev_per_ch + zero_ch
    sigma = sigma_ev / ev_per_ch
    half = WINDOW_FWHM * sigma_ev / 2.0 / ev_per_ch
    lo_i, hi_i = int(round(c0 - half)), int(round(c0 + half))
    if lo_i < 2 or hi_i > n - 2 or hi_i <= lo_i:
        return None
    co = _local_background(c, lo_i, hi_i, c0, sigma, diagnostic=diagnostic)
    if co is None:
        return None
    x = np.arange(lo_i, hi_i + 1, dtype=float)
    bg = np.polyval(co, x - c0)
    # The continuum is a positive quantity.  A cubic fitted beside a steep
    # low-energy edge (the F window 0.65-0.70 keV sits right beside the O
    # K-alpha peak at 0.525, only 3.3 FWHM away) can dive below zero under
    # the window; subtracting a negative background ADDS counts, and the net
    # area then comes out larger than the gross one -- physically impossible,
    # and a mixture of the neighbour's counts reported as a new element.
    if BG_NONNEGATIVE:
        bg = np.maximum(bg, 0.0)
    net = float((c[lo_i:hi_i + 1] - bg).sum())
    gross = float(c[lo_i:hi_i + 1].sum())
    if diagnostic is not None:
        continuum = np.polyval(co, np.asarray(diagnostic["channels"]) - c0)
        if BG_NONNEGATIVE:
            continuum = np.maximum(continuum, 0.0)
        diagnostic.update(background=continuum.tolist(),
                          window=(lo_i - 0.5, hi_i + 0.5), net=net)
    return net, math.sqrt(max(gross, 1.0)), (lo_i - 0.5, hi_i + 0.5)


def window_areas(counts, components, ev_per_ch, zero_ch, critical=(), diagnostics=None):
    """Net intensities of all components, overlaps separated in one solve.

    ``components``: [(sym, series, [Peak, ...])], the main peak first.
    ``critical``: {(sym, series)} whose own quant line is overlapped beyond the
    detector resolution -- those get their whole line series into the fit.

    Each component is integrated in a window of +-0.6 FWHM of its own width
    around its own centroid; the continuum under it is a cubic fitted in the
    +-1.75 FWHM beside the window, with sigma clipping so that a neighbouring
    line is rejected instead of being absorbed.  The windows of different
    components can contain the same photons (V K-beta 5.43 keV inside Cr
    K-alpha 5.41, Fe L-alpha 0.705 next to O K-alpha 0.525), so the measured
    counts are then explained by a linear model: every component contributes its
    main line plus its satellites at their fixed relative intensities, and a
    non-negative least squares splits the shared counts between them.  What
    comes back is the area of each main line.

    A window only tests the model where the main line is.  When two quant lines
    are closer than the detector resolves them -- Sr L-alpha 1.8065 keV and Si
    K-alpha 1.740 do sit 66 eV apart at a 70 eV FWHM -- that is not enough: a
    model that puts all the counts into Sr L-alpha predicts nothing where Sr
    L-beta (1.872) should be, and no equation notices.  INCA fits the whole
    filtered spectrum for this reason and deconvolves on the shape of the whole
    series.  For such a pair the windows of Ll / L-beta / K-beta join the same
    solve as extra rows, so the shape of the series is tested against the data
    and Si is no longer read as Sr.
    """
    c = np.asarray(counts, dtype=float)
    obs, errs, wins, rowcomp = [], [], [], []

    def add(e_ev, sigma_ev, comp):
        diagnostic = {} if diagnostics is not None else None
        got = _net_window(c, e_ev, sigma_ev, ev_per_ch, zero_ch, diagnostic)
        if got is None:
            obs.append(0.0)
            errs.append(1e9)
            wins.append(None)
        else:
            net, err, win = got
            obs.append(net)
            errs.append(err)
            wins.append(win)
            if diagnostics is not None:
                sym, series, _ = components[comp]
                diagnostic.update(symbol=sym, series=series, energy_ev=e_ev)
                diagnostics.append(diagnostic)
        rowcomp.append(comp)

    keys = [(sym, series) for sym, series, _p in components]
    for i, (_sym, _series, peaks) in enumerate(components):
        add(peaks[0].energy_ev, peaks[0].sigma_ev, i)
    for i, (sym, series, peaks) in enumerate(components):
        if (sym, series) not in critical:
            continue
        for p in peaks[1:]:
            add(p.energy_ev, p.sigma_ev, i)
    # linear model: how much of component b lands in the window of row a
    M = np.zeros((len(wins), len(components)))
    for a, win in enumerate(wins):
        if win is None:
            M[a, rowcomp[a]] = 1.0
            continue
        lo, hi = win
        for b, (_sym, _series, peaks) in enumerate(components):
            for p in peaks:
                M[a, b] += p.weight * _gauss_fraction(p.energy_ev / ev_per_ch
                                                     + zero_ch,
                                                     p.sigma_ev / ev_per_ch,
                                                     lo, hi)
    obs = np.asarray(obs, dtype=float)
    errs = np.asarray(errs, dtype=float)
    wgt = 1.0 / np.maximum(errs, 1.0)
    amp = _solve_nonneg(M * wgt[:, None], obs * wgt)
    out = {}
    for i, key in enumerate(keys):
        out[key] = (float(amp[i]), float(errs[i]))
    return out


def _solve_nonneg(M, b, rounds=40):
    """Least squares with non-negative amplitudes: drop the worst, solve again."""
    m, n = M.shape
    active = list(range(n))
    amps = np.zeros(n)
    while active:
        sub = M[:, active]
        try:
            sol, *_ = np.linalg.lstsq(sub, b, rcond=None)
        except Exception:
            break
        if (sol >= -1e-12).all() or len(active) == 1:
            amps[active] = np.maximum(sol, 0.0)
            break
        active.pop(int(np.argmin(sol)))
        if rounds <= 0:
            amps[active] = np.maximum(sol, 0.0)
            break
        rounds -= 1
    return amps


# --------------------------------------------------------------------------- #
#  resolution of the measured spectrum
# --------------------------------------------------------------------------- #
def peak_widths(counts, ev_per_ch, zero_ch, min_height=1200.0):
    """[(E_keV, FWHM_eV)] of the strong, well isolated peaks of a spectrum."""
    c = np.asarray(counts, dtype=float)
    n = len(c)
    if n < 200:
        return []
    base = float(np.percentile(c[max(10, int(0.05 * n)):], 40))
    floor = max(min_height, 0.02 * float(c.max()))
    out = []
    for i in range(30, n - 2):
        if not (c[i] > c[i - 1] and c[i] >= c[i + 1]):
            continue
        h = c[i] - base
        if h < floor:
            continue
        half = base + h / 2.0
        l = i
        while l > 2 and c[l] > half:
            l -= 1
        r = i
        while r < n - 3 and c[r] > half:
            r += 1
        if c[l] > half or c[r] > half:
            continue
        d1 = c[l] - c[l + 1]
        d2 = c[r - 1] - c[r]
        xl = l + (c[l] - half) / d1 if abs(d1) > 1e-9 else float(l)
        xr = r - 1 + (c[r - 1] - half) / d2 if abs(d2) > 1e-9 else float(r - 1)
        fw = (xr - xl) * ev_per_ch
        if 15.0 <= fw <= 400.0:
            out.append(((i - zero_ch) * ev_per_ch / 1000.0, fw, h))
    # keep the strongest of every cluster, and only those that are isolated
    keep = []
    for e, fw, h in sorted(out, key=lambda t: -t[2]):
        if any(abs(e - e2) < 4.0 * fw2 / 1000.0 for e2, fw2, _h2 in keep):
            continue
        keep.append((e, fw, h))
    return [(e, fw) for e, fw, _h in keep[:8]]


def spectrum_resolution(counts, ev_per_ch, zero_ch):
    """Resolution curve of this spectrum, or None when it cannot be measured."""
    pts = peak_widths(counts, ev_per_ch, zero_ch)
    if len(pts) < 2:
        return None
    res = Resolution.fit(pts)
    if not (20.0 <= res.fwhm(0.525) <= 120.0
            and 40.0 <= res.fwhm(6.404) <= 260.0):
        return None
    return res


# --------------------------------------------------------------------------- #
#  XPP matrix correction  (Pouchou & Pichoir; after the PAP formulation)
# --------------------------------------------------------------------------- #
def _mean_ionisation_kev(z):
    """Berger-Seltzer mean ionization potential, keV."""
    return (9.76 * z + 58.5 * z ** (-0.19)) / 1000.0


_AW = {}


def atomic_weight(z):
    if not _AW:
        try:
            import quant as Q
            for zz, row in Q._load()["el"].items():
                _AW[int(zz)] = float(row["atomic_weight"])
        except Exception:
            pass
    return _AW.get(z, float(max(z, 1) * 2.0))


def edge_energy(sym, series):
    tab = K_EDGE if series == "K" else L3_EDGE
    if sym in tab:
        return tab[sym]
    t = lines()
    base = (t.ka if series == "K" else t.la).get(sym) or 1.0
    return base * (1.11 if series == "K" else 1.02)


class XPP:
    """The XPP phi(rho z) of one material for one line.

    phi(rho z) = A exp(-a rho z) + (B rho z + phi0 - A) exp(-b rho z)

    The parameters follow Pouchou & Pichoir: R from the backscatter loss factor,
    the stopping power integral, the surface ionization phi(0), the mass depth
    of the maximum and the area F.  ``fchi`` is the integral of phi times the
    absorption exp(-chi rho z), which is the measured intensity of the line.
    """

    def __init__(self, comp):
        self.comp = {z: w for z, w in comp.items() if w > 0}

    def M(self):
        return sum(w * z / atomic_weight(z) for z, w in self.comp.items())

    def J(self):
        m = self.M()
        if m <= 0:
            return 0.1
        return math.exp(sum(w * (z / atomic_weight(z)) * math.log(_mean_ionisation_kev(z))
                            for z, w in self.comp.items()) / m)

    def Zbar(self):
        return sum(w * math.sqrt(z) for z, w in self.comp.items()) ** 2

    def parameters(self, sym, series, e0_kev):
        j = max(self.J(), 0.05)
        mmat = max(self.M(), 1e-6)
        zbar = max(self.Zbar(), 1.0)
        e_l = edge_energy(sym, series)
        u0 = e0_kev / e_l
        v0 = e0_kev / j
        if u0 <= 1.0 or v0 <= 1.0:
            raise ValueError("E0 %.1f kV is below the %s %s edge (%.2f keV)"
                             % (e0_kev, sym, series, e_l))
        z = z_of(sym)
        if series == "K":
            m_exp = 0.86 + 0.12 * math.exp(-(z / 5.0) ** 2)
        elif series == "L":
            m_exp = 0.82
        else:
            m_exp = 0.78
        D = (6.6e-6, 1.12e-5 * (1.35 - 0.45 * j * j), 2.2e-6 / j)
        P = (0.78, 0.10, -0.5 + 0.25 * j)
        T = tuple(1.0 + pi - m_exp for pi in P)
        inv_s = u0 / (v0 * mmat) * sum(
            D[k] * ((v0 / u0) ** P[k]) *
            (T[k] * u0 ** T[k] * math.log(u0) - u0 ** T[k] + 1.0) / T[k] ** 2
            for k in range(3))
        q_la = math.log(u0) / ((u0 ** m_exp) * e_l ** 2)
        eta = 1.75e-3 * zbar + 0.37 * (1.0 - math.exp(-0.015 * zbar ** 1.3))
        wbar = 0.595 + eta / 3.7 + eta ** 4.55
        q = (2.0 * wbar - 1.0) / (1.0 - wbar)
        ju0 = 1.0 + u0 * (math.log(u0) - 1.0)
        G = ((u0 - 1.0 - (1.0 - 1.0 / u0 ** (1.0 + q)) / (1.0 + q))
             / ((2.0 + q) * ju0))
        R = 1.0 - eta * wbar * (1.0 - G)
        phi0 = 1.0 + 3.3 * (1.0 - 1.0 / (u0 ** (2.0 - 2.3 * eta))) * eta ** 1.2
        X = 1.0 + 1.3 * math.log(zbar)
        Y = 0.2 + zbar / 200.0
        f_over_rbar = 1.0 + X * math.log(1.0 + Y * (1.0 - 1.0 / u0 ** 0.42)) \
            / math.log(1.0 + Y)
        F = R * inv_s / q_la
        rbar = F / f_over_rbar if f_over_rbar >= phi0 else F / phi0
        b = math.sqrt(2.0) * (1.0 + math.sqrt(max(1.0 - rbar * phi0 / F, 0.0))) / rbar
        g = 0.22 * math.log(4.0 * zbar) * \
            (1.0 - 2.0 * math.exp(-zbar * (u0 - 1.0) / 15.0))
        h = 1.0 - 10.0 * (1.0 - 1.0 / (1.0 + u0 / 10.0)) / (zbar ** 2)
        Pv = min(g * h ** 4,
                 0.9 * b * rbar ** 2 * (b - 2.0 * phi0 / F)) * F / rbar ** 2
        denom = b * F * (2.0 - b * rbar) - phi0
        if abs(denom) < 1e-12:
            eps = 1e-6
        else:
            eps = ((Pv + b * (2.0 * phi0 - b * F)) / denom - b) / b
        if abs(eps) < 1e-6:
            eps = 1e-6 if eps >= 0 else -1e-6
        a = b * (1.0 + eps)
        B = (b * b * F * (1.0 + eps) - Pv - phi0 * b * (2.0 + eps)) / eps
        A = (B / b + phi0 - b * F) * (1.0 + eps) / eps
        return {"A": A, "a": a, "B": B, "b": b, "phi0": phi0, "F": F,
                "eps": eps, "U0": u0, "R": R, "invS": inv_s}

    @staticmethod
    def fchi(par, chi):
        """integral of phi(rho z) exp(-chi rho z) d(rho z), 0..infinity"""
        A, a = par["A"], par["a"]
        B, b, phi0 = par["B"], par["b"], par["phi0"]
        eps = par["eps"]
        return (phi0 + B / (b + chi)
                - A * b * eps / (b * (1.0 + eps) + chi)) / (b + chi)


def mac_of(comp_z, energy_kev):
    """mu/rho of a {Z: w} composition, cm2/g (calibration table)."""
    import quant as Q
    return sum(w * Q.mac(z, energy_kev) for z, w in comp_z.items() if w > 0)


def matrix_factor(sym, series, e_kev, comp_unk, comp_std, e0_kev=20.0,
                  take_off=35.0):
    """(factor, chi) with C = C_apparent * factor."""
    cosec = 1.0 / math.sin(math.radians(take_off))
    chi_unk = mac_of(comp_unk, e_kev) * cosec
    chi_std = mac_of(comp_std, e_kev) * cosec
    try:
        p_u = XPP(comp_unk).parameters(sym, series, e0_kev)
        p_s = XPP(comp_std).parameters(sym, series, e0_kev)
    except Exception:
        return 1.0, chi_unk
    f_u = XPP.fchi(p_u, chi_unk)
    f_s = XPP.fchi(p_s, chi_std)
    if f_u <= 0 or not math.isfinite(f_u) or not math.isfinite(f_s):
        return 1.0, chi_unk
    return f_s / f_u, chi_unk


# --------------------------------------------------------------------------- #
#  the analysis
# --------------------------------------------------------------------------- #
ZERO_SIGMA = 0.1
DETECT_SIGMA = 3.0        # a net area this many sigma above zero is a detection
PRESENT_FRACTION = 0.002   # 0.2 wt%: below this an element gets no L profile
DECONV_ONLY = ("C", "N")     # coating / surface species: modelled, not reported


def series_of(sym, e0_kev=20.0):
    """K or L for this element at this beam energy (INCA's overvoltage rule)."""
    t = lines()
    if sym in t.ka:
        ec = K_EDGE.get(sym, t.ka[sym] * 1.11)
        u = e0_kev / ec
        if u >= 1.05 and t.ka[sym] < e0_kev - 0.8:
            return "K"
    if sym in t.la:
        return "L"
    return "K"


def line_energy(sym, series):
    """Energy of the line actually used for quantification, keV.

    ``EL`` stores the K-alpha energy because that is what the classic method
    measures.  An element quantified through its L line must not be corrected
    for the absorption of its K line: Sr L-alpha 1.81 keV and Sr K-alpha
    14.17 keV sit on opposite sides of the detector efficiency and of every
    matrix in which strontium occurs.
    """
    t = lines()
    tab = t.ka if series == "K" else t.la
    return tab.get(sym)


def critical_pairs(series, res, crit_fwhm=CRITICAL_FWHM):
    """[((sym, series), (sym, series))] of quant lines that cannot be resolved.

    Only lines that are *quantified* count: the L profile of iron is modelled
    when iron is present, but the number reported for iron comes from its K
    line, so a Cr/Mn/Fe L-alpha cluster is not an ambiguity in the result.  A
    pair like Sr L-alpha and Si K-alpha is: both are the lines the report is
    built from, and neither can be split from the other by a single window.
    """
    pts = []
    for sym, ser in series.items():
        e = line_energy(sym, ser)
        if e:
            pts.append(((sym, ser), e, res.fwhm(e) / 1000.0))   # keV, like e
    out = []
    for i in range(len(pts)):
        for j in range(i + 1, len(pts)):
            (ka, ea, fa), (kb, eb, fb) = pts[i], pts[j]
            if abs(ea - eb) < crit_fwhm * max(fa, fb):
                out.append((ka, kb))
    return out


def critical_keys(pairs, present):
    """{(sym, series)} whose own line is unresolved *and* worth resolving.

    The pair only matters when both lines carry a real peak: in a Sr-rich glass
    with almost no silicon, Sr L-alpha is measurable even though a silicon-rich
    sample would hide it completely.
    """
    return {k for a, b in pairs
            if a[0] in present and b[0] in present for k in (a, b)}


def std_line(std, sym, series):
    """Standards row of the line that is actually measured, or None.

    ``analysis.load_standards`` keeps, for every element, the rows of the K, L
    and M lines the table holds.  Which one applies is decided by the series the
    overvoltage rule picked, exactly as INCA divides the sample intensity by the
    intensity its standard gave *on the same line*.  A table that predates this
    (only the K-alpha row) still works for K; for L it returns None, and the
    element is then honestly reported as having no standard for that line
    instead of being divided by a K-alpha intensity it never produced.
    """
    row = std.get(sym) or {}
    lines_tab = row.get("lines") or {}
    got = lines_tab.get({"K": 1000, "L": 1001, "M": 1002}.get(series, 1000))
    if got and got.get("area") and got.get("conc"):
        return got
    if series == "K" and row.get("area"):
        return row
    return None


def build_components(elements, res, shape, with_l=None):
    """[(sym, series, [Peak, ...])] -- K profile of every element, L where needed.

    The L lines of an element that is quantified through its K line are only
    modelled when that element is actually there (``with_l``): an unused L
    profile is a nearly collinear extra column -- V L-alpha (0.511 keV) sits
    14 eV from O K-alpha -- and the fit would then split the oxygen peak
    between the two.  INCA has the same problem and solves it by fitting only
    the profiles of the elements in the analysis list.
    """
    comps = []
    for sym in elements:
        z = z_of(sym)
        if not z:
            continue
        d_ka = shape.delta(z, 1000) if shape else 0.0
        d_kb = shape.delta(z, 1001) if shape else 0.0
        kp = k_peaks(sym, res, d_ka, d_kb)
        if kp:
            comps.append((sym, "K", kp))
        if with_l is None or sym in with_l:
            lp = l_peaks(sym, res)
            if lp:
                comps.append((sym, "L", lp))
    return comps


def _as_z(comp):
    out = {}
    for sym, w in comp.items():
        z = z_of(sym)
        if z:
            out[z] = out.get(z, 0.0) + w
    return out


def std_composition(std, sym):
    """Full composition of a standard, {Z: w}, for the absorption side."""
    cs = std[sym].get("comp")
    if cs:
        return cs
    try:
        import analysis as A
        row = A.EL.get(sym)
        if row and row[2]:
            if row[2] in A.STD_COMP:
                return A.STD_COMP[row[2]]
            w = A._counts_to_weights(A._parse_formula(row[2]) or {})
            if w:
                return w
    except Exception:
        pass
    z = z_of(sym)
    return {z: 1.0} if z else {}


def quantify(counts, std, elements=None, ev_per_ch=None, zero_ch=None,
             e0_kev=20.0, take_off=35.0, absorption=True, shape=None, res=None,
             deconv_only=DECONV_ONLY, zero_sigma=ZERO_SIGMA, diagnostics=None):
    """One spectrum -> (comp, details).

    ``std``: analysis.load_standards() -> {sym: {z, e, conc, area, label, comp}}.
    ``elements``: symbols to put into the model (default: everything in ``std``).
    Returns weight fractions normalised over the quantified elements.
    """
    if ev_per_ch is None or zero_ch is None:
        raise ValueError("ev_per_ch and zero_ch are required")
    counts = np.asarray(counts, dtype=float)
    if len(counts) < 200:
        return {}, {"failed": True}
    if elements is None:
        elements = list(std)
    elements = [s for s in elements if z_of(s)]
    if not elements:
        return {}, {"failed": True}
    shape = shape if shape is not None else PeakShape()
    if res is None:
        # INCA broadens the spectrum and every profile to one common width,
        # 4 eV above the worst of them.  The widths it fitted for the profile
        # are the reference here; the width measured on this very spectrum is
        # only used when the profile does not carry a peak-shape table.
        std_res = shape.resolution() if shape else None
        res = Merged(None if std_res else
                     spectrum_resolution(counts, ev_per_ch, zero_ch),
                     std_res, 4.0)
    elif isinstance(res, Resolution):
        res = Merged(res, None, 0.0)
    merged = res

    quant = [s for s in elements if s in std and s not in deconv_only
             and std[s]["area"] > 0 and std[s]["conc"] > 0]
    if not quant:
        return {}, {"failed": True, "areas": {}}
    # INCA keys its standards by element *and line*: an element measured on its
    # L line is divided by the intensity the standard gave on that L line, not
    # on its K line.  The table holds both (SrF2 has 0.026 on K-alpha and 1.54
    # on L-alpha), so a fallback from one to the other is a factor of sixty.
    series = {}
    rows = {}
    no_line = []
    for s in quant:
        ser = series_of(s, e0_kev)
        row = std_line(std, s, ser)
        if row is None or row["area"] <= 0 or row["conc"] <= 0:
            no_line.append(s)
            continue
        series[s] = ser
        rows[s] = row
    quant = [s for s in quant if s in rows]
    if not quant:
        return {}, {"failed": True, "areas": {}, "no_line_standard": no_line}
    pairs = critical_pairs(series, merged)

    # pass 1: K profiles only -- decides which elements are really there
    areas = window_areas(counts, build_components(elements, merged, shape, ()),
                         ev_per_ch, zero_ch, diagnostics=diagnostics)
    prelim = {}
    for sym in quant:
        a = areas.get((sym, series[sym]), (0.0, 0.0))[0]
        prelim[sym] = max(a, 0.0) * rows[sym]["conc"] / rows[sym]["area"]
    t = sum(prelim.values()) or 1.0
    present = set()
    for s, v in prelim.items():
        a, err = areas.get((s, series[s]), (0.0, 0.0))
        # "present" needs both a share of the composition and a peak above the
        # noise: three counts in a window are not a detection, whatever they do
        # to the concentration when the standard intensity is tiny
        if v / t >= PRESENT_FRACTION and a > max(3.0 * err, 5.0):
            present.add(s)
        elif series[s] == "L":
            present.add(s)
    # pass 2: the L lines of the elements that are present join the model; the
    # pairs of quant lines that are too close to split get their whole series in
    critical = critical_keys(pairs, present)
    if present:
        comps = build_components(elements, merged, shape, present)
        if diagnostics is not None:
            diagnostics.clear()
        areas = window_areas(counts, comps, ev_per_ch, zero_ch, critical, diagnostics)
        for sym in quant:
            a = areas.get((sym, series[sym]), (0.0, 0.0))[0]
            prelim[sym] = max(a, 0.0) * rows[sym]["conc"] / rows[sym]["area"]

    raw = {s: v for s, v in prelim.items()}
    if sum(raw.values()) <= 0:
        return {}, {"failed": True, "areas": {}}
    total = sum(raw.values())
    comp = {k: v / total for k, v in raw.items()}

    factors = {}
    if absorption:
        comp_z = _as_z(comp)
        for _ in range(60):
            new = {}
            for sym, k in raw.items():
                cs = std_composition(rows, sym)
                e_line = line_energy(sym, series[sym]) or rows[sym]["e"]
                fac, _chi = matrix_factor(sym, series[sym], e_line,
                                          comp_z, cs, e0_kev, take_off)
                factors[sym] = fac
                new[sym] = k * fac
            t = sum(new.values())
            if t <= 0:
                break
            new = {k: v / t for k, v in new.items()}
            if max(abs(new[k] - comp[k]) for k in new) < 1e-7:
                comp = new
                break
            comp = new
            comp_z = _as_z(comp)

    out = {}
    sigmas = {}
    for sym in quant:
        a, aerr = areas.get((sym, series[sym]), (0.0, 0.0))
        if a <= 0:
            out[sym] = 0.0
            sigmas[sym] = 0.0
            continue
        s = abs(comp[sym]) * aerr / a
        sigmas[sym] = s
        # not detected: the net area is not three standard deviations of the
        # window's gross counts (this is what keeps a 3-count peak at 14 keV
        # from becoming 2 wt% Sr when the standard intensity is tiny)
        if a <= DETECT_SIGMA * aerr or (s > 0 and comp[sym] < zero_sigma * s):
            out[sym] = 0.0
        else:
            out[sym] = comp[sym]
    details = {"areas": {k: v[0] for k, v in areas.items()},
               "series": series, "raw": raw, "factors": factors,
               "sigma": sigmas, "resolution": merged,
               "sample_resolution": res,
               "no_line_standard": no_line,
               "unresolved": sorted(critical)}
    return out, details


# keep the old name working
def quantify_spectrum(sp, std, **kw):
    """One inca_ipj.Spectrum -> (comp, details), using the project's calibration."""
    ev_per_ch, zero_ch = sp.calibration()
    kw.setdefault("ev_per_ch", ev_per_ch)
    kw.setdefault("zero_ch", zero_ch)
    return quantify(sp.counts(), std, **kw)
