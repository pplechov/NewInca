# -*- coding: utf-8 -*-
"""app.py -- the graphical interface of newINCA (one Tk window per platform)."""
import os, sys, threading, traceback, queue, configparser, datetime, math, json

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from tkinter import font as tkfont

import inca_ipj as I
import points as ptmod
import pipeline
import render
import analysis
import quant as Q

APP_DIR = Q.app_dir()          # writable data folder: settings, sidecars, out
APP_TITLE = "newINCA — просмотр и экспорт проектов INCA"
SUPPORTED = [("Проекты INCA", "*.ipj *.ipl *.IPJ *.IPL"), ("Все файлы", "*.*")]

# Tk substitutes a default when the family is missing, so one name per platform
# is enough; the label size stays the same on every OS.
UI_FONT = {"win32": "Segoe UI", "darwin": "Helvetica Neue"}.get(sys.platform,
                                                               "DejaVu Sans")

SPEC_BG = "#101418"
AXIS = "#8899aa"


def _fmt_counts(value):
    """An axis label for a number of counts: '%g' would turn the top of the
    scale into 1e+05, and a six-digit label does not fit the narrow axis"""
    value = float(value)
    for limit, suffix in ((1e9, "G"), (1e6, "M"), (1e3, "k")):
        if abs(value) >= limit:
            scaled = value / limit
            if abs(scaled - round(scaled)) < 1e-9:
                return "%d %s" % (round(scaled), suffix)
            return "%.1f %s" % (scaled, suffix)
    if abs(value - round(value)) < 1e-9:
        return "%d" % round(value)
    return "%.3g" % value


def _crossing(a, b, edge):
    """where the segment a-b meets the horizontal line y == edge"""
    (xa, ya), (xb, yb) = a, b
    if yb == ya:
        return (xb, edge)
    t = (edge - ya) / (yb - ya)
    return (xa + t * (xb - xa), edge)


def _runs_inside(points, lo, hi):
    """Split a flat [x, y, x, y, ...] polyline into the parts with lo <= y <= hi.

    A Tk canvas has no clipping rectangle, so a curve that leaves the zoomed
    intensity window would be drawn over the axes; each run is cut exactly on
    the border instead.  A steep edge leaves the window on one side and comes
    back on the other, and the bit between the two crossings must survive.
    Returns a list of flat point lists.
    """
    pts = [(points[i], points[i + 1]) for i in range(0, len(points) - 1, 2)]
    runs, run = [], []

    def flush():
        if len(run) >= 4:
            runs.append(list(run))
        del run[:]

    for a, b in zip(pts, pts[1:]):
        inside_a, inside_b = lo <= a[1] <= hi, lo <= b[1] <= hi
        if inside_a and inside_b:
            if not run:
                run.extend(a)
            run.extend(b)
        elif inside_a:
            if not run:
                run.extend(a)
            run.extend(_crossing(a, b, lo if b[1] < lo else hi))
            flush()
        elif inside_b:
            flush()
            run.extend(_crossing(a, b, lo if a[1] < lo else hi))
            run.extend(b)
        elif (a[1] < lo < hi < b[1]) or (b[1] < lo < hi < a[1]):
            flush()
            enters, leaves = (lo, hi) if a[1] < lo else (hi, lo)
            run.extend(_crossing(a, b, enters))
            run.extend(_crossing(a, b, leaves))
            flush()
        else:
            flush()
    flush()
    return runs


# --------------------------------------------------------------------------- #
#  UI settings: the last folders are remembered between runs
# --------------------------------------------------------------------------- #
def _ui_path():
    d = APP_DIR
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        d = os.path.dirname(os.path.abspath(__file__)) or "."
    return os.path.join(d, "ui.ini")


def ui_load():
    cp = configparser.ConfigParser(interpolation=None)
    try:
        cp.read(_ui_path(), encoding="utf-8")
    except Exception:
        pass
    return cp


def ui_save(cp):
    try:
        with open(_ui_path(), "w", encoding="utf-8") as fh:
            cp.write(fh)
    except Exception:
        pass


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        self.minsize(1000, 660)

        self._ui = ui_load()
        geo = self._ui.get("ui", "geometry", fallback="1280x820")
        try:
            self.geometry(geo)
        except Exception:
            self.geometry("1280x820")

        self.project_path = None
        self.proj = None
        self.records = []
        self.sidecar = {}
        self.outdir = self._ui.get("ui", "out_dir", fallback=os.path.join(APP_DIR, "out"))
        self.last_dir = self._ui.get("ui", "last_dir", fallback="")
        try:
            recent = json.loads(self._ui.get("ui", "recent_projects", fallback="[]"))
        except ValueError:
            recent = []
        self.recent_projects = ([path for path in recent if isinstance(path, str) and path][:10]
                                if isinstance(recent, list) else [])
        self.current_fov = None
        self.placed = []
        self.lines = []
        self._img_ref = None
        self._image_source = None
        self._image_status = ""
        self._field_width_um = None
        self._scale = 1.0
        self._image_zoom = 1.0
        self._image_center = (0, 0)
        self._image_drag = None
        self._profiles = []
        self._mac_sets = []
        self._logq = queue.Queue()
        self._std = None
        self._std_key = None
        self._export_finished = False
        self._minal_finished = False
        # the clipboard can only be touched from the main thread: the worker
        # leaves the table here and _drain_log puts it on the clipboard
        self._clipq = queue.Queue()
        # spectrum view: (energy_lo, energy_hi) in keV, None = whole spectrum
        self._view = None
        # the same for intensity, in the units of the chosen scale
        # (log10(counts+1) or counts), None = whole axis
        self._yview = None
        # left margin of the plot, set by the widest intensity label
        self._spec_left = 52
        self._spec_range = None
        # (eV per channel, zero channel) of the spectrum on the plot: a 1K
        # project has twice the channel width of a 2K one, so the axis has to
        # come from the spectrum itself and not from the module constants
        self._spec_axis = (I.EV_PER_CH, I.ZERO_CH)
        self._drag = None
        # composition table of the selected site: one row per analysis, plus a
        # cache keyed by the spectrum and the settings that change the numbers
        self._rows = []
        self._row_cache = {}

        self._build_ui()
        self._refresh_profiles()
        self._refresh_mac_sets()
        self.after(120, self._drain_log)
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.log("Готово. Откройте файл .ipj (или .ipl) через «Открыть проект…».")
        self.log("Калибровка: %s" % Q.active_profile().title)
        self.log("Коэффициенты поглощения: %s" % Q.mac_title())

    # ------------------------------------------------------------------ ui
    def _menu_arrow(self, parent, menu):
        """Draw a compact arrow without macOS's native menubutton decoration."""
        background = ttk.Style(self).lookup("TFrame", "background") or self.cget("background")
        arrow = tk.Canvas(parent, width=20, height=24, background=background,
                          borderwidth=0, highlightthickness=0, takefocus=True)
        arrow.pack(side=tk.LEFT, fill=tk.Y)

        def draw(_event=None):
            arrow.delete("all")
            x, y = arrow.winfo_width() / 2, arrow.winfo_height() / 2
            arrow.create_polygon(x - 3, y - 2, x + 3, y - 2, x, y + 2,
                                  fill="#444444", outline="")

        def popup(_event=None):
            arrow.focus_set()
            try:
                menu.tk_popup(arrow.winfo_rootx(), arrow.winfo_rooty() + arrow.winfo_height())
            finally:
                menu.grab_release()
            return "break"

        arrow.bind("<Configure>", draw)
        for event in ("<Button-1>", "<space>", "<Return>", "<Down>"):
            arrow.bind(event, popup)
        return arrow

    def _layout_toolbar(self, _event=None):
        """Wrap whole controls, keeping labels and dropdown arrows together."""
        available = max(1, self._toolbar.winfo_width() - 12)
        x, y, row_height = 0, 0, 0
        for item in self._toolbar_items:
            width, height = item.winfo_reqwidth(), item.winfo_reqheight()
            if x and x + width > available:
                x = 0
                y += row_height + 6
                row_height = 0
            item.place(x=x + 6, y=y + 4, width=width, height=height)
            x += width + 6
            row_height = max(row_height, height)
        self._toolbar.configure(height=y + row_height + 8)

    def _build_ui(self):
        bar = ttk.Frame(self)
        bar.pack(side=tk.TOP, fill=tk.X)
        self._toolbar = bar
        open_group = ttk.Frame(bar)
        ttk.Button(open_group, text="Открыть проект…", command=self.open_project).pack(side=tk.LEFT)
        self.recent_menu = tk.Menu(open_group, tearoff=False,
                                   postcommand=self._populate_recent_menu)
        self._menu_arrow(open_group, self.recent_menu)
        folder_button = ttk.Button(bar, text="Папка вывода…", command=self.choose_out)
        export_group = ttk.Frame(bar)
        self.btn_export = ttk.Button(export_group, text="Экспорт изображений и расчёт",
                                     command=self.export_all, state=tk.DISABLED)
        self.btn_export.pack(side=tk.LEFT)
        self.export_menu = tk.Menu(bar, tearoff=False,
                                   postcommand=self._refresh_export_menu)
        self.export_menu.add_command(label="Экспортировать данное изображение",
                                     command=self.export_current_image)
        self._menu_arrow(export_group, self.export_menu)
        # MINAL does not read .ipj: it reads a TAB table, so this is the one
        # button that hands the analyses over to it (and puts them on the
        # clipboard, which MINAL also pastes)
        self.btn_minal = ttk.Button(bar, text="Для MINAL (TAB)…",
                                    command=self.export_minal, state=tk.DISABLED)
        calibration_group = ttk.Frame(bar)
        ttk.Label(calibration_group, text="Калибровка:").pack(side=tk.LEFT, padx=(0, 4))
        self.profile_box = ttk.Combobox(calibration_group, state="readonly", width=30)
        self.profile_box.pack(side=tk.LEFT)
        self.profile_box.bind("<<ComboboxSelected>>", self.on_profile_change)
        help_button = ttk.Button(bar, text="?", width=3, command=self.show_calibration)

        self.absorb_var = tk.BooleanVar(value=Q.absorption_enabled())
        absorption_button = ttk.Checkbutton(bar, text="поправка", variable=self.absorb_var,
                                            command=self.on_absorption_change)
        mac_group = ttk.Frame(bar)
        ttk.Label(mac_group, text="μ/ρ:").pack(side=tk.LEFT, padx=(0, 4))
        self.mac_box = ttk.Combobox(mac_group, state="readonly", width=22)
        self.mac_box.pack(side=tk.LEFT)
        self.mac_box.bind("<<ComboboxSelected>>", self.on_mac_change)
        algo_group = ttk.Frame(bar)
        ttk.Label(algo_group, text="Метод:").pack(side=tk.LEFT, padx=(0, 4))
        self.algo_box = ttk.Combobox(algo_group, state="readonly", width=17,
                                     values=("как INCA (XPP)", "прежний"))
        self.algo_box.pack(side=tk.LEFT)
        self.algo_box.bind("<<ComboboxSelected>>", self.on_algorithm_change)
        self.algo_box.current(0 if Q.algorithm() == "inca" else 1)
        self._toolbar_items = (open_group, folder_button, export_group, self.btn_minal,
                               algo_group, mac_group, absorption_button,
                               calibration_group, help_button)
        bar.bind("<Configure>", self._layout_toolbar)
        self.after_idle(self._layout_toolbar)

        pw = ttk.PanedWindow(self, orient=tk.HORIZONTAL)
        pw.pack(fill=tk.BOTH, expand=True, padx=6, pady=4)

        left = ttk.Frame(pw, width=330)
        pw.add(left, weight=0)
        ttk.Label(left, text="Содержимое проекта").pack(anchor="w")
        self.tree = ttk.Treeview(left, selectmode="browse")
        self.tree.pack(fill=tk.BOTH, expand=True, pady=(2, 2))
        self.tree.bind("<<TreeviewSelect>>", self.on_select)

        right = ttk.Frame(pw)
        pw.add(right, weight=1)

        vp = ttk.PanedWindow(right, orient=tk.VERTICAL)
        vp.pack(fill=tk.BOTH, expand=True)

        # --- image + composition table ----------------------------------
        top = ttk.Frame(vp)
        vp.add(top, weight=3)
        self.viewer = ttk.PanedWindow(top, orient=tk.HORIZONTAL)
        self.viewer.pack(fill=tk.BOTH, expand=True)

        image_side = ttk.Frame(self.viewer)
        self.viewer.add(image_side, weight=3)
        self.canvas = tk.Canvas(image_side, background="#2b2b2b", highlightthickness=0,
                                width=520, height=300, takefocus=True)
        self.canvas.pack(fill=tk.BOTH, expand=True)
        self.canvas.bind("<Configure>", self._resize_image)
        self.canvas.bind("<Button-1>", self._image_press)
        self.canvas.bind("<B1-Motion>", self._drag_image)
        self.canvas.bind("<ButtonRelease-1>", self._image_release)
        self.canvas.bind("<Double-Button-1>", self._reset_image)
        for sequence in ("<MouseWheel>", "<Control-MouseWheel>", "<Button-4>",
                         "<Button-5>", "<Control-Button-4>", "<Control-Button-5>"):
            self.canvas.bind(sequence, self._image_wheel)
        if sys.platform == "darwin":
            self.canvas.bind("<Command-MouseWheel>", self._image_wheel)
        for factor, sequences in (
            (1.25, ("plus", "equal", "KP_Add", "Control-plus", "Control-equal",
                    "Control-KP_Add", "Shift-Up")),
            (0.8, ("minus", "KP_Subtract", "Control-minus", "Control-KP_Subtract",
                   "Shift-Down")),
        ):
            for sequence in sequences:
                self.canvas.bind(f"<{sequence}>", lambda e, f=factor: self._zoom_image(f))
        for key, dx, dy in (("Left", -0.12, 0), ("Right", 0.12, 0),
                            ("Up", 0, -0.12), ("Down", 0, 0.12)):
            self.canvas.bind(f"<{key}>", lambda e, x=dx, y=dy: self._pan_image(x, y))
        self.canvas.bind("<Home>", self._reset_image)

        # the table of compositions sits to the right of the photo; the sash
        # can be dragged, and the paned window grows it with the window
        self.table_side = ttk.Frame(self.viewer, width=420, padding=(6, 0, 6, 0))
        self.table_side.pack_propagate(False)
        self.viewer.add(self.table_side, weight=1)
        self._build_table(self.table_side)

        # --- analyses + spectrum + info ---------------------------------
        bottom = ttk.Frame(vp)
        vp.add(bottom, weight=3)
        hp = ttk.PanedWindow(bottom, orient=tk.HORIZONTAL)
        hp.pack(fill=tk.BOTH, expand=True)

        lf = ttk.Frame(hp, width=230)
        hp.add(lf, weight=0)
        ttk.Label(lf, text="Анализы участка").pack(anchor="w")
        self.lst = tk.Listbox(lf, exportselection=False, width=30)
        self.lst.pack(fill=tk.BOTH, expand=True, pady=(2, 0))
        self.lst.bind("<<ListboxSelect>>", self.on_analysis_select)

        rf = ttk.Frame(hp)
        hp.add(rf, weight=1)
        self.spectrum_controls = ttk.Frame(rf)
        self.spectrum_controls.pack(fill=tk.X)
        scale_controls = ttk.Frame(self.spectrum_controls)
        ttk.Label(scale_controls, text="Шкала интенсивности").pack(side=tk.LEFT)
        self.spectrum_scale = ttk.Combobox(
            scale_controls, values=("Логарифмическая", "Линейная"),
            state="readonly")
        # linear first: the peak height is what the eye compares, and the log
        # scale is one click away when the low end needs lifting
        self.spectrum_scale.current(1)
        self.spectrum_scale.pack(side=tk.LEFT, padx=6)
        self.spectrum_scale.bind("<<ComboboxSelected>>", self._on_scale_change)
        view_controls = ttk.Frame(self.spectrum_controls)
        ttk.Label(view_controls, text="Спектр").pack(side=tk.LEFT, padx=(8, 0))
        self.spectrum_view = ttk.Combobox(
            view_controls, values=("Исходный", "Расчётный фон", "После вычитания фона"),
            state="readonly")
        self.spectrum_view.current(0)
        self.spectrum_view.pack(side=tk.LEFT, padx=6)
        self.spectrum_view.bind("<<ComboboxSelected>>", self._on_spectrum_view_change)
        line_controls = ttk.Frame(self.spectrum_controls)
        ttk.Label(line_controls, text="Линия расчёта").pack(side=tk.LEFT)
        self.background_line = ttk.Combobox(line_controls, state="disabled")
        self.background_line.pack(side=tk.LEFT, padx=6)
        self.background_line.bind("<<ComboboxSelected>>", self._on_background_line_change)
        self._spectrum_control_groups = (scale_controls, view_controls, line_controls)
        for box in (self.spectrum_scale, self.spectrum_view, self.background_line):
            self._size_spectrum_list(box)
        self.spectrum_controls.bind("<Configure>", self._layout_spectrum_controls)
        self.after_idle(self._layout_spectrum_controls)
        self.background_status = tk.StringVar(value="")
        background_label = ttk.Label(rf, textvariable=self.background_status, wraplength=600)
        peak_controls = ttk.Frame(rf)
        peak_controls.pack(fill=tk.X)
        def update_background_status(*_args):
            if self.background_status.get():
                background_label.pack(fill=tk.X, before=peak_controls)
            else:
                background_label.pack_forget()
        self.background_status.trace_add("write", update_background_status)
        rf.bind("<Configure>", lambda e: background_label.configure(wraplength=max(100, e.width)))
        ttk.Label(peak_controls, text="Порог подписей").pack(side=tk.LEFT)
        self.peak_threshold = tk.DoubleVar(value=6)
        self.peak_threshold_text = tk.StringVar(value="6 %")
        ttk.Scale(peak_controls, from_=0, to=100, variable=self.peak_threshold,
                  command=self._change_peak_threshold, takefocus=True).pack(
                      side=tk.LEFT, fill=tk.X, expand=True, padx=6)
        ttk.Label(peak_controls, textvariable=self.peak_threshold_text,
                  width=6).pack(side=tk.LEFT)
        self.spectrum_details = ttk.PanedWindow(rf, orient=tk.VERTICAL)
        self.spectrum_details.pack(fill=tk.BOTH, expand=True)
        self.spec_canvas = tk.Canvas(self.spectrum_details, background=SPEC_BG, highlightthickness=0,
                                     height=230, takefocus=True)
        self.spectrum_details.add(self.spec_canvas, weight=1)
        self.spec_canvas.bind("<Configure>", lambda e: self._redraw_spectrum())
        # zoom / pan: keys +-, arrows, mouse wheel (Ctrl -- the other axis)
        # and dragging, which pans both axes at once
        self.spec_canvas.bind("<Button-1>", self._spec_press)
        self.spec_canvas.bind("<B1-Motion>", self._spec_drag)
        self.spec_canvas.bind("<ButtonRelease-1>", self._spec_release)
        self.spec_canvas.bind("<Double-Button-1>", lambda e: self._spec_reset())
        self.spec_canvas.bind("<MouseWheel>", self._spec_wheel)
        self.spec_canvas.bind("<Control-MouseWheel>", self._spec_wheel_y)
        if sys.platform == "darwin":
            # a Control-scroll is a system gesture on macOS
            self.spec_canvas.bind("<Command-MouseWheel>", self._spec_wheel_y)
        self.spec_canvas.bind("<Button-4>", lambda e: self._spec_zoom(1.25, e.x))
        self.spec_canvas.bind("<Button-5>", lambda e: self._spec_zoom(0.8, e.x))
        self.spec_canvas.bind("<Control-Button-4>", lambda e: self._y_zoom(1.25, e.y))
        self.spec_canvas.bind("<Control-Button-5>", lambda e: self._y_zoom(0.8, e.y))
        for seq in ("<plus>", "<equal>", "<KP_Add>"):
            self.spec_canvas.bind(seq, lambda e: self._spec_zoom(1.25))
        for seq in ("<minus>", "<KP_Subtract>"):
            self.spec_canvas.bind(seq, lambda e: self._spec_zoom(0.8))
        for seq, factor in (("<Control-plus>", 1.25), ("<Control-equal>", 1.25),
                            ("<Control-KP_Add>", 1.25), ("<Control-minus>", 0.8),
                            ("<Control-KP_Subtract>", 0.8),
                            ("<Shift-Up>", 1.25), ("<Shift-Down>", 0.8)):
            self.spec_canvas.bind(seq, lambda e, f=factor: self._y_zoom(f))
        for seq, frac in (("<Left>", -0.12), ("<Right>", 0.12)):
            self.spec_canvas.bind(seq, lambda e, f=frac: self._spec_pan(f))
        for seq, frac in (("<Up>", 0.12), ("<Down>", -0.12)):
            self.spec_canvas.bind(seq, lambda e, f=frac: self._y_pan(f))
        self.spec_canvas.bind("<Home>", lambda e: self._spec_reset())
        info_frame = ttk.Frame(self.spectrum_details)
        self.spectrum_details.add(info_frame, weight=0)
        self.info = tk.Text(info_frame, height=4, width=1, wrap="word", font=("Consolas", 9),
                            background="#f7f7f7")
        info_scroll = ttk.Scrollbar(info_frame, orient=tk.VERTICAL, command=self.info.yview)
        info_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.info.configure(yscrollcommand=info_scroll.set)
        self.info.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.info.configure(state=tk.DISABLED)

        self.status = tk.StringVar(value="")
        ttk.Label(self, textvariable=self.status, anchor="w",
                  relief=tk.SUNKEN, padding=(6, 2)).pack(fill=tk.X)

        logf = ttk.Frame(self)
        logf.pack(fill=tk.X, padx=6, pady=(0, 6))
        self.logbox = tk.Text(logf, height=6, wrap="word", state=tk.DISABLED)
        sb = ttk.Scrollbar(logf, command=self.logbox.yview)
        self.logbox.configure(yscrollcommand=sb.set)
        self.logbox.pack(side=tk.LEFT, fill=tk.X, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)

    # ------------------------------------------------------- composition table
    def _build_table(self, parent):
        """A row per analysis of the site, a column per component, and
        scrollbars in both directions: the oxide set is wider than any window
        and a site can hold dozens of analyses."""
        head = ttk.Frame(parent)
        head.pack(fill=tk.X)
        ttk.Label(head, text="Составы участка, мас. %").pack(side=tk.LEFT)
        self.table_note = tk.StringVar(value="")
        ttk.Label(head, textvariable=self.table_note,
                  foreground="#666666").pack(side=tk.RIGHT)

        style = ttk.Style(self)
        style.configure("Comp.Treeview", rowheight=21, font=(UI_FONT, 9))
        style.configure("Comp.Treeview.Heading", font=(UI_FONT, 9))
        # the analysis chosen in the list stays yellow even when the table
        # itself does not have the keyboard focus
        style.map("Comp.Treeview",
                  background=[("selected", "#ffe9a8")],
                  foreground=[("selected", "#101418")])

        grid = ttk.Frame(parent)
        grid.pack(fill=tk.BOTH, expand=True, pady=(2, 0))
        self.table = ttk.Treeview(grid, show="headings", selectmode="browse",
                                  style="Comp.Treeview")
        ysb = ttk.Scrollbar(grid, orient=tk.VERTICAL, command=self.table.yview)
        xsb = ttk.Scrollbar(grid, orient=tk.HORIZONTAL, command=self.table.xview)
        self.table.configure(yscrollcommand=ysb.set, xscrollcommand=xsb.set)
        self.table.grid(row=0, column=0, sticky="nsew")
        ysb.grid(row=0, column=1, sticky="ns")
        xsb.grid(row=1, column=0, sticky="ew")
        grid.rowconfigure(0, weight=1)
        grid.columnconfigure(0, weight=1)
        self.table.bind("<<TreeviewSelect>>", self._on_table_select)
        self.table.bind("<Shift-MouseWheel>", self._table_wheel)
        self.table.tag_configure("failed", foreground="#b03a2e")
        self._fill_table([])

    def _table_wheel(self, event):
        """Shift+wheel scrolls the wide table sideways."""
        delta = getattr(event, "delta", 0)
        if delta:
            self.table.xview_scroll(-2 if delta > 0 else 2, "units")
        return "break"

    def _refresh_table(self):
        """Rebuild the table of the current site, keeping its selected row."""
        if not self.current_fov:
            self._rows = []
            self._fill_table([])
            return
        self._rows = [self._quantify_row(n, sp)
                      for n, sp in enumerate(self.current_fov.spectra, 1)]
        self._fill_table(self._rows)
        picked = self._selected_spectrum()
        if picked:
            self._select_table_row(picked[0])

    def _fill_table(self, rows):
        cols = self._table_columns(rows)
        ids = tuple("c%d" % i for i in range(len(cols)))
        self.table.configure(columns=ids)
        for cid, (kind, key, head, width, anchor) in zip(ids, cols):
            self.table.heading(cid, text=head)
            self.table.column(cid, width=width, minwidth=26,
                              anchor=anchor, stretch=False)
        self.table.delete(*self.table.get_children())
        for row in rows:
            self.table.insert("", "end", iid=str(row["n"]),
                              values=self._table_values(row, cols),
                              tags=("failed",) if row.get("failed") else ())
        self.table.xview_moveto(0)
        if not rows:
            self.table_note.set("нет анализов" if self.current_fov
                                else "выберите участок")
            return
        note = "%d ан." % len(rows)
        failed = sum(1 for row in rows if row.get("failed"))
        errors = sum(1 for row in rows if row.get("error"))
        if failed - errors:
            note += " · неудачных: %d" % (failed - errors)
        if errors:
            note += " · без расчёта: %d" % errors
        self.table_note.set(note)

    def _table_columns(self, rows):
        """(kind, key, heading, width, anchor) of every column to show.

        Only the components that really occur at this site become columns: a
        complete seventeen-oxide sheet would be mostly empty on an olivine and
        force a horizontal scroll for nothing.  C, F and Cl have no conventional
        oxide and are shown as elements; O is not shown because it is already
        part of every oxide.
        """
        measured = [row for row in rows if row.get("comp")]
        oxides = [name for name in analysis.OXIDE_ORDER
                  if any((row.get("ox") or {}).get(name, 0.0) * 100 >= 0.005
                         for row in measured)]
        elements = [sym for sym, info in analysis.EL.items()
                    if info[2] is None and sym != "O"
                    and any((row.get("comp") or {}).get(sym, 0.0) * 100 >= 0.005
                            for row in measured)]
        cols = [("n", "n", "#", 32, "center"),
                ("id", "id", "спектр", 128, "w")]
        cols += [("ox", name, name, 58, "e") for name in oxides]
        cols += [("el", sym, "%s эл." % sym, 54, "e") for sym in elements]
        return cols

    def _table_values(self, row, cols):
        values = []
        for kind, key, _head, _width, _anchor in cols:
            if kind == "n":
                values.append(str(row["n"]))
            elif kind == "id":
                values.append(row["id"])
            elif row.get("failed"):
                values.append("—")
            elif kind == "ox":
                value = (row.get("ox") or {}).get(key, 0.0) * 100.0
                values.append("%.2f" % value if value >= 0.005 else "")
            else:
                value = (row.get("comp") or {}).get(key, 0.0) * 100.0
                values.append("%.2f" % value if value >= 0.005 else "")
        return values

    def _select_table_row(self, n):
        iid = str(n)
        if not self.table.exists(iid):
            return
        if tuple(self.table.selection()) == (iid,):
            return
        self.table.selection_set(iid)
        self.table.focus(iid)
        self.table.see(iid)

    def _on_table_select(self, _evt=None):
        """A click (or an arrow key) in the table selects that analysis."""
        if not self.current_fov:
            return
        picked = self.table.selection()
        if not picked:
            return
        try:
            n = int(picked[0])
        except ValueError:
            return
        if not (1 <= n <= len(self.current_fov.spectra)):
            return
        if self.lst.curselection() == (n - 1,):
            return
        self.lst.selection_clear(0, tk.END)
        self.lst.selection_set(n - 1)
        self.lst.see(n - 1)
        self.on_analysis_select()

    def _row_for(self, n):
        if 0 < n <= len(self._rows):
            row = self._rows[n - 1]
            if row.get("n") == n:
                return row
        return None

    def _quantify_row(self, n, sp):
        """One analysis as a table row, cached by the settings that matter.

        The table needs every analysis of the site, so the same spectrum is
        quantified again after a site, profile, μ/ρ or correction change; the
        cache keeps a second visit free and stops the info panel from repeating
        the work for the selected row.
        """
        row = {"n": n, "id": sp.id, "spectrum": sp}
        try:
            std = self._standards()
            key = (tuple(sp.path), self._std_key, bool(Q.absorption_enabled()),
                   Q.mac_file())
        except Exception as e:
            row["failed"] = True
            row["error"] = "нет данных для расчёта: %s" % e
            return row
        cached = self._row_cache.get(key)
        if cached is not None:
            row.update(cached)
            return row
        try:
            counts = sp.counts()
            if analysis.is_failed(counts):
                row["failed"] = True
                row["reason"] = "неудачная съёмка (нет пиков выше нуль-пика)"
            else:
                comp, ox, details = analysis.quantify_spectrum(sp, std)
                if not ox and set(comp) <= {"O"}:
                    row["failed"] = True
                    row["reason"] = "пиков выше порога нет"
                else:
                    row.update(comp=comp, ox=ox, details=details)
        except Exception as e:
            row["failed"] = True
            row["error"] = str(e)
        self._row_cache[key] = {k: v for k, v in row.items()
                                if k not in ("n", "id", "spectrum")}
        return row

    # ---------------------------------------------------------------- log
    def log(self, msg):
        """Tk is not thread safe and the export runs in a worker thread, so a
        message from another thread is queued and written by the main loop."""
        if threading.current_thread() is not threading.main_thread():
            self._logq.put(str(msg))
            return
        self._write_log(str(msg))

    def _write_log(self, msg):
        self.logbox.configure(state=tk.NORMAL)
        self.logbox.insert(tk.END, msg + "\n")
        self.logbox.see(tk.END)
        self.logbox.configure(state=tk.DISABLED)
        self.update_idletasks()

    def _drain_log(self):
        try:
            while True:
                self._write_log(self._logq.get_nowait())
        except queue.Empty:
            pass
        except Exception:
            pass
        try:
            while True:
                text, path = self._clipq.get_nowait()
                self.clipboard_clear()
                self.clipboard_append(text)
                self.update_idletasks()
                self.log("Таблица скопирована в буфер обмена — в MINAL: "
                         "Edit → Paste → Append (Ctrl+V).")
                self.log("Файл: %s" % path)
        except queue.Empty:
            pass
        except Exception as e:
            self.log("Не удалось положить таблицу в буфер обмена: %s" % e)
        if self._export_finished:
            self._export_finished = False
            if self.project_path:
                self.btn_export.configure(state=tk.NORMAL)
        if self._minal_finished:
            self._minal_finished = False
            if self.project_path:
                self.btn_minal.configure(state=tk.NORMAL)
        try:
            self.after(120, self._drain_log)
        except Exception:
            pass

    def on_close(self):
        cp = ui_load()
        if not cp.has_section("ui"):
            cp.add_section("ui")
        try:
            cp.set("ui", "geometry", self.geometry())
        except Exception:
            pass
        cp.set("ui", "out_dir", self.outdir)
        if self.last_dir:
            cp.set("ui", "last_dir", self.last_dir)
        ui_save(cp)
        self.destroy()

    # ------------------------------------------------------------ calibration
    def _refresh_profiles(self):
        self._profiles = Q.profiles()
        titles = [p.title for p in self._profiles]
        self.profile_box.configure(values=titles)
        active = Q.active_profile()
        for i, p in enumerate(self._profiles):
            if p.slug == active.slug:
                self.profile_box.current(i)
                break

    def on_profile_change(self, _evt=None):
        i = self.profile_box.current()
        if not (0 <= i < len(self._profiles)):
            return
        p = self._profiles[i]
        serial = self.proj.format.detector_serial if self.proj else ""
        Q.set_active_profile(p.slug, remember_for=serial)
        Q.reset_cache()
        self._std = None
        self._std_key = None
        self._row_cache.clear()
        self._refresh_mac_sets()
        self.log("Калибровка: %s (%s)" % (p.title, p.slug))
        if serial:
            self.log("  выбор запомнен для детектора S/N %s" % serial)
        self._refresh_table()
        if self.lst.curselection():
            self.on_analysis_select()

    # ------------------------------------------------------ absorption tables
    def _refresh_mac_sets(self):
        """fill the μ/ρ combobox; called at start and after a profile change"""
        self._mac_sets = Q.mac_sets()
        titles = [s.title for s in self._mac_sets]
        self.mac_box.configure(values=titles)
        active = Q.mac_file()
        for i, s in enumerate(self._mac_sets):
            if os.path.abspath(s.path) == os.path.abspath(active):
                self.mac_box.current(i)
                break
        else:
            if titles:
                self.mac_box.current(0)

    def on_mac_change(self, _evt=None):
        i = self.mac_box.current()
        if not (0 <= i < len(self._mac_sets)):
            return
        s = self._mac_sets[i]
        Q.set_active_mac_set(s.slug)
        Q.reset_cache()
        self._row_cache.clear()
        self.log("Коэффициенты поглощения: %s (%s)" % (s.title, os.path.basename(s.path)))
        self._refresh_table()
        if self.lst.curselection():
            self.on_analysis_select()

    def on_absorption_change(self):
        on = bool(self.absorb_var.get())
        Q.set_absorption_enabled(on)
        self._row_cache.clear()
        self.log("Поправка на поглощение: %s" % ("включена" if on else "выключена"))
        self._refresh_table()
        if self.lst.curselection():
            self.on_analysis_select()

    def on_algorithm_change(self, _evt=None):
        """switch between the INCA-compatible and the original algorithm"""
        algo = "inca" if self.algo_box.current() == 0 else "classic"
        Q.set_algorithm(algo)
        self._row_cache.clear()
        self.log("Метод: %s" % ("как INCA (XPP, ширины линий из профиля)"
                                if algo == "inca" else "прежний (окно/фон)"))
        self._refresh_table()
        if self.lst.curselection():
            self.on_analysis_select()

    def show_calibration(self):
        p = Q.active_profile()
        root = Q.calibration_root()
        files = []
        for d in (p.path, root):
            if os.path.isdir(d):
                for f in sorted(os.listdir(d)):
                    if f not in files:
                        files.append(f)
        rows = "\n".join(Q.profile_lines(root))
        macs = "\n".join(Q.mac_lines(root)) or "  (нет таблиц)"
        messagebox.showinfo(
            "Калибровка",
            "Активный профиль:\n  %s (%s)\n\nПапка профиля:\n  %s\n\n"
            "Корень калибровки:\n  %s\n\n"
            "Коэффициенты поглощения μ/ρ:\n  %s\n  файл: %s\n  поправка на "
            "поглощение: %s\n\nТаблицы μ/ρ (* — активная):\n%s\n\n"
            "Файлы:\n  %s\n\n"
            "Все профили (* — активный):\n%s\n\n"
            "Профиль выбирается по серийному номеру детектора проекта; "
            "другой прибор — другая папка с xpp_standards.csv и profile.ini. "
            "Наборы μ/ρ лежат в calibration\\mac\\<имя>.csv (+ .ini с названием). "
            "Переменная окружения NEWINCA_CALIB заменяет корень калибровки."
            % (p.title, p.slug, p.path, root, Q.mac_title(), Q.mac_file(),
               "включена" if Q.absorption_enabled() else "выключена",
               macs, "\n  ".join(files) or "—", rows))

    def choose_out(self):
        d = filedialog.askdirectory(title="Папка для результатов",
                                    initialdir=self.outdir or self.last_dir or None)
        if d:
            self.outdir = d
            self.log("Папка вывода: %s" % d)

    # -------------------------------------------------------------- actions
    def _populate_recent_menu(self):
        self.recent_menu.delete(0, tk.END)
        if not self.recent_projects:
            self.recent_menu.add_command(label="Недавних проектов нет", state=tk.DISABLED)
        for path in self.recent_projects:
            label = "%s — %s" % (os.path.basename(path), os.path.dirname(path))
            self.recent_menu.add_command(label=label, command=lambda p=path: self.open_project(p))

    def open_project(self, path=None):
        if path is None:
            path = filedialog.askopenfilename(title="Открыть проект INCA",
                                              filetypes=SUPPORTED,
                                              initialdir=self.last_dir or None)
        if not path:
            return
        path = os.path.abspath(path)
        try:
            self.proj = I.open_project(path)
        except Exception as e:
            messagebox.showerror("Ошибка", "Не удалось прочитать файл:\n%s" % e)
            return
        self.project_path = path
        self.last_dir = os.path.dirname(path)
        self.recent_projects = ([path] + [other for other in self.recent_projects
                                          if other != path])[:10]
        cp = ui_load()
        if not cp.has_section("ui"):
            cp.add_section("ui")
        cp.set("ui", "recent_projects", json.dumps(self.recent_projects, ensure_ascii=False))
        cp.set("ui", "last_dir", self.last_dir)
        ui_save(cp)
        self.sidecar = ptmod.load(path, APP_DIR)
        self.records = []
        self.placed, self.lines = [], []
        self.current_fov = None
        self._spec = None
        self._rows = []
        self._row_cache.clear()
        self._show_image()
        self.lst.delete(0, tk.END)
        self._fill_table([])
        self.info.configure(state=tk.NORMAL)
        self.info.delete("1.0", tk.END)
        self.info.configure(state=tk.DISABLED)
        self._redraw_spectrum()
        self._std = None
        self._std_key = None
        self._fill_tree()
        self.btn_export.configure(state=tk.NORMAL)
        self.btn_minal.configure(state=tk.NORMAL)
        self.log("Открыт: %s" % path)
        for line in self.proj.format.describe():
            self.log("  " + line)
        self._auto_profile()
        if self.sidecar:
            self.log("Загружены координаты точек: %s" % ptmod.find_sidecar(path, APP_DIR))
        self.status.set(self.proj.format.line())

    def _auto_profile(self):
        if not self.proj:
            return
        p, reason = Q.suggest_for(self.proj.format)
        if p is None:
            return
        Q.set_active_profile(p.slug)
        Q.reset_cache()
        self._refresh_profiles()
        self.log("Калибровка: %s (%s) — %s" % (p.title, p.slug, reason))

    def _fill_tree(self):
        self.tree.delete(*self.tree.get_children())
        for s in self.proj.samples:
            sn = self.tree.insert("", "end", text="Образец: %s" % s.name(), open=True)
            for f in s.fovs:
                label = "%s  [%d изобр., %d анализов]" % (
                    f.name() or f.id, len(f.images), len(f.spectra))
                node = self.tree.insert(sn, "end", text=label)
                self.tree.item(node, tags=(f.id,))
        n = self.proj.format
        self.status.set("%s · %d обр., %d уч., %d спектров"
                        % (n.family_label, n.n_samples, n.n_fovs, n.n_spectra))

    def _fov_by_id(self, fid):
        for s in self.proj.samples:
            for f in s.fovs:
                if f.id == fid:
                    return f
        return None

    def on_select(self, _evt=None):
        sel = self.tree.selection()
        if not sel:
            return
        tags = self.tree.item(sel[0], "tags")
        if not tags:
            return
        f = self._fov_by_id(tags[0])
        if not f:
            return
        self.current_fov = f
        self._refresh_analysis_list()
        self._show_image()
        self.log("Выбран участок: %s" % (f.name() or f.id))

    def _refresh_analysis_list(self):
        self.lst.delete(0, tk.END)
        for i, sp in enumerate(self.current_fov.spectra, 1):
            pos = "•" if sp.points() else " "
            self.lst.insert(tk.END, "%s %2d. %s" % (pos, i, sp.id))
        positions, source = pipeline.positions_for_fov(self.current_fov, self.sidecar)
        self.placed, self.lines = [], []
        for (label, sid, xy) in positions:
            if len(xy) > 1:
                self.lines.append((label, xy))
            elif xy:
                self.placed.append((xy[0][0], xy[0][1], label, sid))
        self._refresh_table()
        if self.current_fov.spectra:
            self.lst.selection_set(0)
            self.on_analysis_select()
        else:
            # a site without spectra must not leave the previous one on screen
            self._spec = None
            self._redraw_spectrum()
            self.info.configure(state=tk.NORMAL)
            self.info.delete("1.0", tk.END)
            self.info.configure(state=tk.DISABLED)
        if source == "project":
            self.log("Координаты площадок прочитаны из проекта (ChordList): %d точек"
                     % sum(len(xy) for _l, _s, xy in positions))
        elif source == "sidecar":
            self.log("В проекте координат нет — взяты из файла-спутника")
        else:
            self.log("Координаты площадок в проекте не сохранены")

    # ---------------------------------------------------------------- image
    def _show_image(self):
        f = self.current_fov
        self.canvas.delete("all")
        self._img_ref = None
        self._image_source = None
        self._image_zoom = 1.0
        self._image_drag = None
        if not f:
            return
        if not f.images:
            self._draw_card(f)
            return
        m = f.images[0].micromap()
        if not m.ok:
            self.canvas.create_text(20, 20, anchor="nw", fill="white",
                                    text="изображение участка не читается")
            return
        self._image_source = m.to_pil().convert("RGB")
        self._image_center = (m.width / 2, m.height / 2)
        self._field_width_um = f.images[0].field_width_um()
        self._image_status = "%s — %dx%d, %d бит" % (
            f.name() or f.id, m.width, m.height, m.bits)
        self._resize_image()

    def _resize_image(self, _event=None):
        img = self._image_source
        if img is None:
            return
        w, h = self.canvas.winfo_width(), self.canvas.winfo_height()
        fit = min(w / img.width, h / img.height)
        s = fit * self._image_zoom
        cx, cy = self._image_center
        iw, ih = img.width * s, img.height * s
        ox = (w - iw) / 2 if iw <= w else min(0, max(w - iw, w / 2 - cx * s))
        oy = (h - ih) / 2 if ih <= h else min(0, max(h - ih, h / 2 - cy * s))
        self._scale = s
        self._img_origin = (ox, oy)
        self._image_center = ((w / 2 - ox) / s, (h / 2 - oy) / s)

        # Resize only the visible part of the raster, even at maximum zoom.
        left, top = max(0, round(ox)), max(0, round(oy))
        right = min(w, max(left + 1, round(ox + iw)))
        bottom = min(h, max(top + 1, round(oy + ih)))
        box = (max(0, (left - ox) / s), max(0, (top - oy) / s),
               min(img.width, (right - ox) / s), min(img.height, (bottom - oy) / s))
        disp = img.resize((right - left, bottom - top), box=box)
        from PIL import ImageTk
        self._img_ref = ImageTk.PhotoImage(disp)
        self._image_bounds = (left, top, right, bottom)
        selected = self._selected_spectrum()
        if selected:
            self._highlight(selected[0])
        else:
            self._redraw_markers()
        field = ("поле съёмки %.4g мкм" % self._field_width_um
                 if self._field_width_um else "калибровка масштаба недоступна")
        self.status.set("%s · %s" % (self._image_status, field))

    def _zoom_image(self, factor, x=None, y=None):
        img = self._image_source
        if self._img_ref is None:
            return
        w, h = self.canvas.winfo_width(), self.canvas.winfo_height()
        fit = min(w / img.width, h / img.height)
        zoom = min(400.0, max(1.0, self._scale * factor / fit))
        s = fit * zoom
        ox, oy = self._img_origin
        left, top, right, bottom = self._image_bounds
        ax = w / 2 if x is None else min(right, max(left, x))
        ay = h / 2 if y is None else min(bottom, max(top, y))
        self._image_center = ((ax - ox) / self._scale + (w / 2 - ax) / s,
                              (ay - oy) / self._scale + (h / 2 - ay) / s)
        self._image_zoom = zoom
        self._resize_image()

    def _image_wheel(self, event):
        self.canvas.focus_set()
        if event.num == 4 or event.delta > 0:
            self._zoom_image(1.25, event.x, event.y)
        elif event.num == 5 or event.delta < 0:
            self._zoom_image(0.8, event.x, event.y)

    def _pan_image(self, dx, dy):
        if self._img_ref is None:
            return
        cx, cy = self._image_center
        self._image_center = (cx + dx * self.canvas.winfo_width() / self._scale,
                              cy + dy * self.canvas.winfo_height() / self._scale)
        self._resize_image()

    def _image_press(self, event):
        self.canvas.focus_set()
        if self._img_ref is not None:
            self._image_drag = (event.x, event.y, self._image_center)

    def _drag_image(self, event):
        if self._image_drag is None:
            return
        x, y, (cx, cy) = self._image_drag
        self._image_center = (cx - (event.x - x) / self._scale,
                              cy - (event.y - y) / self._scale)
        self._resize_image()

    def _image_release(self, _event):
        self._image_drag = None

    def _reset_image(self, _event):
        self.canvas.focus_set()
        self._image_drag = None
        self._image_zoom = 1.0
        if self._image_source is not None:
            self._image_center = (self._image_source.width / 2, self._image_source.height / 2)
            self._resize_image()

    def _redraw_markers(self):
        if self._img_ref is None:
            return
        self.canvas.delete("all")
        ox, oy = self._img_origin
        left, top, _, _ = self._image_bounds
        self.canvas.create_image(left, top, anchor="nw", image=self._img_ref)
        s = self._scale
        for (lbl, xy) in self.lines:
            xs = [x * s + ox for x, y in xy]
            ys = [y * s + oy for x, y in xy]
            x0, x1 = min(xs), max(xs)
            y0, y1 = min(ys), max(ys)
            if x1 - x0 < 11:
                c = (x0 + x1) / 2
                x0, x1 = c - 5.5, c + 5.5
            if y1 - y0 < 11:
                c = (y0 + y1) / 2
                y0, y1 = c - 5.5, c + 5.5
            self.canvas.create_rectangle(x0 - 1, y0 - 1, x1 + 1, y1 + 1,
                                         outline="#ff3030", width=2)
            self.canvas.create_text(x1 + 6, (y0 + y1) / 2, text=str(lbl), anchor="w",
                                    fill="#ff3030", font=("Arial", 11, "bold"))
        for (x, y, lbl, _sid) in self.placed:
            px, py = x * s + ox, y * s + oy
            radius = render.POINT_RADIUS
            self.canvas.create_oval(px - radius, py - radius, px + radius, py + radius,
                                    outline="#ff3030", width=2)
            self.canvas.create_text(px + radius + 4, py, text=str(lbl), anchor="w",
                                    fill="#ff3030", font=("Arial", 11, "bold"))
        self._draw_scale_bar()

    def _draw_scale_bar(self):
        left, top, right, bottom = self._image_bounds
        width, height = right - left, bottom - top
        if not self._field_width_um or width < 80 or height < 32:
            return
        visible_um = self._field_width_um * width / (self._image_source.width * self._scale)
        bar = render.scale_bar(width, visible_um, min_length_um=0)
        if bar is None:
            return
        pixels, text = bar
        x, y = left + 8, bottom - 7
        label = self.canvas.create_text(x, y - 5, text=text, anchor="sw",
                                        fill="white", font=("Arial", 11), tags="scale_bar")
        _, label_top, label_right, _ = self.canvas.bbox(label)
        plate = self.canvas.create_rectangle(left + 3, label_top - 2,
                                              max(x + pixels, label_right) + 5,
                                              y + 4, fill="black", width=0, tags="scale_bar")
        self.canvas.tag_lower(plate, label)
        self.canvas.create_line(x, y, x + pixels, y, fill="white", width=2, tags="scale_bar")
        for end in (x, x + pixels):
            self.canvas.create_line(end, y - 3, end, y + 2, fill="white", tags="scale_bar")

    def _draw_card(self, f):
        state = {"points": "есть", "empty": "нет: ChordList записан пустым",
                 "none": "нет"}.get(f.chord_state(), f.chord_state())
        lines = ["Участок: %s" % (f.name() or f.id), "",
                 "В этом проекте у участка нет изображения.",
                 "Анализов: %d" % len(f.spectra),
                 "Координаты площадок: %s" % state]
        y = 24
        for i, txt in enumerate(lines):
            self.canvas.create_text(24, y, anchor="nw",
                                    fill=("#ffffff" if i < 2 else "#c8c8c8"),
                                    text=txt, font=(UI_FONT, 12,
                                                    "bold" if i < 2 else "normal"))
            y += 22
        self.status.set("%s — изображения в проекте нет" % (f.name() or f.id))

    # -------------------------------------------------------------- spectrum
    def _selected_spectrum(self):
        if not self.current_fov:
            return None
        sel = self.lst.curselection()
        if not sel:
            return None
        i = sel[0]
        if i >= len(self.current_fov.spectra):
            return None
        return i + 1, self.current_fov.spectra[i]

    def on_analysis_select(self, _evt=None):
        picked = self._selected_spectrum()
        if not picked:
            return
        n, sp = picked
        self._draw_spectrum(sp)
        self._show_info(n, sp)
        # the same analysis is highlighted in the table and on the image
        self._select_table_row(n)
        self._highlight(n)

    def _highlight(self, n):
        if self._img_ref is None:
            return
        self._redraw_markers()
        s = self._scale
        ox, oy = self._img_origin
        for (lbl, xy) in self.lines:
            if str(lbl) != str(n):
                continue
            xs = [x * s + ox for x, y in xy]
            ys = [y * s + oy for x, y in xy]
            self.canvas.create_rectangle(min(xs) - 3, min(ys) - 3,
                                         max(xs) + 3, max(ys) + 3,
                                         outline="#ffe14d", width=2)
        for (x, y, lbl, _sid) in self.placed:
            if str(lbl) == str(n):
                px, py = x * s + ox, y * s + oy
                radius = render.POINT_RADIUS + 3
                self.canvas.create_oval(px - radius, py - radius, px + radius, py + radius,
                                        outline="#ffe14d", width=2)

    def _change_peak_threshold(self, _value):
        self.peak_threshold_text.set("%d %%" % round(self.peak_threshold.get()))
        self._redraw_spectrum()

    def _size_spectrum_list(self, box):
        font = tkfont.Font(self, font=box.cget("font"))
        values = box.cget("values") or ("Zn K · 20.0000 кэВ",)
        pixels = max(font.measure(value) for value in values)
        box.configure(width=math.ceil(pixels / max(1, font.measure("0"))))

    def _layout_spectrum_controls(self, _event=None):
        available = self.spectrum_controls.winfo_width()
        x, y, row_height = 0, 0, 0
        for group in self._spectrum_control_groups:
            width, height = group.winfo_reqwidth(), group.winfo_reqheight()
            if x and x + width > available:
                x, y, row_height = 0, y + row_height + 2, 0
            group.place(x=x, y=y, width=width, height=height)
            x += width + 8
            row_height = max(row_height, height)
        self.spectrum_controls.configure(height=y + row_height)

    def _draw_spectrum(self, sp):
        self._spec = (sp.counts(), [l for l in sp.labels() if 0 < l[2] < 21000])
        self._diagnostic_spectrum = sp
        self._background_windows = None
        self.background_line.configure(values=(), state="disabled")
        self.background_line.set("")
        self._spec_axis = sp.calibration()
        self._view = None                 # a new spectrum starts at full range
        self._yview = None
        if self.spectrum_view.current():
            self._prepare_background()
        else:
            self.background_status.set("")
        self._on_background_line_change()

    def _spectrum_counts(self):
        data = getattr(self, "_spec", None)
        if not data:
            return []
        trace = self._background_trace()
        if trace is None:
            return data[0]
        if self.spectrum_view.current() == 2:
            return [value - bg for value, bg in zip(trace["counts"], trace["background"])]
        return trace["counts"] + trace["background"]

    def _background_trace(self):
        windows = getattr(self, "_background_windows", None)
        index = self.background_line.current()
        if self.spectrum_view.current() and windows and 0 <= index < len(windows):
            return windows[index]
        return None

    def _prepare_background(self):
        self.background_status.set("")
        if not getattr(self, "_spec", None):
            return
        if self._background_windows is None:
            windows = []
            try:
                analysis.quantify_spectrum(self._diagnostic_spectrum, self._standards(),
                                            diagnostics=windows)
            except Exception as exc:
                self.background_status.set("Не удалось получить расчётный фон: %s" % exc)
                return
            self._background_windows = windows
        windows = self._background_windows
        selected = self.background_line.current()
        self.background_line.configure(
            values=["%s %s · %.4f кэВ" % (t["symbol"], t["series"], t["energy_ev"] / 1000)
                    for t in windows], state="readonly" if windows else "disabled")
        self._size_spectrum_list(self.background_line)
        self.after_idle(self._layout_spectrum_controls)
        if windows:
            self.background_line.current(selected if 0 <= selected < len(windows) else 0)
        else:
            self.background_status.set("У этого спектра нет доступных расчётных окон.")

    def _on_spectrum_view_change(self, _event=None):
        if self.spectrum_view.current():
            self._prepare_background()
        else:
            self.background_line.configure(state="disabled")
            self.background_status.set("")
        self._on_background_line_change()

    def _on_background_line_change(self, _event=None):
        self._view = None
        self._yview = None
        trace = self._background_trace()
        if trace:
            lo, hi = (self._spec_kev(ch) for ch in trace["window"])
            method = "как INCA" if Q.algorithm() == "inca" else "прежний"
            self.background_status.set(
                "%s · окно %.4f–%.4f кэВ · площадь над фоном %.2f имп. "
                "(до разделения наложений)" % (method, lo, hi, trace["net"]))
        self._redraw_spectrum()

    # ---- spectrum view: horizontal zoom and pan ----------------------------
    def _spec_kev(self, ch):
        """channel -> keV on the axis of the spectrum that is on the plot"""
        epc, zch = self._spec_axis
        return (ch - zch) * epc / 1000.0

    def _spec_channel(self, e_kev):
        """keV -> (fractional) channel on the same axis"""
        epc, zch = self._spec_axis
        return e_kev * 1000.0 / epc + zch

    def _spec_limits(self):
        data = getattr(self, "_spec", None)
        if not data or len(data[0]) < 2:
            return None
        trace = self._background_trace()
        if trace:
            return self._spec_kev(trace["channels"][0]), self._spec_kev(trace["channels"][-1])
        return self._spec_kev(0), self._spec_kev(len(data[0]) - 1)

    def _current_view(self):
        limits = self._spec_limits()
        if not limits:
            return None
        lo, hi = self._view or limits
        return max(limits[0], lo), min(limits[1], hi)

    def _set_view(self, lo, hi, redraw=True):
        limits = self._spec_limits()
        if not limits:
            return
        full = limits[1] - limits[0]
        span = max(hi - lo, full / 400.0)      # stop at 1/400 of the full range
        centre = (lo + hi) / 2.0
        lo, hi = centre - span / 2.0, centre + span / 2.0
        if lo < limits[0]:
            lo, hi = limits[0], limits[0] + span
        if hi > limits[1]:
            lo, hi = limits[1] - span, limits[1]
        if span >= full:
            self._view = None
        else:
            self._view = (lo, hi)
        if redraw:
            self._redraw_spectrum()

    # ---- spectrum view: vertical zoom and pan ------------------------------
    def _log_scale(self):
        return self.spectrum_scale.current() == 0

    def _to_disp(self, counts):
        """counts -> position on the intensity axis of the chosen scale"""
        if self._log_scale():
            return math.copysign(math.log10(abs(counts) + 1.0), counts)
        return float(counts)

    def _y_limits(self):
        """the whole intensity axis as (lo, hi) in display units"""
        data = getattr(self, "_spec", None)
        if not data or len(data[0]) < 2:
            return None
        counts = self._spectrum_counts()
        return self._to_disp(min(0, min(counts))), self._to_disp(max(max(counts), 1))

    def _current_y_view(self):
        limits = self._y_limits()
        if not limits:
            return None
        lo, hi = self._yview or limits
        return max(limits[0], lo), min(limits[1], hi)

    def _set_y_view(self, lo, hi, redraw=True):
        limits = self._y_limits()
        if not limits:
            return
        full = limits[1] - limits[0]
        span = max(hi - lo, full / 400.0)      # stop at 1/400 of the full height
        centre = (lo + hi) / 2.0
        lo, hi = centre - span / 2.0, centre + span / 2.0
        lo = max(limits[0], min(lo, limits[1] - span))
        self._yview = None if span >= full else (lo, lo + span)
        if redraw:
            self._redraw_spectrum()

    def _on_scale_change(self, _evt=None):
        """log and linear measure the axis in different units, so the old
        vertical range means nothing: start again from the whole axis"""
        self._yview = None
        self._redraw_spectrum()

    def _y_ticks(self, lo, hi, logarithmic):
        """counts to label on the visible part of the intensity axis; the grid
        follows the view, so zooming in shows a finer scale"""
        span = max(hi - lo, 1e-12)
        if not logarithmic:
            target = span / 5.0
            decade = 10.0 ** math.floor(math.log10(target))
            step = next(s * decade for s in (1, 2, 5, 10) if s * decade >= target)
            ticks, value = [], math.ceil(lo / step - 1e-9) * step
            while value <= hi + step * 1e-9 and len(ticks) < 12:
                ticks.append(value)
                value += step
            return ticks
        if lo < 0:
            negative = [-v for v in self._y_ticks(max(0.0, -hi), -lo, True)]
            positive = self._y_ticks(0.0, hi, True) if hi > 0 else []
            return sorted(set(negative + positive + ([0.0] if hi >= 0 else [])))
        # logarithmic: a grid line per decade while at least two are visible,
        # then 1, 2, 3, 5, 7 in the decades the window covers, then anything
        first = max(0, int(math.floor(lo)) - 1)
        last = int(math.floor(hi)) + 1
        decades = [10.0 ** k for k in range(first, last + 1)
                   if lo - 1e-9 <= self._to_disp(10.0 ** k) <= hi + 1e-9]
        if len(decades) >= 2:
            return decades
        ticks = [m * 10.0 ** k
                 for k in range(first, last + 1)
                 for m in (1.0, 2.0, 3.0, 5.0, 7.0)
                 if lo - 1e-9 <= self._to_disp(m * 10.0 ** k) <= hi + 1e-9]
        if len(ticks) >= 2:
            return sorted(ticks)
        return [10.0 ** (lo + span * i / 4.0) - 1.0 for i in range(5)]

    def _axis_margin(self, ticks):
        """left margin of the plot, wide enough for the widest intensity label:
        a five-digit number must not be cut by the edge of the canvas"""
        c = self.spec_canvas
        text = max((_fmt_counts(t) for t in ticks), key=len, default="")
        if not text:
            return 52
        probe = c.create_text(0, 0, text=text, font=(UI_FONT, 8))
        box = c.bbox(probe)
        c.delete(probe)
        if not box:
            return 52
        return min(max(52, box[2] - box[0] + 14), max(52, c.winfo_width() // 3))

    def _spec_reset(self):
        self._view = None
        self._yview = None
        self._redraw_spectrum()

    def _spec_zoom(self, factor, x=None):
        view = self._current_view()
        if not view:
            return
        lo, hi = view
        if x is None:
            anchor = (lo + hi) / 2.0
        else:
            c = self.spec_canvas
            L, R = self._spec_left, 14
            w = max(c.winfo_width(), 200)
            frac = min(1.0, max(0.0, (x - L) / max(1.0, (w - R - L))))
            anchor = lo + frac * (hi - lo)
        self._set_view(anchor - (anchor - lo) / factor,
                       anchor + (hi - anchor) / factor)

    def _spec_pan(self, fraction):
        view = self._current_view()
        if not view:
            return
        lo, hi = view
        shift = (hi - lo) * fraction
        self._set_view(lo + shift, hi + shift)

    def _y_zoom(self, factor, y=None):
        view = self._current_y_view()
        if not view:
            return
        lo, hi = view
        if y is None:
            anchor = (lo + hi) / 2.0
        else:
            c = self.spec_canvas
            T, B = 20, 30
            h = max(c.winfo_height(), 120)
            frac = min(1.0, max(0.0, (y - T) / max(1.0, (h - B - T))))
            anchor = hi - frac * (hi - lo)     # the axis grows downwards
        self._set_y_view(anchor - (anchor - lo) / factor,
                         anchor + (hi - anchor) / factor)

    def _y_pan(self, fraction):
        view = self._current_y_view()
        if not view:
            return
        lo, hi = view
        shift = (hi - lo) * fraction
        self._set_y_view(lo + shift, hi + shift)

    def _spec_wheel(self, event):
        self.spec_canvas.focus_set()
        delta = getattr(event, "delta", 0)
        if delta == 0:
            return
        self._spec_zoom(1.25 if delta > 0 else 0.8, event.x)

    def _spec_wheel_y(self, event):
        self.spec_canvas.focus_set()
        delta = getattr(event, "delta", 0)
        if delta == 0:
            return
        self._y_zoom(1.25 if delta > 0 else 0.8, event.y)

    def _spec_press(self, event):
        self.spec_canvas.focus_set()
        view = self._current_view()
        yview = self._current_y_view()
        if not view or not yview:
            return
        self._drag = (event.x, event.y, view, yview)

    def _spec_drag(self, event):
        """drag pans both axes: the curve stays under the cursor"""
        if not getattr(self, "_drag", None):
            return
        x_press, y_press, (lo, hi), (y_lo, y_hi) = self._drag
        c = self.spec_canvas
        L, R, T, B = self._spec_left, 14, 20, 30
        width = max(1.0, max(c.winfo_width(), 200) - R - L)
        height = max(1.0, max(c.winfo_height(), 120) - B - T)
        shift = -(event.x - x_press) / width * (hi - lo)
        self._set_view(lo + shift, hi + shift, redraw=False)
        # with the whole intensity axis on screen there is nothing to pan there,
        # and a slightly crooked drag must stay a pure horizontal scroll
        if self._yview is not None:
            y_shift = (event.y - y_press) / height * (y_hi - y_lo)
            self._set_y_view(y_lo + y_shift, y_hi + y_shift, redraw=False)
        self._redraw_spectrum()

    def _spec_release(self, _event=None):
        self._drag = None

    def _redraw_background(self, trace, width, height):
        c = self.spec_canvas
        e_lo, e_hi = self._current_view()
        y_lo, y_hi = self._current_y_view()
        ticks = self._y_ticks(y_lo, y_hi, self._log_scale())
        left, right, top, bottom = self._axis_margin(ticks), width - 14, 24, height - 30
        self._spec_left = left
        if right - left < 40 or bottom - top < 30:
            return

        def X(channel):
            return left + (self._spec_kev(channel) - e_lo) / (e_hi - e_lo) * (right - left)

        def Y(value):
            return bottom - (self._to_disp(value) - y_lo) / (y_hi - y_lo) * (bottom - top)

        win_lo, win_hi = trace["window"]
        win_left, win_right = max(left, X(win_lo)), min(right, X(win_hi))
        if win_right > win_left:
            c.create_rectangle(win_left, top, win_right, bottom, fill="#293526",
                               outline="", tags=("integration_window",))
        for tick in ticks:
            y = Y(tick)
            c.create_line(left, y, right, y, fill="#243040")
            c.create_text(left - 6, y, text=_fmt_counts(tick), anchor="e",
                          fill=AXIS, font=(UI_FONT, 8))
        for i in range(6):
            e = e_lo + (e_hi - e_lo) * i / 5
            x = left + (right - left) * i / 5
            c.create_text(x, bottom + 12, text="%.3f" % e,
                          fill=AXIS, font=(UI_FONT, 8))
        c.create_text(right, bottom + 23, text="кэВ", anchor="e", fill=AXIS)
        if y_lo <= 0 <= y_hi:
            c.create_line(left, Y(0), right, Y(0), fill=AXIS, dash=(3, 3),
                          tags=("spectrum_zero",))
        for channel in (win_lo, win_hi):
            x = X(channel)
            if left <= x <= right:
                c.create_line(x, top, x, bottom, fill="#9fc689", dash=(4, 3))

        def curve(values, colour, tag):
            points = []
            for channel, value in zip(trace["channels"], values):
                if e_lo <= self._spec_kev(channel) <= e_hi:
                    points.extend((X(channel), Y(value)))
            for run in _runs_inside(points, top, bottom):
                c.create_line(*run, fill=colour, width=1.5, tags=(tag,))

        if self.spectrum_view.current() == 1:
            curve(trace["counts"], "#7fd4ff", "spectrum_curve")
            curve(trace["background"], "#ffb65c", "calculation_background")
            used = set(trace["fit_channels"])
            for channel, value in zip(trace["channels"], trace["counts"]):
                if channel in used and e_lo <= self._spec_kev(channel) <= e_hi:
                    x, y = X(channel), Y(value)
                    if top <= y <= bottom:
                        c.create_oval(x - 1.5, y - 1.5, x + 1.5, y + 1.5,
                                      fill="#a6e088", outline="", tags=("background_fit",))
            legend = (("Спектр", "#7fd4ff"), ("Фон", "#ffb65c"),
                      ("Точки подгонки", "#a6e088"))
        else:
            curve([value - bg for value, bg in zip(trace["counts"], trace["background"])],
                  "#7fd4ff", "spectrum_curve")
            legend = (("Спектр − фон", "#7fd4ff"),)
        legend_x = left
        for text, colour in (*legend, ("Окно", "#9fc689")):
            label = c.create_text(legend_x, 8, text=text, anchor="w", fill=colour,
                                  font=(UI_FONT, 8))
            legend_x = c.bbox(label)[2] + 14
        c.create_rectangle(left, top, right, bottom, outline="#3a4a5e")

    def _redraw_spectrum(self):
        c = self.spec_canvas
        c.delete("all")
        data = getattr(self, "_spec", None)
        w = max(c.winfo_width(), 200)
        h = max(c.winfo_height(), 120)
        if not data:
            self.background_status.set("")
            c.create_text(10, 10, anchor="nw", fill="#778899",
                          text="выберите анализ в списке слева")
            return
        if self.spectrum_view.current():
            trace = self._background_trace()
            if trace:
                self._redraw_background(trace, w, h)
            else:
                c.create_text(10, 10, anchor="nw", fill=AXIS,
                              text="Расчётный фон недоступен для этого спектра")
            return
        counts = self._spectrum_counts()
        labels = data[1]
        n = len(counts)
        if n < 2:
            return
        top = max(max(counts), 1)
        logarithmic = self._log_scale()
        view = self._current_view()
        yview = self._current_y_view()
        if not view or not yview:
            return
        e_lo, e_hi = view
        span = e_hi - e_lo
        y_lo, y_hi = yview
        y_span = y_hi - y_lo
        if span <= 0 or y_span <= 0:
            return
        ticks = self._y_ticks(y_lo, y_hi, logarithmic)
        L, R, T, B = self._axis_margin(ticks), 14, 20, 30
        self._spec_left = L
        x0, x1, y0, y1 = L, w - R, T, h - B
        if x1 - x0 < 40 or y1 - y0 < 30:
            return

        def X(e_kev):
            return x0 + (x1 - x0) * (e_kev - e_lo) / span

        def Y(v):
            return y1 - (y1 - y0) * (self._to_disp(v) - y_lo) / y_span

        def E_of_ch(ch):
            return self._spec_kev(ch)

        # grid
        for tick in ticks:
            y = Y(tick)
            if not (y0 - 0.5 <= y <= y1 + 0.5):
                continue
            c.create_line(x0, y, x1, y, fill="#243040")
            c.create_text(x0 - 6, y, text=_fmt_counts(tick), anchor="e",
                          fill=AXIS, font=(UI_FONT, 8))
        step = next((s for s in (0.02, 0.05, 0.1, 0.2, 0.5, 1.0, 2.0, 5.0)
                     if span / s <= 12), 10.0)
        tick_e = math.ceil(e_lo / step) * step
        while tick_e <= e_hi + 1e-9:
            x = X(tick_e)
            if x >= x0:
                c.create_line(x, y0, x, y1, fill="#1b2430")
                text = ("%.2f" % tick_e) if step < 0.1 else \
                       ("%.1f" % tick_e) if step < 1 else "%g" % tick_e
                c.create_text(x, y1 + 10, text=text, fill=AXIS,
                              font=(UI_FONT, 8))
            tick_e += step
        c.create_rectangle(x0, y0, x1, y1, outline="#3a4a5e")
        c.create_text(x1, y1 + 22, text="кэВ", anchor="e", fill=AXIS,
                      font=(UI_FONT, 8))

        # spectrum: one value per pixel column (the maximum, so peaks survive)
        ch_lo = max(0, int(self._spec_channel(e_lo)) - 2)
        ch_hi = min(n, int(self._spec_channel(e_hi)) + 3)
        cols = max(1, int(x1 - x0))
        step_ch = max(0.05, (ch_hi - ch_lo) / cols)
        pts = []
        i = 0
        while i < cols:
            a = int(ch_lo + i * step_ch)
            b = max(a + 1, int(ch_lo + (i + 1) * step_ch))
            seg = counts[a:min(b, n)]
            if not seg:
                break
            v = max(seg)
            ch = a + seg.index(v)
            pts.extend((X(E_of_ch(ch)), Y(v)))
            i += 1
        drawn = 0
        if len(pts) > 3:
            for run in _runs_inside(pts, y0, y1):
                c.create_line(*run, fill="#7fd4ff", width=1,
                              tags=("spectrum_curve",))
                drawn += 1
        if not drawn:
            c.create_text((x0 + x1) / 2.0, (y0 + y1) / 2.0, fill=AXIS,
                          font=(UI_FONT, 9),
                          text="спектр целиком выше этого окна "
                               "интенсивности — ↑↓ или Home")

        # Keep each saved line at its own energy; only those inside the view.
        visible = []
        threshold = top * round(self.peak_threshold.get()) / 100
        for _idx, name, energy in labels:
            e = energy / 1000.0
            if not (e_lo < e < e_hi):
                continue
            ch = int(round(self._spec_channel(energy / 1000.0)))
            if ch < 1 or ch >= n:
                continue
            lo, hi = max(0, ch - 6), min(n, ch + 7)
            v = max(counts[lo:hi])
            # a peak outside the zoomed intensity window is not on the screen:
            # its label would sit on a border instead of on the peak
            if v < threshold or not (y_lo <= self._to_disp(v) <= y_hi):
                continue
            background = (counts[max(0, ch - 12)] + counts[min(n - 1, ch + 12)]) / 2
            visible.append((v - background, v, energy, name))

        for _, v, energy, name in sorted(visible, reverse=True):
            x = X(energy / 1000.0)
            label_y = max(y0 + 8, Y(v) - 8)
            label_y = min(y1 - 8, label_y)
            marker = c.create_line(x, y0, x, y1, fill="#5a4630")
            if c.find_withtag("spectrum_curve"):
                c.tag_lower(marker, "spectrum_curve")
            label = c.create_text(x, label_y, text=name, fill="#ffcf70",
                                  font=(UI_FONT, 9, "bold"))
            left, _, right, _ = c.bbox(label)
            c.move(label, max(0, x0 - left) - max(0, right - x1), 0)
            # Try the rows nearest the peak until the text clears nearby labels.
            left, upper, right, lower = c.bbox(label)
            row_height = lower - upper + 2
            rows_above = range(0, math.floor(max(0, upper - y0) / row_height) + 1)
            rows_below = range(1, math.floor(max(0, y1 - lower) / row_height) + 1)
            offsets = [-row * row_height for row in rows_above]
            offsets.extend(row * row_height for row in rows_below)
            for offset in offsets:
                nearby = c.find_overlapping(left, upper + offset, right, lower + offset)
                if all("peak_label" not in c.gettags(item) for item in nearby):
                    c.move(label, 0, offset)
                    break
            c.addtag_withtag("peak_label", label)

        # the header is cut on a narrow window, so the longest line that fits
        # is the one that is kept: first the range with the key hint, then the
        # range alone, and on a really small canvas only the energies
        head = "%d каналов · %.2f–%.2f кэВ" % (n, e_lo, e_hi)
        hints = ("колесо — масштаб X, Ctrl+колесо — масштаб Y, ←→↑↓ — сдвиг, "
                 "2× — сброс",
                 "колесо — X, Ctrl+колесо — Y, стрелки — сдвиг, 2× — сброс",
                 "колесо — X, Ctrl+колесо — Y, стрелки — сдвиг",
                 "Ctrl+колесо — масштаб Y")
        lines = [head + " · " + hint for hint in hints]
        lines.append(head)
        lines.append("%.2f–%.2f кэВ" % (e_lo, e_hi))
        for text in lines:
            item = c.create_text(x0, 6, anchor="w", fill=AXIS,
                                 font=(UI_FONT, 8), text=text)
            if c.bbox(item)[2] <= x1:
                break
            c.delete(item)

    def _show_info(self, n, sp):
        em = sp.em_conditions()
        info = sp.stream("information")
        inf = I.parse_information(info) if info else {}
        counts = sp.counts()
        lines = []
        lines.append("Участок: %s   анализ №%d   %s"
                     % (self.current_fov.name() or self.current_fov.id, n, sp.id))
        bits = []
        if em.get("kv"):
            bits.append("%.0f кВ" % em["kv"])
        if inf.get("live_s"):
            bits.append("живое время %.1f с" % inf["live_s"])
        if inf.get("real_s"):
            bits.append("реальное %.1f с" % inf["real_s"])
        if inf.get("date"):
            bits.append(inf["date"].strftime("%Y-%m-%d %H:%M"))
        lines.append("   ".join(bits))
        lines.append("Всего импульсов: %d   максимум: %d"
                     % (sum(counts), max(counts) if counts else 0))
        labels = sp.labels()
        on_spectrum = analysis.labelled_elements(sp)
        if on_spectrum:
            lines.append("На спектре: " + ", ".join(on_spectrum))
        if labels:
            lines.append("Метки INCA: " + ", ".join("%s %.3f кэВ" % (name, ev / 1000)
                                                   for _, name, ev in labels))
        row = self._row_for(n)
        if row is None:
            row = self._quantify_row(n, sp)
        if row.get("error"):
            lines.append("Расчёт недоступен: %s" % row["error"])
        elif row.get("failed"):
            lines.append("Расчёт: %s" % (row.get("reason") or "неудачная съёмка"))
        else:
            comp, ox, details = row["comp"], row["ox"], row["details"]
            # exactly the elements of the spectrum, in their own order:
            # an element is either a number here or explicitly explained
            parts, rest = [], []
            for sym in details["quantified"]:
                name = analysis.EL[sym][2]
                if not name:
                    continue          # C, F, Cl: shown below as elements
                value = ox.get(name, 0.0) * 100
                if value >= 0.005:
                    parts.append("%s %.2f" % (name, value))
                else:
                    rest.append("%s <0.01" % name)
            if parts:
                lines.append("Состав, мас.%: " + "   ".join(parts))
                total = sum(ox.values()) * 100 if ox else 0.0
                lines.append("Сумма оксидов: %.2f" % total)
            else:
                lines.append("Состав: пиков выше порога нет")
            if rest:
                lines.append("Ниже 0.01: " + ", ".join(rest))
            # oxygen is not a component of its own: it is already inside every
            # oxide, and the table does not show it either
            no_ox = [s for s in details["no_oxide"]
                     if s != "O" and comp.get(s, 0) * 100 >= 0.005]
            if no_ox:
                lines.append("Без оксида (элемент): "
                             + ", ".join("%s %.2f" % (s, comp[s] * 100)
                                         for s in no_ox))
            if details["no_standard"]:
                lines.append("Нет стандарта в этой калибровке: "
                             + ", ".join(details["no_standard"]))
            # two quant lines closer than the detector resolves them: INCA says
            # the same thing in its manual and leaves it to the operator
            unresolved = details.get("unresolved") or []
            if unresolved:
                lines.append("Не разделяется по энергии: "
                             + ", ".join("%s %s" % (sym, ser)
                                         for sym, ser in unresolved))
        lines.append("μ/ρ: %s; поправка на поглощение %s"
                     % (Q.mac_title(),
                        "включена" if Q.absorption_enabled() else "выключена"))
        self.info.configure(state=tk.NORMAL)
        self.info.delete("1.0", tk.END)
        self.info.insert("1.0", "\n".join(lines))
        self.info.configure(state=tk.DISABLED)

    def _standards(self):
        prof = Q.active_profile()
        e0 = None
        if self.proj:
            for _f, sp in self.proj.all_spectra():
                e0 = sp.em_conditions().get("kV")
                if e0:
                    break
        key = (prof.slug, e0)
        if self._std_key != key:
            self._std = analysis.load_standards(cal_dir=prof.path, e0=e0)
            self._std_key = key
        return self._std

    # --------------------------------------------------------------- export
    def _refresh_export_menu(self):
        self.export_menu.entryconfigure(0, state=(tk.NORMAL if self._img_ref is not None
                                                 else tk.DISABLED))

    def _current_image_export(self, include_markers=True):
        """Render the visible crop with high-resolution, antialiased overlays."""
        from PIL import Image, ImageDraw
        from tkinter import font as tkfont

        left, top, right, bottom = self._image_bounds
        width, height = right - left, bottom - top
        output_scale = 1200 / max(width, height)
        output_size = (max(1, round(width * output_scale)), max(1, round(height * output_scale)))
        # Render overlays at twice the output resolution for smooth thin strokes.
        factor = output_scale * 2
        ox, oy = self._img_origin
        source = self._image_source
        box = (max(0, (left - ox) / self._scale),
               max(0, (top - oy) / self._scale),
               min(source.width, (right - ox) / self._scale),
               min(source.height, (bottom - oy) / self._scale))
        image = source.resize((output_size[0] * 2, output_size[1] * 2),
                              Image.Resampling.LANCZOS, box=box).convert("RGB")
        draw = ImageDraw.Draw(image)
        for item in self.canvas.find_all():
            if not include_markers and "scale_bar" not in self.canvas.gettags(item):
                continue
            kind = self.canvas.type(item)
            if kind not in ("text", "oval", "rectangle", "line"):
                continue
            coords = self.canvas.coords(item)
            xy = [((coords[i] - left) * factor, (coords[i + 1] - top) * factor)
                  for i in range(0, len(coords), 2)]
            fill = self.canvas.itemcget(item, "fill") or None
            if fill:
                fill = tuple(value // 257 for value in self.canvas.winfo_rgb(fill))
            if kind == "text":
                font = tkfont.Font(self.canvas, font=self.canvas.itemcget(item, "font"))
                size = font.actual("size")
                pixels = abs(size) if size < 0 else size * float(self.tk.call("tk", "scaling"))
                pil_font = render._font(max(1, round(pixels * factor)), bold=font.actual("weight") == "bold")
                anchor = self.canvas.itemcget(item, "anchor")
                horizontal = "l" if "w" in anchor else "r" if "e" in anchor else "m"
                vertical = "t" if "n" in anchor else "b" if "s" in anchor else "m"
                draw.text(xy[0], self.canvas.itemcget(item, "text"), font=pil_font,
                          fill=fill, anchor=horizontal + vertical)
            elif kind in ("oval", "rectangle"):
                outline = self.canvas.itemcget(item, "outline") or None
                width = round(float(self.canvas.itemcget(item, "width")) * factor)
                if outline and width:
                    outline = tuple(value // 257 for value in self.canvas.winfo_rgb(outline))
                else:
                    outline = None
                shape = draw.ellipse if kind == "oval" else draw.rectangle
                shape(xy, fill=fill, outline=outline, width=max(1, width))
            elif kind == "line":
                width = max(1, round(float(self.canvas.itemcget(item, "width")) * factor))
                draw.line(xy, fill=fill, width=width)
        return image.resize(output_size, Image.Resampling.LANCZOS)

    def export_current_image(self):
        if self._img_ref is None or self.current_fov is None:
            return
        try:
            image = self._current_image_export()
            clean_image = self._current_image_export(include_markers=False)
            os.makedirs(self.outdir, exist_ok=True)
            name = pipeline.render_safe(self.current_fov.name() or self.current_fov.id)
            name += "_view_" + datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            path = os.path.join(self.outdir, name + ".png")
            clean_path = os.path.join(self.outdir, name + "_no_points.png")
            image.save(path, format="PNG", dpi=(96, 96), optimize=True)
            clean_image.save(clean_path, format="PNG", dpi=(96, 96), optimize=True)
            self.log("Текущий вид изображения сохранён: %s" % path)
            self.log("Изображение без точек анализа сохранено: %s" % clean_path)
            self.status.set("Сохранены два изображения в %s" % self.outdir)
        except Exception as e:
            messagebox.showerror("Ошибка экспорта", "Не удалось сохранить изображение:\n%s" % e)

    def export_all(self):
        if not self.project_path:
            return
        self.btn_export.configure(state=tk.DISABLED)
        self.log("Запуск обработки…")

        def work():
            try:
                res = pipeline.export_project(self.project_path, self.outdir,
                                              app_dir=APP_DIR, log=self.log)
                self.res = res
                self.log("Импорт завершён.")
            except Exception:
                self.log("ОШИБКА:\n" + traceback.format_exc())
            finally:
                self._export_finished = True

        threading.Thread(target=work, daemon=True).start()

    def export_minal(self):
        """Hand the analyses over to MINAL: a .TAB file plus the same table on
        the clipboard.  Images are not drawn here -- that is the full export --
        but MINAL takes its picture from the folder by hand anyway."""
        if not self.project_path:
            return
        self.btn_minal.configure(state=tk.DISABLED)
        self.log("Таблица для MINAL: расчёт…")

        def work():
            try:
                info = pipeline.export_minal(self.project_path, self.outdir,
                                             log=self.log)
                if not info["rows"]:
                    self.log("В таблице нет ни одного анализа — в буфер обмена "
                             "ничего не копирую.")
                    return
                with open(info["path"], "rb") as fh:
                    data = fh.read()
                self._clipq.put((data.decode("cp1251", "replace"), info["path"]))
                self.log("Готово: %d анализов; картинки лежат рядом с таблицей — "
                         "MINAL подхватит их сам." % info["rows"])
            except Exception:
                self.log("ОШИБКА:\n" + traceback.format_exc())
            finally:
                self._minal_finished = True

        threading.Thread(target=work, daemon=True).start()


def run():
    app = App()
    app.mainloop()


if __name__ == "__main__":
    run()
