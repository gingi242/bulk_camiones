"""Panel de control y visualización en vivo de los perfiles LMS511."""

import argparse
import asyncio
from collections import deque
from collections.abc import AsyncGenerator
from contextlib import aclosing, suppress
from dataclasses import dataclass, replace
from datetime import datetime
from functools import lru_cache
from ipaddress import IPv4Address
import math
import os
from pathlib import Path
from queue import Empty, Full, Queue, SimpleQueue
import subprocess
import sys
from threading import Event, Lock, Thread
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import traceback

from escanear_camiones import (
    DEFAULT_IPS,
    DEFAULT_OUTPUT,
    DEFAULT_PORT,
    DEFAULT_TIMEOUT,
    CaptureControls,
    CaptureError,
    CaptureResult,
    Scan,
    run_session,
    sensor_scans,
    simulate_scans,
)
from sensores_sick import DiscoveredSensor, discover_sensors


BG = "#101821"
PANEL = "#182430"
PLOT = "#111c27"
FIELD = "#223243"
BORDER = "#2c3f51"
TEXT = "#eaf1f8"
MUTED = "#9eafc2"
GREEN = "#68e2b0"
AMBER = "#ffc575"
RED = "#ff909a"
ACCENTS = {"vertical": "#b6abff", "horizontal": "#5ed3ec"}
SIMULATION = "Simulación"
LIVE = "Sensores LMS511"
FIRST_ECHO = "Primer disponible"
RANGES = ("4", "8", "12", "20", "40", "80", "130")
DEVICE_STATES = {0: ("Ocupado", "warning"), 1: ("Listo", "info"),
                 2: ("Error", "error"), 3: ("En espera", "warning")}
SCAN_HEALTH = {
    0: ("OK", "info"),
    1: ("Error del dispositivo", "error"),
    2: ("Aviso de suciedad", "warning"),
    3: ("Aviso de suciedad y error del dispositivo", "error"),
    4: ("Error por suciedad", "error"),
    5: ("Error por suciedad y error del dispositivo", "error"),
}


@dataclass(frozen=True)
class Snapshot:
    record: dict
    received: int
    saved: int
    rate_hz: float | None
    arrival: float


class CaptureInbox:
    """Entrega los perfiles del monitor a una captura sin bloquear los sensores."""

    def __init__(self, sensors: dict[str, str], timeout: float) -> None:
        self.buffers: dict[str, Queue[Scan | CaptureError]] = {
            sensor: Queue(maxsize=256) for sensor in sensors
        }
        self.overflow = {sensor: Event() for sensor in sensors}
        self.timeout = timeout

    def offer(self, sensor: str, data: Scan | CaptureError) -> None:
        try:
            self.buffers[sensor].put_nowait(data)
        except Full:
            self.overflow[sensor].set()

    async def scans(self, sensor: str, ip: str) -> AsyncGenerator[Scan, None]:
        buffer = self.buffers[sensor]
        while True:
            if self.overflow[sensor].is_set():
                raise CaptureError(f"Se saturó la cola de grabación del sensor {sensor}.", sensor)
            try:
                async with asyncio.timeout(self.timeout):
                    while True:
                        try:
                            data = buffer.get_nowait()
                            break
                        except Empty:
                            await asyncio.sleep(0.01)
            except TimeoutError as exc:
                raise CaptureError(f"El sensor {sensor} ({ip}) dejó de entregar perfiles.", sensor) from exc
            if isinstance(data, CaptureError):
                raise data
            yield data


class LiveScans:
    """Comparte la vista previa y, cuando se solicita, alimenta una grabación."""

    def __init__(self) -> None:
        self.lock = Lock()
        self.latest: dict[str, Snapshot] = {}
        self.recent = {sensor: deque(maxlen=512) for sensor in DEFAULT_IPS}
        self.failed: set[str] = set()
        self.recording: CaptureInbox | None = None
        self.recorded_sensors: set[str] = set()

    def publish(self, sensor: str, scan: Scan) -> None:
        now = time.monotonic()
        with self.lock:
            previous = self.latest.get(sensor)
            arrivals = self.recent[sensor]
            self.failed.discard(sensor)
            arrivals.append(now)
            while now - arrivals[0] > 2:
                arrivals.popleft()
            window = now - arrivals[0]
            rate = (len(arrivals) - 1) / window if window >= 0.25 else None
            self.latest[sensor] = Snapshot(
                scan[2], 1 + (previous.received if previous else 0),
                previous.saved if previous else 0, rate, now,
            )
            if self.recording is not None:
                self.recording.offer(sensor, scan)

    def mark_failure(self, sensor: str, error: CaptureError) -> None:
        with self.lock:
            self.failed.add(sensor)
            self.recent[sensor].clear()
            if self.recording is not None:
                self.recording.offer(sensor, error)

    def begin_capture(self, sensors: dict[str, str], timeout: float) -> CaptureInbox:
        with self.lock:
            self.recorded_sensors.clear()
            self.latest = {sensor: replace(snapshot, saved=0) for sensor, snapshot in self.latest.items()}
            self.recording = CaptureInbox(sensors, timeout)
            return self.recording

    def record(self, record: dict, saved: bool) -> None:
        sensor = record["sensor"]
        with self.lock:
            self.recorded_sensors.add(sensor)
            if saved:
                snapshot = self.latest[sensor]
                self.latest[sensor] = replace(snapshot, saved=snapshot.saved + 1)

    def end_capture(self) -> None:
        with self.lock:
            self.recording = None

    def snapshot(self) -> tuple[dict[str, Snapshot], set[str], set[str]]:
        with self.lock:
            return self.latest.copy(), self.failed.copy(), self.recorded_sensors.copy()


@dataclass(frozen=True)
class SensorNotice:
    monitor: LiveScans
    message: str
    level: str


@dataclass(frozen=True)
class DiscoveryResult:
    devices: list[DiscoveredSensor]
    port: int
    error: str | None = None
    notices: tuple[str, ...] = ()


def monitor_sensors(
    sensors: dict[str, str], port: int, timeout: float, demo: bool, stop: Event,
    live: LiveScans, events: SimpleQueue,
) -> None:
    async def watch(sensor: str, ip: str) -> None:
        last_error = None
        last_state = None

        def report_state(code: int) -> None:
            nonlocal last_state
            if code == last_state:
                return
            last_state = code
            label, level = DEVICE_STATES.get(code, (f"Código desconocido {code:02X}", "warning"))
            events.put(SensorNotice(live, f"{sensor.capitalize()} · Estado SICK · {label}", level))

        while not stop.is_set():
            health = None
            source = simulate_scans(sensor) if demo else sensor_scans(sensor, ip, port, timeout, report_state)
            try:
                async with aclosing(source):
                    async for scan in source:
                        if stop.is_set():
                            return
                        status = scan[2].get("device_status")
                        if last_error is not None:
                            last_error = None
                            events.put(SensorNotice(live, f"Perfil {sensor} recuperado.", "info"))
                        if status is not None and status != health:
                            health = status
                            code, reserved = status
                            unknown = (f"Código {code:02X} {reserved:02X}", "warning")
                            label, level = SCAN_HEALTH.get(code, unknown) if reserved == 0 else unknown
                            events.put(SensorNotice(live, f"{sensor.capitalize()} · Salud SICK · {label}", level))
                        live.publish(sensor, scan)
            except CaptureError as exc:
                if stop.is_set():
                    return
                live.mark_failure(sensor, exc)
                if str(exc) != last_error:
                    last_error = str(exc)
                    events.put(SensorNotice(live, last_error, "error"))
            await asyncio.sleep(1)

    async def monitor() -> None:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(watch(sensor, ip)) for sensor, ip in sensors.items()]
            while not stop.is_set():
                await asyncio.sleep(0.05)
            for task in tasks:
                task.cancel()

    asyncio.run(monitor())


@lru_cache(maxsize=32)
def directions(start: float, step: float, count: int) -> tuple[tuple[float, float], ...]:
    angles = (math.radians(start + step * index) for index in range(count))
    return tuple((math.cos(angle), math.sin(angle)) for angle in angles)


class ProfilePlot(tk.Canvas):
    def __init__(self, parent, orientation: str) -> None:
        super().__init__(parent, bg=PLOT, highlightthickness=0, width=400, height=220)
        self.color = ACCENTS[orientation]
        self.down = 1 if orientation == "vertical" else -1
        self.record: dict | None = None
        self.extent = 12
        self.echo = FIRST_ECHO
        self.grid_size = None
        self.readout = tk.StringVar(master=self)
        self.bind("<Configure>", self.draw)

    def set_scan(self, record: dict | None, extent: int, echo: str) -> None:
        if record is self.record and extent == self.extent and echo == self.echo:
            return
        self.record, self.extent, self.echo = record, extent, echo
        self.draw()

    def draw(self, _event=None) -> None:
        width, height = self.winfo_width(), self.winfo_height()
        if width < 80 or height < 70:
            return

        left, top, right, bottom = 47, 15, width - 14, height - 31
        pixels = min((right - left) / (2 * self.extent), (bottom - top) / (1.16 * self.extent))
        origin_x = (left + right) / 2
        margin = 0.16 * self.extent * pixels
        origin_y = top + margin if self.down == 1 else bottom - margin

        bounds = width, height, self.extent
        if bounds != self.grid_size:
            self.delete("grid")
            self.grid_size = bounds
            spacing = self.extent / 4
            for index in range(-4, 5):
                value = index * spacing
                x = origin_x + value * pixels
                y = origin_y + self.down * value * pixels
                ink = BORDER if value else MUTED
                if left <= x <= right:
                    self.create_line(x, top, x, bottom, fill=ink, tags="grid")
                    self.create_text(x, bottom + 12, text=f"{value:g}", fill=MUTED, tags="grid")
                if top <= y <= bottom:
                    self.create_line(left, y, right, y, fill=ink, tags="grid")
                    self.create_text(left - 7, y, text=f"{value:g}", fill=MUTED, anchor="e", tags="grid")
            self.create_text(left - 7, top, text="Y (m)", fill=MUTED, anchor="se", tags="grid")
            self.create_text(right, height - 4, text="X (m)", fill=MUTED, anchor="se", tags="grid")

        self.delete("profile")
        marker = 4
        self.create_oval(
            origin_x - marker, origin_y - marker, origin_x + marker, origin_y + marker,
            fill=PLOT, outline=self.color, width=2, tags="profile",
        )
        if self.record is None:
            self.readout.set("Sin lecturas")
            self._message("Esperando escaneos")
            return

        channels = self.record["distance_channels"]
        echo = min(channels) if self.echo == FIRST_ECHO else self.echo
        channel = channels.get(echo)
        if channel is None:
            self.readout.set(f"{echo} no disponible")
            self._message(f"El sensor no está enviando {echo}")
            return

        samples = channel["distances_mm"]
        rays = directions(channel["start_angle_deg"], channel["angle_step_deg"], len(samples))
        painted = set()
        valid = 0
        for distance, (dx, dy) in zip(samples, rays):
            if distance is None or distance <= 0:
                continue
            valid += 1
            if distance > self.extent * 1_000:
                continue
            radius = distance * pixels / 1_000
            x = origin_x + dx * radius
            y = origin_y + self.down * dy * radius
            if not (left <= x <= right and top <= y <= bottom):
                continue
            pixel = int(x / 2), int(y / 2)
            if pixel not in painted:
                painted.add(pixel)
                self.create_oval(x - 1.5, y - 1.5, x + 1.5, y + 1.5, fill=self.color, outline="", tags="profile")

        self.readout.set(f"{echo}  ·  {valid}/{len(samples)} retornos válidos")
        if not painted:
            self._message("Sin puntos en la vista" if valid else "Sin retornos válidos")

    def _message(self, text: str) -> None:
        self.create_text(
            self.winfo_width() / 2, self.winfo_height() / 2, text=text,
            fill=MUTED, font=("Segoe UI", 11), tags="profile",
        )


class SensorPanel(ttk.Frame):
    def __init__(self, parent, orientation: str) -> None:
        super().__init__(parent, style="Panel.TFrame", padding=13)
        header = ttk.Frame(self, style="Panel.TFrame")
        header.pack(fill="x", pady=(0, 9))
        ttk.Label(
            header, text=f"Perfil {orientation}", style="PanelTitle.TLabel",
            foreground=ACCENTS[orientation],
        ).pack(side="left")
        self.status = ttk.Label(header, text="En espera", style="PanelMuted.TLabel")
        self.status.pack(side="right")

        self.plot = ProfilePlot(self, orientation)
        self.endpoint = ttk.Label(self, text=DEFAULT_IPS[orientation], style="PanelMuted.TLabel")
        self.endpoint.pack(fill="x", pady=(0, 7))
        self.plot.pack(fill="both", expand=True)
        ttk.Label(self, textvariable=self.plot.readout, style="PanelMuted.TLabel").pack(fill="x", pady=(4, 8))

        metrics = ttk.Frame(self, style="Panel.TFrame")
        metrics.pack(fill="x")
        self.values = []
        for column, name in enumerate(("Frecuencia", "Recibidos", "Guardados", "Último escaneo")):
            metrics.columnconfigure(column, weight=1, uniform="metrics")
            ttk.Label(metrics, text=name, style="PanelMuted.TLabel").grid(row=0, column=column, sticky="w")
            value = ttk.Label(metrics, text="—", style="Metric.TLabel")
            value.grid(row=1, column=column, sticky="w")
            self.values.append(value)

    def update_status(
        self, snapshot: Snapshot | None, *, active: bool, stopping: bool, failed: bool,
        now: float, extent: int, echo: str,
    ) -> None:
        age = now - snapshot.arrival if snapshot else 0
        fresh = active and not stopping and snapshot is not None and age < 1.5
        if failed:
            status, ink = "Error de sensor", RED
        elif stopping:
            status, ink = "Cerrando", AMBER
        elif fresh:
            status, ink = "En vivo", GREEN
        elif active:
            status, ink = ("Sin datos" if snapshot else "Esperando datos"), AMBER
        else:
            status, ink = ("Último escaneo" if snapshot else "En espera"), MUTED
        self.status.configure(text=status, foreground=ink)
        rate = f"{snapshot.rate_hz:.1f} Hz" if fresh and snapshot.rate_hz is not None else "—"
        metrics = (rate, str(snapshot.received), str(snapshot.saved), f"{age:.1f} s") if snapshot else ("—", "0", "0", "—")
        for label, value in zip(self.values, metrics):
            label.configure(text=value)
        self.plot.set_scan(snapshot.record if snapshot else None, extent, echo)


class OrchestratorGUI:
    def __init__(self, root: tk.Tk, *, postgres: bool = False) -> None:
        self.root = root
        self.postgres = postgres
        root.title("Orquestador de escaneo de camiones")
        root.geometry(f"{min(1210, root.winfo_screenwidth() - 40)}x{min(776, root.winfo_screenheight() - 80)}")
        root.minsize(900, 640)
        root.configure(bg=BG)

        self.events: SimpleQueue[Path | CaptureResult | SensorNotice | DiscoveryResult] = SimpleQueue()
        self.controls: CaptureControls | None = None
        self.path: Path | None = None
        self.live = LiveScans()
        self.seen: set[str] = set()
        self.closing = False
        self.started: float | None = None
        self.finished: float | None = None
        self.preview_settings: tuple[dict[str, str], int, float, bool] | None = None
        self.preview_thread: Thread | None = None
        self.preview_stop = Event()
        self.preview_requested_at: float | None = 0.0
        self.discovering = False

        self.mode = tk.StringVar(root, LIVE)
        self.ips = {sensor: tk.StringVar(root, ip) for sensor, ip in DEFAULT_IPS.items()}
        self.port = tk.StringVar(root, str(DEFAULT_PORT))
        self.timeout = tk.StringVar(root, str(DEFAULT_TIMEOUT))
        self.output = tk.StringVar(root, str(Path(__file__).resolve().parent / DEFAULT_OUTPUT))
        self.extent = tk.StringVar(root, "12")
        self.echo = tk.StringVar(root, FIRST_ECHO)

        self._configure_style()
        self._build_layout()
        for variable in (self.mode, self.port, self.timeout, *self.ips.values()):
            variable.trace_add("write", self._request_preview)
        self._sync_controls()
        root.protocol("WM_DELETE_WINDOW", self._close)
        root.after(80, self._refresh)
        root.after_idle(self._discover)

    def _configure_style(self) -> None:
        style = ttk.Style(self.root)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure(".", foreground=TEXT, background=BG, font=("Segoe UI", 10))
        style.configure("Title.TLabel", font=("Segoe UI", 25, "bold"))
        style.configure("Section.TLabel", font=("Segoe UI", 11, "bold"))
        style.configure("Muted.TLabel", foreground=MUTED)
        style.configure("Panel.TFrame", background=PANEL)
        style.configure("Panel.TLabel", background=PANEL)
        style.configure("PanelMuted.TLabel", background=PANEL, foreground=MUTED, font=("Segoe UI", 9))
        style.configure("PanelTitle.TLabel", background=PANEL, font=("Segoe UI", 14, "bold"))
        style.configure("Metric.TLabel", background=PANEL, font=("Segoe UI", 12, "bold"))
        style.configure(
            "TButton", padding=(12, 7), background=FIELD, bordercolor=BORDER, lightcolor=FIELD, darkcolor=FIELD,
        )
        style.map("TButton", background=[("disabled", PANEL), ("active", BORDER)], foreground=[("disabled", MUTED)])
        style.configure(
            "Start.TButton", background=GREEN, foreground="#10291e", bordercolor=GREEN, font=("Segoe UI", 10, "bold"),
        )
        style.map("Start.TButton", background=[("disabled", PANEL), ("active", "#93edc8"), ("!disabled", GREEN)])
        style.configure("Stop.TButton", foreground=RED)
        for widget in ("TEntry", "TCombobox"):
            style.configure(widget, fieldbackground=FIELD, foreground=TEXT, bordercolor=BORDER, padding=5)
            style.map(widget, fieldbackground=[("disabled", PANEL), ("readonly", FIELD)])
        self.root.option_add("*TCombobox*Listbox.background", FIELD)
        self.root.option_add("*TCombobox*Listbox.foreground", TEXT)

    def _build_layout(self) -> None:
        outer = ttk.Frame(self.root, padding=(22, 15, 22, 15))
        outer.pack(fill="both", expand=True)
        header = ttk.Frame(outer)
        header.pack(fill="x", pady=(0, 13))
        title = ttk.Frame(header)
        title.pack(side="left")
        ttk.Label(title, text="Escaneo de camiones", style="Title.TLabel").pack(anchor="w")
        ttk.Label(title, text="Pórtico de medición  ·  SICK LMS511", style="Muted.TLabel").pack(anchor="w")

        toolbar = ttk.Frame(header)
        toolbar.pack(side="right")
        buttons = ttk.Frame(toolbar)
        buttons.pack(anchor="e")
        self.start_button = ttk.Button(buttons, text="Iniciar captura", style="Start.TButton", command=self._start)
        self.pause_button = ttk.Button(buttons, text="Pausar guardado", width=17, command=self._pause)
        self.stop_button = ttk.Button(buttons, text="Detener", style="Stop.TButton", command=self._stop)
        for button in (self.start_button, self.pause_button, self.stop_button):
            button.pack(side="left", padx=(6, 0))
        self.status = ttk.Label(toolbar, text="En espera", style="Muted.TLabel")
        self.status.pack(anchor="e", pady=(6, 0))

        settings = ttk.Frame(outer, style="Panel.TFrame", padding=(13, 8))
        settings.pack(fill="x", pady=(0, 10))
        inputs = ttk.Frame(settings, style="Panel.TFrame")
        inputs.pack(fill="x")
        ttk.Label(inputs, text="Origen", style="PanelMuted.TLabel").grid(row=0, column=0, sticky="w")
        self.source_input = ttk.Combobox(inputs, textvariable=self.mode, values=(LIVE, SIMULATION), width=17)
        self.source_input.grid(row=1, column=0, sticky="ew", padx=(0, 10))
        self.network_inputs = []
        self.sensor_inputs = {}
        fields = (
            ("IP vertical", self.ips["vertical"], 15),
            ("IP horizontal", self.ips["horizontal"], 15),
            ("Puerto TCP", self.port, 7),
            ("Espera (s)", self.timeout, 7),
        )
        for column, (name, variable, width) in enumerate(fields, 1):
            inputs.columnconfigure(column, weight=1 if column < 3 else 0)
            ttk.Label(inputs, text=name, style="PanelMuted.TLabel").grid(row=0, column=column, sticky="w")
            if column < 3:
                entry = ttk.Combobox(inputs, textvariable=variable, width=width)
                self.sensor_inputs[("vertical", "horizontal")[column - 1]] = entry
            else:
                entry = ttk.Entry(inputs, textvariable=variable, width=width)
            entry.grid(row=1, column=column, sticky="ew", padx=(0, 10) if column < len(fields) else 0)
            self.network_inputs.append(entry)
        self.discover_button = ttk.Button(inputs, text="Buscar sensores", command=self._discover)
        self.discover_button.grid(row=1, column=5, padx=(8, 0), sticky="ew")

        destination = ttk.Frame(settings, style="Panel.TFrame")
        destination.pack(fill="x", pady=(8, 0))
        ttk.Label(destination, text="Carpeta de capturas", style="Panel.TLabel").pack(side="left", padx=(0, 8))
        self.output_entry = ttk.Entry(destination, textvariable=self.output)
        self.output_entry.pack(side="left", fill="x", expand=True, padx=(0, 7))
        self.browse_button = ttk.Button(destination, text="Elegir…", command=self._choose_output)
        self.browse_button.pack(side="left", padx=(0, 6))
        ttk.Button(destination, text="Abrir carpeta", command=self._open_output).pack(side="left")

        self.panes = tk.PanedWindow(
            outer, orient="vertical", bg=BORDER, borderwidth=0, sashwidth=8,
            sashcursor="sb_v_double_arrow", opaqueresize=True,
        )
        self.panes.pack(fill="both", expand=True)
        live_area = ttk.Frame(self.panes)
        activity_area = ttk.Frame(self.panes)
        self.panes.add(live_area, minsize=215, stretch="always")
        self.panes.add(activity_area, minsize=95, stretch="never")

        plots_header = ttk.Frame(live_area)
        plots_header.pack(fill="x", pady=(0, 6))
        ttk.Label(plots_header, text="Perfiles en vivo", style="Section.TLabel").pack(side="left")
        scope = ttk.Frame(plots_header)
        scope.pack(side="right")
        ttk.Label(scope, text="Eco", style="Muted.TLabel").pack(side="left", padx=(0, 6))
        ttk.Combobox(
            scope, textvariable=self.echo, values=(FIRST_ECHO, "DIST1", "DIST2", "DIST3", "DIST4", "DIST5"),
            state="readonly", width=16,
        ).pack(side="left", padx=(0, 12))
        ttk.Label(scope, text="Alcance (m)", style="Muted.TLabel").pack(side="left", padx=(0, 6))
        ttk.Combobox(scope, textvariable=self.extent, values=RANGES, state="readonly", width=5).pack(side="left")

        plots = ttk.Frame(live_area)
        plots.pack(fill="both", expand=True)
        plots.rowconfigure(0, weight=1)
        self.panels = {}
        for column, sensor in enumerate(DEFAULT_IPS):
            plots.columnconfigure(column, weight=1, uniform="plots")
            panel = SensorPanel(plots, sensor)
            panel.grid(row=0, column=column, sticky="nsew", padx=(0, 6) if column == 0 else (6, 0))
            self.panels[sensor] = panel

        log_header = ttk.Frame(activity_area)
        log_header.pack(fill="x", pady=(9, 4))
        ttk.Label(log_header, text="Registro de actividad", style="Section.TLabel").pack(side="left")
        self.clock = ttk.Label(log_header, text="", style="Muted.TLabel")
        self.clock.pack(side="right")
        log_box = ttk.Frame(activity_area)
        log_box.pack(fill="both", expand=True)
        self.log = tk.Text(
            log_box, height=4, state="disabled", wrap="word", bg=PLOT, fg=TEXT,
            font=("Consolas", 10), padx=10, pady=5, highlightthickness=1, highlightbackground=BORDER,
        )
        scroll = ttk.Scrollbar(log_box, command=self.log.yview)
        self.log.configure(yscrollcommand=scroll.set)
        self.log.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.log.tag_configure("time", foreground=MUTED)
        self.log.tag_configure("warning", foreground=AMBER)
        self.log.tag_configure("error", foreground=RED)

    def _log(self, text: str, level: str = "info") -> None:
        self.log.configure(state="normal")
        self.log.insert("end", f"{datetime.now():%H:%M:%S}  ", "time")
        self.log.insert("end", text + "\n", level)
        if int(self.log.index("end-1c").split(".")[0]) > 300:
            self.log.delete("1.0", "2.0")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _status(self, text: str, color: str = MUTED) -> None:
        self.status.configure(text=text, foreground=color)

    def _port(self) -> int:
        port = int(self.port.get())
        if not 1 <= port <= 65535:
            raise ValueError("El puerto TCP debe estar entre 1 y 65535.")
        return port

    def _assigned_ips(self) -> dict[str, str]:
        sensors = {}
        for sensor, variable in self.ips.items():
            with suppress(ValueError):
                address = str(IPv4Address(variable.get().strip()))
                if address not in sensors.values():
                    sensors[sensor] = address
        return sensors

    def _discover(self) -> None:
        if self.discovering or self.closing or self.controls is not None or self.mode.get() == SIMULATION:
            return
        try:
            port = self._port()
        except ValueError:
            self._log("Indica un puerto TCP válido antes de buscar sensores.", "error")
            return

        known = tuple(self._assigned_ips().values())
        self.discovering = True
        self._sync_controls()
        self._log(f"Buscando sensores SICK en la red local. Puerto TCP solicitado {port}.")

        def search() -> None:
            notices: list[str] = []
            try:
                devices = discover_sensors(port, known, notice=notices.append)
            except (OSError, RuntimeError) as exc:
                self.events.put(DiscoveryResult([], port, str(exc), tuple(notices)))
            else:
                self.events.put(DiscoveryResult(devices, port, notices=tuple(notices)))

        Thread(target=search, name="descubrimiento-sick", daemon=True).start()

    def _show_discovery(self, result: DiscoveryResult) -> None:
        self.discovering = False
        for widget in self.sensor_inputs.values():
            widget.configure(values=tuple(device.ip for device in result.devices))
        self._sync_controls()
        for notice in result.notices:
            self._log(notice)
        if result.error:
            self._log(f"Error de descubrimiento. {result.error}", "error")
        elif not result.devices:
            self._log("No se encontraron sensores por Ethernet. Puedes usar las IP que muestra SOPAS.", "warning")
        else:
            for device in result.devices:
                level = "info" if device.port == result.port else "warning"
                self._log(device.describe(), level)
            self._log("Selecciona las IP en las listas vertical y horizontal.")

    def _request_preview(self, *_args) -> None:
        self.preview_requested_at = time.monotonic() + 0.35
        self._sync_controls()

    def _sync_preview(self) -> None:
        if (
            self.controls is not None or self.closing or self.preview_requested_at is None
            or time.monotonic() < self.preview_requested_at
        ):
            return
        demo = self.mode.get() == SIMULATION
        try:
            sensors = DEFAULT_IPS.copy() if demo else self._assigned_ips()
            port = DEFAULT_PORT if demo else self._port()
            timeout = DEFAULT_TIMEOUT if demo else float(self.timeout.get())
            if not math.isfinite(timeout) or timeout <= 0:
                raise ValueError
        except ValueError:
            sensors, port, timeout = {}, DEFAULT_PORT, DEFAULT_TIMEOUT
        settings = sensors, port, timeout, demo
        if settings == self.preview_settings and not self.preview_stop.is_set():
            self.preview_requested_at = None
            self._sync_controls()
            return
        if self.preview_thread is not None and self.preview_thread.is_alive():
            self.preview_stop.set()
            return

        self.preview_settings = settings
        self.preview_requested_at = None
        self.preview_stop = Event()
        self.live = LiveScans()
        for sensor, panel in self.panels.items():
            ip = sensors.get(sensor)
            endpoint = "Datos simulados" if demo else (f"{ip} · TCP {port}" if ip else "Sin asignar")
            panel.endpoint.configure(text=endpoint)
        if sensors:
            self.preview_thread = Thread(
                target=monitor_sensors, name="perfiles-lms511",
                args=(sensors, port, timeout, demo, self.preview_stop, self.live, self.events),
            )
            self.preview_thread.start()
        self._sync_controls()

    def _sync_controls(self) -> None:
        active = self.controls is not None
        stopping = active and self.controls.stop_requested.is_set()
        paused = active and self.controls.paused.is_set()
        ready = (
            self.preview_settings is not None and len(self.preview_settings[0]) == len(self.panels)
            and not self.preview_stop.is_set() and self.preview_requested_at is None
        )
        self.start_button.configure(state="normal" if ready and not active and not self.closing else "disabled")
        self.pause_button.configure(
            text="Reanudar guardado" if paused else "Pausar guardado",
            state="normal" if active and len(self.seen) == len(self.panels) and not stopping else "disabled",
        )
        self.stop_button.configure(state="normal" if active and not stopping else "disabled")
        self.source_input.configure(state="disabled" if active else "readonly")
        for widget in self.network_inputs:
            widget.configure(state="disabled" if active or self.mode.get() == SIMULATION else "normal")
        self.discover_button.configure(
            state="disabled" if active or self.discovering or self.mode.get() == SIMULATION else "normal"
        )
        for widget in (self.output_entry, self.browse_button):
            widget.configure(state="disabled" if active else "normal")

    def _start(self) -> None:
        if self.controls is not None or self.preview_settings is None or self.preview_stop.is_set():
            return
        sensors, port, timeout, demo = self.preview_settings
        if len(sensors) != len(self.panels) or self.preview_requested_at is not None:
            return
        try:
            folder = self.output.get().strip()
            if not folder:
                raise ValueError("Selecciona una carpeta para guardar las capturas.")
            directory = Path(folder).expanduser().resolve()
        except (ValueError, OSError, RuntimeError) as exc:
            messagebox.showerror("Configuración de captura", str(exc), parent=self.root)
            return

        self.controls = CaptureControls()
        inbox = self.live.begin_capture(sensors, timeout)
        self.seen.clear()
        self.path = None
        self.started, self.finished = time.monotonic(), None
        self._status("Iniciando captura", AMBER)
        self._log("Iniciando el guardado de los perfiles.")
        self._sync_controls()
        Thread(
            target=self._run_capture, name="captura-lms511",
            args=(sensors, directory, self.controls, self.live, inbox, self.events, demo, self.postgres),
        ).start()

    @staticmethod
    def _run_capture(
        sensors: dict[str, str], directory: Path, controls: CaptureControls, live: LiveScans,
        inbox: CaptureInbox, events: SimpleQueue, demo: bool,
        postgres: bool = False,
    ) -> None:
        try:
            result = run_session(
                sensors, directory, controls=controls, scan_source=inbox.scans,
                on_open=events.put, on_scan=live.record, demo=demo, postgres=postgres,
            )
        except Exception as exc:
            if sys.stderr is not None:
                traceback.print_exc()
            result = CaptureResult(None, {}, f"Error durante la captura. {exc}")
        events.put(result)

    def _pause(self) -> None:
        if self.controls is None or self.controls.stop_requested.is_set() or len(self.seen) < len(self.panels):
            return
        if self.controls.paused.is_set():
            self.controls.paused.clear()
            self._status("Grabando simulación" if self.mode.get() == SIMULATION else "Grabando", GREEN)
            self._log("Guardado reanudado en la misma sesión.")
        else:
            self.controls.paused.set()
            self._status("Guardado en pausa", AMBER)
            self._log("Guardado en pausa. Los dos perfiles siguen en vivo.", "warning")
        self._sync_controls()

    def _stop(self) -> None:
        if self.controls is not None and not self.controls.stop_requested.is_set():
            self.controls.stop_requested.set()
            self._status("Cerrando captura", AMBER)
            self._log("Cerrando el archivo de la sesión. Los perfiles siguen en vivo.")
            self._sync_controls()

    def _refresh(self) -> None:
        self._sync_preview()
        snapshots, failed, recorded_sensors = self.live.snapshot()
        if self.controls is not None:
            new_sensors = recorded_sensors - self.seen
            for sensor in self.panels:
                if sensor in new_sensors:
                    self._log(f"Perfil {sensor} disponible.")
            self.seen.update(new_sensors)
            if new_sensors and len(self.seen) == len(self.panels) and not self.controls.stop_requested.is_set():
                self._status("Grabando simulación" if self.mode.get() == SIMULATION else "Grabando", GREEN)
                self._sync_controls()

        while True:
            try:
                event = self.events.get_nowait()
            except Empty:
                break
            if isinstance(event, CaptureResult):
                self._finish(event)
            elif isinstance(event, DiscoveryResult):
                self._show_discovery(event)
            elif isinstance(event, SensorNotice):
                if event.monitor is self.live:
                    self._log(event.message, event.level)
            else:
                self.path = event
                self._log(f"Carpeta de sesión  {event.parent}")

        if self.closing and self.controls is None:
            self.preview_stop.set()
            if self.preview_thread is None or not self.preview_thread.is_alive():
                self.root.destroy()
                return

        now = time.monotonic()
        monitoring = self.preview_settings[0] if self.preview_settings else {}
        for sensor, panel in self.panels.items():
            panel.update_status(
                snapshots.get(sensor), active=sensor in monitoring, stopping=self.closing,
                failed=sensor in failed,
                now=now, extent=int(self.extent.get()), echo=self.echo.get(),
            )
        if self.started is not None:
            seconds = int((self.finished if self.finished is not None else now) - self.started)
            minutes, seconds = divmod(seconds, 60)
            hours, minutes = divmod(minutes, 60)
            self.clock.configure(text=f"Tiempo de sesión  {hours:02d}:{minutes:02d}:{seconds:02d}")
        self.root.after(80, self._refresh)

    def _finish(self, result: CaptureResult) -> None:
        self.live.end_capture()
        self.controls = None
        self.finished = time.monotonic()
        if result.path is not None:
            self.path = result.path
        if result.error:
            self._status("Captura incompleta", RED)
            self._log(result.error, "error")
        elif result.postgres_error:
            self._status("Error de PostgreSQL", RED)
        else:
            self._status("Captura guardada", GREEN)
        if result.postgres_error:
            self._log(f"Error de PostgreSQL. {result.postgres_error}", "error")
        elif result.postgres_session_id is not None:
            self._log(f"Sesión {result.postgres_session_id} en PostgreSQL.")
        if self.path is not None:
            counts = "  ·  ".join(f"{sensor} {count}" for sensor, count in result.counts.items())
            self._log(f"{self.path.name}  ·  {counts}" if counts else self.path.name)
        self._sync_controls()

    def _choose_output(self) -> None:
        current = Path(self.output.get()).expanduser()
        folder = filedialog.askdirectory(
            parent=self.root, title="Carpeta de capturas",
            initialdir=str(current if current.is_dir() else current.parent),
        )
        if folder:
            self.output.set(folder)

    def _open_output(self) -> None:
        try:
            path = self.path.parent if self.path is not None else Path(self.output.get()).expanduser()
            if not path.is_dir():
                raise OSError("La carpeta se creará al iniciar una captura.")
            if sys.platform == "win32":
                os.startfile(path)
            else:
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path.resolve())])
        except OSError as exc:
            messagebox.showerror("Carpeta de capturas", str(exc), parent=self.root)

    def _close(self) -> None:
        self.closing = True
        if self.controls is None:
            self.preview_stop.set()
        else:
            self._stop()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres", action="store_true", help="carga cada captura en PostgreSQL al cerrarla")
    args = parser.parse_args()
    root = tk.Tk()
    OrchestratorGUI(root, postgres=args.postgres)
    root.mainloop()


if __name__ == "__main__":
    main()
